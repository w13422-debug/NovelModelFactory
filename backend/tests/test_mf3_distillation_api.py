from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from model_factory.candidates.service import CandidateService
from model_factory.projects.errors import Mf1DataError
from model_factory.server.app import create_app
from model_factory.teachers.service import TeacherService
from tests.fakes_autodl import FakeCredentialStore, FakeSshBackend


def _candidate_response(quote: str) -> dict:
    return {
        "schema": "book-atom-candidate/v1",
        "items": [
            {
                "atom_kind": "promise",
                "title": "归来承诺",
                "observation": "人物承诺会回来",
                "interpretation": "",
                "applicability": "人物长期行动约束",
                "limitations": "",
                "model_quote": quote,
                "paragraph_id_hint": "",
                "subject_mentions": [],
                "observation_confidence": "confirmed",
                "interpretation_confidence": "inferred",
            }
        ],
    }


class TeacherTransport:
    def __init__(self, *, quote_verdict: str = "agree", fail_review_once: bool = False) -> None:
        self.requests: list[httpx.Request] = []
        self.quote_verdict = quote_verdict
        self.fail_review_once = fail_review_once

    def factory(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                json={"data": [{"id": "teacher-a"}, {"id": "teacher-b"}]},
            )
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content)
            assert body["response_format"] == {"type": "json_object"}
            system = body["messages"][0]["content"]
            if self.fail_review_once and "证据是否支持" in system:
                self.fail_review_once = False
                return httpx.Response(503, json={"error": "temporary"})
            if "证据是否支持" in system:
                content = {
                    "schema": "model-factory-mf3-evidence-support-review/v1",
                    "verdict": self.quote_verdict,
                    "evidence_support": (
                        "supports" if self.quote_verdict == "agree" else "over_inferred"
                    ),
                    "reason": "原文证据直接支持观察。",
                }
            elif "atom_kind分类" in system:
                content = {
                    "schema": "model-factory-mf3-classification-review/v1",
                    "verdict": "agree",
                    "suggested_atom_kind": None,
                    "reason": "承诺分类准确。",
                }
            elif "仲裁分歧" in system:
                content = {
                    "schema": "model-factory-mf3-final-judge/v1",
                    "verdict": "needs_human",
                    "reason": "保留人工判断。",
                    "dimensions": {},
                }
            else:
                content = _candidate_response("我一定会回来。")
            return httpx.Response(
                200,
                headers={"x-request-id": "upstream-teacher-1"},
                json={
                    "id": "completion-1",
                    "model": body["model"],
                    "choices": [{"message": {"content": json.dumps(content, ensure_ascii=False)}}],
                    "usage": {"prompt_tokens": 200, "completion_tokens": 80},
                },
            )
        return httpx.Response(404)


def _create_source_and_partition(client: TestClient, tmp_path: Path) -> tuple[dict, str, str]:
    project = client.post("/api/v1/projects", json={"name": "MF-3 端到端"}).json()["data"][
        "project"
    ]
    source_path = tmp_path / "teacher-book.txt"
    source_path.write_text("第一章\n少年说：我一定会回来。", encoding="utf-8")
    imported = client.post(
        f"/api/v1/projects/{project['id']}/sources/preflight",
        json={
            "request_key": "mf3-teacher-source",
            "path": str(source_path),
            "title": "教师测试作品",
            "source_format": "txt",
        },
    ).json()["data"]["import"]
    committed = client.post(
        f"/api/v1/source-imports/{imported['id']}/commit",
        json={"expected_revision": imported["revision"]},
    ).json()["data"]["import"]
    document_id = committed["committed_document_id"]
    tree = client.get(f"/api/v1/sources/{document_id}/tree").json()["data"]
    chunk_id = tree["chunks"][0]["id"]
    plan = client.post(f"/api/v1/projects/{project['id']}/partition-plans").json()["data"]["plan"]
    work_id = tree["document"]["work_id"]
    plan = client.put(
        f"/api/v1/partition-plans/{plan['id']}/assignments",
        json={
            "expected_revision": plan["revision"],
            "assignments": [{"work_id": work_id, "partition": "train", "reason": "MF-3训练"}],
        },
    ).json()["data"]["plan"]
    plan = client.post(
        f"/api/v1/partition-plans/{plan['id']}/freeze",
        json={
            "expected_revision": plan["revision"],
            "confirmation": "freeze-work-partition-plan",
        },
    ).json()["data"]["plan"]
    return project, chunk_id, plan["id"]


def _provider_and_teacher(
    client: TestClient,
    *,
    name: str,
    model: str,
    family: str,
) -> tuple[dict, dict]:
    provider_response = client.post(
        "/api/v1/teacher-providers",
        json={
            "name": name,
            "kind": "openai_compatible",
            "deployment": "remote",
            "base_url": "https://teacher.example/v1",
            "api_key": f"sk-{name}-secret",
        },
    )
    assert provider_response.status_code == 200, provider_response.text
    provider = provider_response.json()["data"]["provider"]
    assert provider["has_credential"] is True
    assert "credential_ref" not in provider
    snapshot_response = client.post(
        f"/api/v1/teacher-providers/{provider['id']}/models/discover",
        json={},
    )
    assert snapshot_response.status_code == 200, snapshot_response.text
    snapshot = snapshot_response.json()["data"]["snapshot"]
    teacher_response = client.post(
        "/api/v1/teacher-profiles",
        json={
            "provider_profile_id": provider["id"],
            "model_snapshot_id": snapshot["id"],
            "requested_model": model,
            "model_revision": f"{model}-revision-1",
            "model_family": family,
            "temperature": 0.1,
            "max_output_tokens": 512,
        },
    )
    assert teacher_response.status_code == 200, teacher_response.text
    return provider, teacher_response.json()["data"]["teacher"]


def test_mf3_full_api_generates_receipted_authoritative_candidates(tmp_path: Path) -> None:
    credentials = FakeCredentialStore()
    teacher_transport = TeacherTransport()
    app = create_app(
        data_dir=tmp_path,
        credential_store=credentials,
        ssh_backend=FakeSshBackend(),
        teacher_client_factory=teacher_transport.factory,
    )
    with TestClient(app) as client:
        project, chunk_id, plan_id = _create_source_and_partition(client, tmp_path)
        _provider_a, teacher_a = _provider_and_teacher(
            client,
            name="provider-a",
            model="teacher-a",
            family="family-a",
        )
        _provider_b, teacher_b = _provider_and_teacher(
            client,
            name="provider-b",
            model="teacher-b",
            family="family-b",
        )
        batch_response = client.post(
            f"/api/v1/projects/{project['id']}/distillation-batches",
            json={
                "partition_plan_id": plan_id,
                "purpose": "train_candidate",
                "max_calls": 20,
                "max_input_tokens": 100_000,
                "max_output_tokens": 20_000,
                "max_cost_micros": 1_000_000,
                "budget_currency": "CNY",
                "input_cost_micros_per_million": 1_000_000,
                "output_cost_micros_per_million": 2_000_000,
                "max_attempts_per_cell": 2,
            },
        )
        assert batch_response.status_code == 200, batch_response.text
        batch = batch_response.json()["data"]["batch"]

        roles = [
            (teacher_a["id"], "candidate_generator"),
            (teacher_b["id"], "quote_verifier"),
            (teacher_b["id"], "classification_reviewer"),
            (teacher_b["id"], "final_judge"),
        ]
        generator_binding = None
        for teacher_id, role in roles:
            response = client.post(
                f"/api/v1/distillation-batches/{batch['id']}/role-bindings",
                json={
                    "teacher_profile_id": teacher_id,
                    "role": role,
                    "ordinal": 1,
                    "required": True,
                },
            )
            assert response.status_code == 200, response.text
            if role == "candidate_generator":
                generator_binding = response.json()["data"]["role_binding"]
        assert generator_binding is not None
        optional_difficult_response = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/role-bindings",
            json={
                "teacher_profile_id": teacher_a["id"],
                "role": "difficult_sample_generator",
                "ordinal": 1,
                "required": False,
            },
        )
        assert optional_difficult_response.status_code == 200, optional_difficult_response.text
        optional_difficult = optional_difficult_response.json()["data"]["role_binding"]

        frozen = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/transition",
            json={
                "expected_revision": batch["revision"],
                "action": "freeze",
                "confirmation": "freeze-distillation-batch",
            },
        )
        assert frozen.status_code == 200, frozen.text
        frozen_batch = frozen.json()["data"]["batch"]
        assert [cell["generator_role_binding_id"] for cell in frozen_batch["worklist"]] == [
            generator_binding["id"]
        ]
        started = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/transition",
            json={"expected_revision": frozen_batch["revision"], "action": "start"},
        )
        assert started.status_code == 200, started.text

        provider_calls_before_rejected_cell = len(teacher_transport.requests)
        rejected_optional = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/generate",
            json={
                "chunk_id": chunk_id,
                "role_binding_id": optional_difficult["id"],
                "request_id": "mf3-optional-cell-must-not-run",
            },
        )
        assert rejected_optional.status_code == 409, rejected_optional.text
        assert rejected_optional.json()["error"]["code"] == "generation_cell_not_in_frozen_worklist"
        assert len(teacher_transport.requests) == provider_calls_before_rejected_cell
        assert (
            client.get(f"/api/v1/distillation-batches/{batch['id']}").json()["data"]["batch"][
                "budget"
            ]["calls"]
            == 0
        )

        generated = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/generate",
            json={
                "chunk_id": chunk_id,
                "role_binding_id": generator_binding["id"],
                "request_id": "mf3-generation-001",
            },
        )
        assert generated.status_code == 200, generated.text
        attempt = generated.json()["data"]["attempt"]
        assert attempt["state"] == "succeeded"
        assert attempt["provider_request_id"] == "upstream-teacher-1"
        assert attempt["input_tokens"] == 200
        assert attempt["output_tokens"] == 80
        assert attempt["atom_attempt_id"]
        assert attempt["raw_sha256"]
        assert attempt["parsed_sha256"]
        assert attempt["filtered_sha256"]

        replayed = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/generate",
            json={
                "chunk_id": chunk_id,
                "role_binding_id": generator_binding["id"],
                "request_id": "mf3-generation-001",
            },
        )
        assert replayed.status_code == 200, replayed.text
        assert replayed.json()["data"]["attempt"]["id"] == attempt["id"]
        assert (
            sum(
                request.url.path.endswith("/chat/completions")
                for request in teacher_transport.requests
            )
            == 1
        )

        atom_attempt = client.get(
            f"/api/v1/candidate-attempts/{attempt['atom_attempt_id']}"
        ).json()["data"]["attempt"]
        assert atom_attempt["origin"] == "teacher_batch"
        assert atom_attempt["model_ref"] == attempt["resolved_model"]
        assert atom_attempt["raw_sha256"] == attempt["filtered_sha256"]
        assert atom_attempt["parsed_sha256"] == attempt["filtered_sha256"]
        assert atom_attempt["state"] == "bound"
        assert atom_attempt["candidates"][0]["binding_status"] == "exact_unique"
        assert atom_attempt["candidates"][0]["review_state"] == "pending"

        persisted = client.get(f"/api/v1/distillation-batches/{batch['id']}").json()["data"][
            "batch"
        ]
        assert persisted["budget"]["calls"] == 1
        assert persisted["attempts"][0]["atom_attempt_id"] == attempt["atom_attempt_id"]

    database = sqlite3.connect(tmp_path / "database" / "model-factory.sqlite3")
    assert database.execute("SELECT count(*) FROM mf_atom_decision").fetchone()[0] == 0
    assert database.execute("SELECT count(*) FROM mf_distillation_attempt").fetchone()[0] == 1
    assert database.execute("SELECT count(*) FROM mf_atom_attempt").fetchone()[0] == 1
    assert (
        database.execute(
            "SELECT group_concat(event, ',') FROM "
            "(SELECT event FROM mf_distillation_budget_event ORDER BY created_at, event)"
        ).fetchone()[0]
        == "reserve,settle"
    )
    database_text = "\n".join(
        str(value)
        for table in ("mf_provider_profile", "mf_teacher_profile", "mf_distillation_attempt")
        for row in database.execute(f"SELECT * FROM {table}")
        for value in row
    )
    database.close()
    assert "sk-provider-a-secret" not in database_text
    assert "sk-provider-b-secret" not in database_text


def test_mf3_difficult_generator_materializes_and_uses_canonical_candidate_authority(
    tmp_path: Path,
) -> None:
    transport = TeacherTransport()
    app = create_app(
        data_dir=tmp_path,
        credential_store=FakeCredentialStore(),
        ssh_backend=FakeSshBackend(),
        teacher_client_factory=transport.factory,
    )
    with TestClient(app) as client:
        project, chunk_id, plan_id = _create_source_and_partition(client, tmp_path)
        _, teacher_a = _provider_and_teacher(
            client, name="difficult-provider-a", model="teacher-a", family="family-a"
        )
        _, teacher_b = _provider_and_teacher(
            client, name="difficult-provider-b", model="teacher-b", family="family-b"
        )
        batch = client.post(
            f"/api/v1/projects/{project['id']}/distillation-batches",
            json={
                "partition_plan_id": plan_id,
                "purpose": "train_candidate",
                "max_calls": 10,
                "max_input_tokens": 100_000,
                "max_output_tokens": 20_000,
                "max_cost_micros": 1_000_000,
                "max_attempts_per_cell": 2,
            },
        ).json()["data"]["batch"]
        generators: dict[str, dict] = {}
        for teacher_id, role in (
            (teacher_a["id"], "candidate_generator"),
            (teacher_a["id"], "difficult_sample_generator"),
            (teacher_b["id"], "quote_verifier"),
            (teacher_b["id"], "classification_reviewer"),
            (teacher_b["id"], "final_judge"),
        ):
            response = client.post(
                f"/api/v1/distillation-batches/{batch['id']}/role-bindings",
                json={"teacher_profile_id": teacher_id, "role": role, "required": True},
            )
            assert response.status_code == 200, response.text
            if role in {"candidate_generator", "difficult_sample_generator"}:
                generators[role] = response.json()["data"]["role_binding"]

        frozen = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/transition",
            json={
                "expected_revision": batch["revision"],
                "action": "freeze",
                "confirmation": "freeze-distillation-batch",
            },
        )
        assert frozen.status_code == 200, frozen.text
        frozen_batch = frozen.json()["data"]["batch"]
        assert {cell["generator_role_binding_id"] for cell in frozen_batch["worklist"]} == {
            binding["id"] for binding in generators.values()
        }
        started = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/transition",
            json={"expected_revision": frozen_batch["revision"], "action": "start"},
        )
        assert started.status_code == 200, started.text

        generated = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/generate",
            json={
                "chunk_id": chunk_id,
                "role_binding_id": generators["difficult_sample_generator"]["id"],
                "request_id": "mf3-difficult-generation-001",
            },
        )
        assert generated.status_code == 200, generated.text
        attempt = generated.json()["data"]["attempt"]
        assert attempt["state"] == "succeeded"
        assert attempt["atom_attempt_id"]
        assert attempt["role_binding_id"] == generators["difficult_sample_generator"]["id"]

        request_receipt = json.loads(
            (tmp_path / attempt["request_asset_relpath"]).read_text("utf-8")
        )
        assert request_receipt["role"] == "difficult_sample_generator"
        assert request_receipt["role_binding_id"] == generators["difficult_sample_generator"]["id"]
        assert "长章节" in request_receipt["messages"][0]["content"]
        assert "跨段边界" in request_receipt["messages"][0]["content"]
        assert "禁止跨段拼接、改写或伪造引用" in request_receipt["messages"][0]["content"]

        atom_attempt = client.get(
            f"/api/v1/candidate-attempts/{attempt['atom_attempt_id']}"
        ).json()["data"]["attempt"]
        assert atom_attempt["origin"] == "teacher_batch"
        assert atom_attempt["state"] == "bound"
        assert atom_attempt["candidates"][0]["binding_status"] == "exact_unique"
        assert atom_attempt["raw_sha256"] == attempt["filtered_sha256"]


def test_mf3_api_rejects_test_purpose_and_redacts_validation_secret(tmp_path: Path) -> None:
    secret = "sk-validation-never-echo"
    app = create_app(
        data_dir=tmp_path,
        credential_store=FakeCredentialStore(),
        ssh_backend=FakeSshBackend(),
    )
    with TestClient(app) as client:
        invalid_provider = client.post(
            "/api/v1/teacher-providers",
            json={
                "name": "invalid",
                "kind": "openai_compatible",
                "deployment": "remote",
                "base_url": "file:///invalid",
                "api_key": secret,
            },
            headers={"X-Request-ID": "mf3-error-001"},
        )
        invalid_batch = client.post(
            "/api/v1/projects/missing/distillation-batches",
            json={
                "partition_plan_id": "missing",
                "purpose": "test_gold_authoring",
                "max_calls": 1,
                "max_input_tokens": 1,
                "max_output_tokens": 1,
                "max_cost_micros": 0,
            },
            headers={"X-Request-ID": "mf3-error-002"},
        )

    assert invalid_provider.status_code == 422
    assert secret not in invalid_provider.text
    assert invalid_provider.json()["error"]["request_id"] == "mf3-error-001"
    assert invalid_batch.status_code == 422
    assert invalid_batch.json()["error"]["code"] == "request_validation_error"
    assert invalid_batch.json()["error"]["request_id"] == "mf3-error-002"


def test_candidate_attempt_caller_id_is_idempotent_and_conflict_safe(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path)
    with TestClient(app) as client:
        # Use the public source pipeline to build fully valid source/chunk evidence.
        public_project, chunk_id, _plan_id = _create_source_and_partition(client, tmp_path)
        tree_project = public_project["id"]
        connection = sqlite3.connect(
            tmp_path / "database" / "model-factory.sqlite3", isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        row = connection.execute(
            "SELECT document_id FROM mf_source_chunk WHERE id = ?", (chunk_id,)
        ).fetchone()
        service = CandidateService(connection, tmp_path)
        payload = _candidate_response("我一定会回来。")
        first = service.import_attempt(
            project_id=tree_project,
            document_id=str(row["document_id"]),
            chunk_id=chunk_id,
            origin="teacher_batch",
            model_ref="teacher-a",
            raw_response=payload,
            attempt_id="atom-attempt-caller-fixed",
        )
        replay = service.import_attempt(
            project_id=tree_project,
            document_id=str(row["document_id"]),
            chunk_id=chunk_id,
            origin="teacher_batch",
            model_ref="teacher-a",
            raw_response=payload,
            attempt_id="atom-attempt-caller-fixed",
        )
        assert replay["id"] == first["id"]
        assert len(replay["candidates"]) == 1
        with pytest.raises(Mf1DataError) as conflict:
            service.import_attempt(
                project_id=tree_project,
                document_id=str(row["document_id"]),
                chunk_id=chunk_id,
                origin="teacher_batch",
                model_ref="teacher-b",
                raw_response=payload,
                attempt_id="atom-attempt-caller-fixed",
            )
        assert conflict.value.code == "candidate_attempt_idempotency_conflict"
        connection.close()


def test_mf3_cross_review_happy_path_queue_and_reconcile(tmp_path: Path) -> None:
    credentials = FakeCredentialStore()
    transport = TeacherTransport()
    app = create_app(
        data_dir=tmp_path,
        credential_store=credentials,
        ssh_backend=FakeSshBackend(),
        teacher_client_factory=transport.factory,
    )
    with TestClient(app) as client:
        project, chunk_id, plan_id = _create_source_and_partition(client, tmp_path)
        _provider_a, teacher_a = _provider_and_teacher(
            client, name="review-provider-a", model="teacher-a", family="family-a"
        )
        _provider_b, teacher_b = _provider_and_teacher(
            client, name="review-provider-b", model="teacher-b", family="family-b"
        )
        batch = client.post(
            f"/api/v1/projects/{project['id']}/distillation-batches",
            json={
                "partition_plan_id": plan_id,
                "purpose": "train_candidate",
                "max_calls": 10,
                "max_input_tokens": 100_000,
                "max_output_tokens": 20_000,
                "max_cost_micros": 1_000_000,
                "max_attempts_per_cell": 2,
            },
        ).json()["data"]["batch"]
        generator_binding = None
        for teacher_id, role in (
            (teacher_a["id"], "candidate_generator"),
            (teacher_b["id"], "quote_verifier"),
            (teacher_b["id"], "classification_reviewer"),
            (teacher_b["id"], "final_judge"),
        ):
            response = client.post(
                f"/api/v1/distillation-batches/{batch['id']}/role-bindings",
                json={"teacher_profile_id": teacher_id, "role": role},
            )
            assert response.status_code == 200, response.text
            if role == "candidate_generator":
                generator_binding = response.json()["data"]["role_binding"]
        frozen = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/transition",
            json={
                "expected_revision": batch["revision"],
                "action": "freeze",
                "confirmation": "freeze-distillation-batch",
            },
        ).json()["data"]["batch"]
        started = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/transition",
            json={"expected_revision": frozen["revision"], "action": "start"},
        )
        assert started.status_code == 200, started.text
        generated = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/generate",
            json={"chunk_id": chunk_id, "role_binding_id": generator_binding["id"]},
        )
        assert generated.status_code == 200, generated.text
        atom_attempt_id = generated.json()["data"]["attempt"]["atom_attempt_id"]
        candidate_id = client.get(f"/api/v1/candidate-attempts/{atom_attempt_id}").json()["data"][
            "attempt"
        ]["candidates"][0]["id"]
        reviewed = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/cross-reviews",
            json={"candidate_id": candidate_id, "request_id": "review-happy-001"},
        )
        assert reviewed.status_code == 200, reviewed.text
        unit = reviewed.json()["data"]["unit"]
        assert unit["state"] == "ready_for_human"
        assert unit["risk"] == "low"
        assert len(unit["validator_receipts"]) == 3
        assert [item["role"] for item in unit["review_receipts"]] == [
            "quote_verifier",
            "classification_reviewer",
        ]
        assert all(item["atom_attempt_id"] is None for item in unit["reviewer_attempts"])
        queue = client.get(
            f"/api/v1/distillation-batches/{batch['id']}/review-queue",
            params={"risk": "low", "state": "ready_for_human", "disagreement": False},
        ).json()["data"]
        assert queue["summary"]["low"] == 1
        assert [item["id"] for item in queue["items"]] == [unit["id"]]
        reconciled = client.post(f"/api/v1/distillation-batches/{batch['id']}/reconcile")
        assert reconciled.status_code == 200, reconciled.text
        assert reconciled.json()["data"]["batch"]["state"] == "completed"
        assert len([r for r in transport.requests if r.url.path.endswith("/chat/completions")]) == 3


def test_mf3_cross_review_disagreement_triggers_judge_and_high_risk(tmp_path: Path) -> None:
    transport = TeacherTransport(quote_verdict="disagree")
    credentials = FakeCredentialStore()
    app = create_app(
        data_dir=tmp_path,
        credential_store=credentials,
        ssh_backend=FakeSshBackend(),
        teacher_client_factory=transport.factory,
    )
    with TestClient(app) as client:
        project, chunk_id, plan_id = _create_source_and_partition(client, tmp_path)
        _, teacher_a = _provider_and_teacher(
            client, name="judge-provider-a", model="teacher-a", family="family-a"
        )
        _, teacher_b = _provider_and_teacher(
            client, name="judge-provider-b", model="teacher-b", family="family-b"
        )
        batch = client.post(
            f"/api/v1/projects/{project['id']}/distillation-batches",
            json={
                "partition_plan_id": plan_id,
                "purpose": "train_candidate",
                "max_calls": 10,
                "max_input_tokens": 100_000,
                "max_output_tokens": 20_000,
                "max_cost_micros": 1_000_000,
            },
        ).json()["data"]["batch"]
        generator = None
        for teacher_id, role in (
            (teacher_a["id"], "candidate_generator"),
            (teacher_b["id"], "quote_verifier"),
            (teacher_b["id"], "classification_reviewer"),
            (teacher_b["id"], "final_judge"),
        ):
            binding = client.post(
                f"/api/v1/distillation-batches/{batch['id']}/role-bindings",
                json={"teacher_profile_id": teacher_id, "role": role},
            ).json()["data"]["role_binding"]
            generator = binding if role == "candidate_generator" else generator
        frozen = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/transition",
            json={
                "expected_revision": batch["revision"],
                "action": "freeze",
                "confirmation": "freeze-distillation-batch",
            },
        ).json()["data"]["batch"]
        client.post(
            f"/api/v1/distillation-batches/{batch['id']}/transition",
            json={"expected_revision": frozen["revision"], "action": "start"},
        )
        attempt = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/generate",
            json={"chunk_id": chunk_id, "role_binding_id": generator["id"]},
        ).json()["data"]["attempt"]
        candidate = client.get(f"/api/v1/candidate-attempts/{attempt['atom_attempt_id']}").json()[
            "data"
        ]["attempt"]["candidates"][0]
        response = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/cross-reviews",
            json={"candidate_id": candidate["id"]},
        )
        assert response.status_code == 200, response.text
        unit = response.json()["data"]["unit"]
        assert unit["risk"] == "high"
        assert "reviewer_disagree" in unit["risk_reasons"]
        assert [receipt["role"] for receipt in unit["review_receipts"]] == [
            "quote_verifier",
            "classification_reviewer",
            "final_judge",
        ]
        assert len([r for r in transport.requests if r.url.path.endswith("/chat/completions")]) == 4


def test_mf3_failed_review_preserves_error_receipt_and_retry_appends(tmp_path: Path) -> None:
    transport = TeacherTransport(fail_review_once=True)
    credentials = FakeCredentialStore()
    app = create_app(
        data_dir=tmp_path,
        credential_store=credentials,
        ssh_backend=FakeSshBackend(),
        teacher_client_factory=transport.factory,
    )
    with TestClient(app) as client:
        project, chunk_id, plan_id = _create_source_and_partition(client, tmp_path)
        _, teacher_a = _provider_and_teacher(
            client, name="retry-provider-a", model="teacher-a", family="family-a"
        )
        _, teacher_b = _provider_and_teacher(
            client, name="retry-provider-b", model="teacher-b", family="family-b"
        )
        batch = client.post(
            f"/api/v1/projects/{project['id']}/distillation-batches",
            json={
                "partition_plan_id": plan_id,
                "purpose": "train_candidate",
                "max_calls": 10,
                "max_input_tokens": 100_000,
                "max_output_tokens": 20_000,
                "max_cost_micros": 1_000_000,
                "max_attempts_per_cell": 2,
            },
        ).json()["data"]["batch"]
        generator = None
        for teacher_id, role in (
            (teacher_a["id"], "candidate_generator"),
            (teacher_b["id"], "quote_verifier"),
            (teacher_b["id"], "classification_reviewer"),
            (teacher_b["id"], "final_judge"),
        ):
            binding = client.post(
                f"/api/v1/distillation-batches/{batch['id']}/role-bindings",
                json={"teacher_profile_id": teacher_id, "role": role},
            ).json()["data"]["role_binding"]
            generator = binding if role == "candidate_generator" else generator
        frozen = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/transition",
            json={
                "expected_revision": batch["revision"],
                "action": "freeze",
                "confirmation": "freeze-distillation-batch",
            },
        ).json()["data"]["batch"]
        client.post(
            f"/api/v1/distillation-batches/{batch['id']}/transition",
            json={"expected_revision": frozen["revision"], "action": "start"},
        )
        generated = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/generate",
            json={"chunk_id": chunk_id, "role_binding_id": generator["id"]},
        ).json()["data"]["attempt"]
        candidate = client.get(f"/api/v1/candidate-attempts/{generated['atom_attempt_id']}").json()[
            "data"
        ]["attempt"]["candidates"][0]
        failed = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/cross-reviews",
            json={"candidate_id": candidate["id"], "request_id": "retry-review"},
        )
        assert failed.status_code == 502
        queue = client.get(
            f"/api/v1/distillation-batches/{batch['id']}/review-queue",
            params={"state": "failed"},
        ).json()["data"]
        assert queue["summary"]["failed"] == 1
        unit = queue["items"][0]
        failed_attempt = unit["reviewer_attempts"][0]
        assert failed_attempt["state"] == "failed"
        assert failed_attempt["error_asset_relpath"]
        assert failed_attempt["error_sha256"]
        retried = client.post(
            f"/api/v1/cross-review-units/{unit['id']}/retry",
            json={"request_id": "retry-review-second"},
        )
        assert retried.status_code == 200, retried.text
        final = retried.json()["data"]["unit"]
        assert final["state"] == "ready_for_human"
        quote_attempts = [
            attempt
            for attempt in final["reviewer_attempts"]
            if attempt["review_unit_id"] == unit["id"]
            and attempt["retry_of_attempt_id"] is not None
        ]
        assert len(quote_attempts) == 1
        assert quote_attempts[0]["retry_of_attempt_id"] == failed_attempt["id"]


@pytest.mark.parametrize(
    ("quote_verdict", "expected_risk", "expected_judge_calls"),
    [("agree", "low", 0), ("disagree", "high", 1)],
)
def test_mf3_retry_recomputes_risk_before_optional_judge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    quote_verdict: str,
    expected_risk: str,
    expected_judge_calls: int,
) -> None:
    import model_factory.teachers.service as teacher_service_module

    transport = TeacherTransport(quote_verdict=quote_verdict)
    credentials = FakeCredentialStore()
    app = create_app(
        data_dir=tmp_path,
        credential_store=credentials,
        ssh_backend=FakeSshBackend(),
        teacher_client_factory=transport.factory,
    )
    original_score = teacher_service_module.score_candidate_risk
    fail_once = True

    def fail_after_both_reviews(candidate: dict, receipts: list[dict]):
        nonlocal fail_once
        roles = {receipt["role"] for receipt in receipts}
        if fail_once and {"quote_verifier", "classification_reviewer"} <= roles:
            fail_once = False
            raise RuntimeError("simulated post-review scoring failure")
        return original_score(candidate, receipts)

    monkeypatch.setattr(teacher_service_module, "score_candidate_risk", fail_after_both_reviews)
    with TestClient(app, raise_server_exceptions=False) as client:
        project, chunk_id, plan_id = _create_source_and_partition(client, tmp_path)
        _, teacher_a = _provider_and_teacher(
            client, name=f"post-review-a-{quote_verdict}", model="teacher-a", family="family-a"
        )
        _, teacher_b = _provider_and_teacher(
            client, name=f"post-review-b-{quote_verdict}", model="teacher-b", family="family-b"
        )
        batch = client.post(
            f"/api/v1/projects/{project['id']}/distillation-batches",
            json={
                "partition_plan_id": plan_id,
                "purpose": "train_candidate",
                "max_calls": 10,
                "max_input_tokens": 100_000,
                "max_output_tokens": 20_000,
                "max_cost_micros": 1_000_000,
                "max_attempts_per_cell": 2,
            },
        ).json()["data"]["batch"]
        generator = None
        for teacher_id, role in (
            (teacher_a["id"], "candidate_generator"),
            (teacher_b["id"], "quote_verifier"),
            (teacher_b["id"], "classification_reviewer"),
            (teacher_b["id"], "final_judge"),
        ):
            binding = client.post(
                f"/api/v1/distillation-batches/{batch['id']}/role-bindings",
                json={"teacher_profile_id": teacher_id, "role": role},
            ).json()["data"]["role_binding"]
            generator = binding if role == "candidate_generator" else generator
        frozen = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/transition",
            json={
                "expected_revision": batch["revision"],
                "action": "freeze",
                "confirmation": "freeze-distillation-batch",
            },
        ).json()["data"]["batch"]
        client.post(
            f"/api/v1/distillation-batches/{batch['id']}/transition",
            json={"expected_revision": frozen["revision"], "action": "start"},
        )
        generated = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/generate",
            json={"chunk_id": chunk_id, "role_binding_id": generator["id"]},
        ).json()["data"]["attempt"]
        candidate = client.get(f"/api/v1/candidate-attempts/{generated['atom_attempt_id']}").json()[
            "data"
        ]["attempt"]["candidates"][0]
        first = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/cross-reviews",
            json={"candidate_id": candidate["id"]},
        )
        assert first.status_code == 500
        failed_unit = client.get(
            f"/api/v1/distillation-batches/{batch['id']}/review-queue",
            params={"state": "failed"},
        ).json()["data"]["items"][0]
        assert {receipt["role"] for receipt in failed_unit["review_receipts"]} == {
            "quote_verifier",
            "classification_reviewer",
        }
        before_calls = len(transport.requests)
        retried = client.post(
            f"/api/v1/cross-review-units/{failed_unit['id']}/retry",
            json={"request_id": f"post-review-retry-{quote_verdict}"},
        )
        assert retried.status_code == 200, retried.text
        unit = retried.json()["data"]["unit"]
        assert unit["state"] == "ready_for_human"
        assert unit["risk"] == expected_risk
        retry_requests = transport.requests[before_calls:]
        judge_calls = sum(
            request.url.path.endswith("/chat/completions")
            and "仲裁分歧" in json.loads(request.content)["messages"][0]["content"]
            for request in retry_requests
        )
        assert judge_calls == expected_judge_calls


def test_mf3_restart_recovery_marks_unknown_without_provider_replay_or_completion(
    tmp_path: Path,
) -> None:
    credentials = FakeCredentialStore()
    transport = TeacherTransport()
    app = create_app(
        data_dir=tmp_path,
        credential_store=credentials,
        ssh_backend=FakeSshBackend(),
        teacher_client_factory=transport.factory,
    )
    with TestClient(app) as client:
        project, chunk_id, plan_id = _create_source_and_partition(client, tmp_path)
        _, teacher_a = _provider_and_teacher(
            client, name="recovery-a", model="teacher-a", family="family-a"
        )
        _, teacher_b = _provider_and_teacher(
            client, name="recovery-b", model="teacher-b", family="family-b"
        )
        batch = client.post(
            f"/api/v1/projects/{project['id']}/distillation-batches",
            json={
                "partition_plan_id": plan_id,
                "purpose": "train_candidate",
                "max_calls": 10,
                "max_input_tokens": 100_000,
                "max_output_tokens": 20_000,
                "max_cost_micros": 1_000_000,
                "max_attempts_per_cell": 2,
            },
        ).json()["data"]["batch"]
        generator = None
        for teacher_id, role in (
            (teacher_a["id"], "candidate_generator"),
            (teacher_b["id"], "quote_verifier"),
            (teacher_b["id"], "classification_reviewer"),
            (teacher_b["id"], "final_judge"),
        ):
            binding = client.post(
                f"/api/v1/distillation-batches/{batch['id']}/role-bindings",
                json={"teacher_profile_id": teacher_id, "role": role},
            ).json()["data"]["role_binding"]
            generator = binding if role == "candidate_generator" else generator
        frozen = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/transition",
            json={
                "expected_revision": batch["revision"],
                "action": "freeze",
                "confirmation": "freeze-distillation-batch",
            },
        ).json()["data"]["batch"]
        client.post(
            f"/api/v1/distillation-batches/{batch['id']}/transition",
            json={"expected_revision": frozen["revision"], "action": "start"},
        )

    database = sqlite3.connect(tmp_path / "database" / "model-factory.sqlite3")
    database.row_factory = sqlite3.Row
    database.execute("PRAGMA foreign_keys=ON")
    binding = database.execute(
        "SELECT * FROM mf_teacher_role_binding WHERE id=?", (generator["id"],)
    ).fetchone()
    teacher = database.execute(
        "SELECT * FROM mf_teacher_profile WHERE id=?", (binding["teacher_profile_id"],)
    ).fetchone()
    chunk = database.execute(
        "SELECT c.*,d.canonical_sha256 FROM mf_source_chunk c "
        "JOIN mf_source_document d ON d.id=c.document_id WHERE c.id=?",
        (chunk_id,),
    ).fetchone()
    batch_row = database.execute(
        "SELECT * FROM mf_distillation_batch WHERE id=?", (batch["id"],)
    ).fetchone()
    request_asset = tmp_path / "teacher-assets" / "request" / "stale.json"
    request_asset.parent.mkdir(parents=True, exist_ok=True)
    request_asset.write_bytes(b"{}")
    request_sha = "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
    database.execute(
        """
        INSERT INTO mf_distillation_attempt(
            id,batch_id,role_binding_id,teacher_profile_id,chunk_id,attempt_no,
            request_id,request_asset_relpath,request_sha256,request_byte_count,
            resolved_model,model_revision,source_sha256,chunk_plan_sha256,
            prompt_sha256,schema_sha256,params_sha256
        ) VALUES ('stale-attempt',?,?,?,?,1,'stale-request',?,?,2,?,?,?,?,?,?,?)
        """,
        (
            batch["id"],
            generator["id"],
            teacher["id"],
            chunk_id,
            request_asset.relative_to(tmp_path).as_posix(),
            request_sha,
            teacher["resolved_model"],
            teacher["model_revision"],
            chunk["canonical_sha256"],
            chunk["source_slice_sha256"],
            binding["prompt_sha256"],
            batch_row["schema_sha256"],
            teacher["params_sha256"],
        ),
    )
    database.execute(
        "UPDATE mf_distillation_attempt SET state='reserved',revision=2 WHERE id='stale-attempt'"
    )
    database.execute(
        """
        INSERT INTO mf_distillation_budget_event(
            id,batch_id,attempt_id,event,calls,input_tokens,output_tokens,cost_micros,
            currency,pricing_snapshot_sha256
        ) VALUES ('stale-reserve',?, 'stale-attempt','reserve',1,1,1,0,?,?)
        """,
        (batch["id"], batch_row["budget_currency"], batch_row["pricing_snapshot_sha256"]),
    )
    database.execute(
        "UPDATE mf_distillation_attempt SET state='running',revision=3 WHERE id='stale-attempt'"
    )
    database.commit()
    before_provider_calls = len(transport.requests)
    service = TeacherService(database, tmp_path, credentials, client_factory=transport.factory)
    assert service.recover_stale_attempts() == 1
    stale = database.execute(
        "SELECT state,failure_stage,error_code FROM mf_distillation_attempt "
        "WHERE id='stale-attempt'"
    ).fetchone()
    assert tuple(stale) == (
        "outcome_unknown",
        "restart_recovery",
        "outcome_unknown_after_restart",
    )
    service.reconcile_batch(batch["id"])
    assert (
        database.execute(
            "SELECT state FROM mf_distillation_batch WHERE id=?", (batch["id"],)
        ).fetchone()[0]
        == "running"
    )
    assert len(transport.requests) == before_provider_calls
    database.close()

    with TestClient(app) as client:
        unsupported_success = client.post(
            "/api/v1/distillation-attempts/stale-attempt/resolve-outcome",
            json={
                "decision": "confirmed_succeeded",
                "reason": "尝试确认成功但没有可验证产物",
            },
        )
        assert unsupported_success.status_code == 409, unsupported_success.text
        assert unsupported_success.json()["error"]["code"] == "outcome_success_evidence_incomplete"

        confirmed_failed = client.post(
            "/api/v1/distillation-attempts/stale-attempt/resolve-outcome",
            json={"decision": "confirmed_failed", "reason": "外部日志确认请求未完成"},
        )
        assert confirmed_failed.status_code == 200, confirmed_failed.text
        failed_attempt = confirmed_failed.json()["data"]["attempt"]
        assert failed_attempt["state"] == "failed"
        assert failed_attempt["failure_stage"] == "outcome_reconciliation"
        assert failed_attempt["error_code"] == "outcome_confirmed_failed"

        duplicate = client.post(
            "/api/v1/distillation-attempts/stale-attempt/resolve-outcome",
            json={"decision": "confirmed_failed", "reason": "重复核对"},
        )
        assert duplicate.status_code == 409, duplicate.text
        assert duplicate.json()["error"]["code"] == "outcome_resolution_not_allowed"

        retried = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/generate",
            json={
                "chunk_id": chunk_id,
                "role_binding_id": generator["id"],
                "request_id": "stale-request-retry-confirmed-failed",
            },
        )
        assert retried.status_code == 200, retried.text
        retry_attempt = retried.json()["data"]["attempt"]
        assert retry_attempt["state"] == "succeeded"
        assert retry_attempt["attempt_no"] == 2
        assert retry_attempt["retry_of_attempt_id"] == "stale-attempt"
        candidate = client.get(
            f"/api/v1/candidate-attempts/{retry_attempt['atom_attempt_id']}"
        ).json()["data"]["attempt"]["candidates"][0]
        reviewed = client.post(
            f"/api/v1/distillation-batches/{batch['id']}/cross-reviews",
            json={"candidate_id": candidate["id"], "request_id": "recovery-review"},
        )
        assert reviewed.status_code == 200, reviewed.text
        reconciled = client.post(f"/api/v1/distillation-batches/{batch['id']}/reconcile").json()[
            "data"
        ]["batch"]
        assert reconciled["state"] == "completed"

    database = sqlite3.connect(tmp_path / "database" / "model-factory.sqlite3")
    assert {
        row[0]
        for row in database.execute(
            "SELECT event FROM mf_distillation_budget_event WHERE attempt_id='stale-attempt'"
        )
    } == {"reserve", "release"}
    database.close()
