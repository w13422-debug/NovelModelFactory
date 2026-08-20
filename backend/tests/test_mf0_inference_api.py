from __future__ import annotations

import hashlib
import io
import json
import shlex
import sqlite3
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from model_factory.autodl.profiles import RemoteProfile
from model_factory.autodl.remote_tasks import transition_remote_task
from model_factory.autodl.ssh import ExecResult
from model_factory.core.database import connect_database
from model_factory.mf0.gold_service import (
    _build_record_payload,
    _write_record_asset,
    freeze_gold_generation,
)
from model_factory.mf0.contracts import GOLD_POLICY_PATH, sha256_file
from model_factory.mf0 import inference_service
from model_factory.mf0.selection import filesystem_path
from model_factory.mf0.selection_service import SelectionSource, create_selection_generation
from model_factory.server.app import create_app
from tests.fakes_autodl import (
    FakeCredentialStore,
    FakeRemoteSession,
    FakeSshBackend,
)


def _canonical(payload: Any, *, newline: bool = True) -> bytes:
    suffix = "\n" if newline else ""
    return (
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + suffix
    ).encode("utf-8")


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


class InferenceRemoteSession(FakeRemoteSession):
    backend: "InferenceSshBackend"

    def run(self, command: str, *, timeout: float) -> ExecResult:
        arguments = shlex.split(command)
        if len(arguments) >= 3 and Path(arguments[1]).name == "mf0_base_inference.py":
            self.backend.commands.append(command)
            if arguments[2] == "submit":
                return self._submit_inference(arguments)
            if arguments[2] == "reconcile":
                return self._reconcile_inference(arguments)
        return super().run(command, timeout=timeout)

    def _submit_inference(self, arguments: list[str]) -> ExecResult:
        task_dir = arguments[arguments.index("--task-dir") + 1]
        run_id = arguments[arguments.index("--run-id") + 1]
        request_id = arguments[arguments.index("--request-id") + 1]
        bundle_path = arguments[arguments.index("--bundle") + 1]
        runtime_path = arguments[arguments.index("--runtime-manifest") + 1]
        submission_path = arguments[arguments.index("--submission-receipt") + 1]
        runner_path = arguments[1]
        assert PurePosixPath(bundle_path).parent.name == "inputs"
        bundle_raw = self.backend.remote_files[bundle_path]
        runtime_raw = self.backend.remote_files[runtime_path]
        with zipfile.ZipFile(io.BytesIO(bundle_raw), "r") as archive:
            plan = json.loads(archive.read("run-manifest.json"))
        identity = {
            "phase": "mf0_base_inference",
            "task_dir": task_dir,
            "plan_run_id": plan["run_id"],
            "run_id": run_id,
            "request_id": request_id,
            "runner_sha256": _sha256(self.backend.remote_files[runner_path]),
            "bundle_sha256": _sha256(bundle_raw),
            "runtime_manifest_sha256": _sha256(runtime_raw),
            "toolchain_lock_sha256": plan["contracts"]["toolchain_lock"],
            "run_manifest_root_sha256": plan["root_sha256"],
            "tmux_session": "nmf-inference-"
            + hashlib.sha256(f"{run_id}:{request_id}".encode()).hexdigest()[:20],
        }
        expected = {
            "runner_sha256": arguments[arguments.index("--expected-runner-sha256") + 1],
            "bundle_sha256": arguments[arguments.index("--expected-bundle-sha256") + 1],
            "runtime_manifest_sha256": arguments[
                arguments.index("--expected-runtime-manifest-sha256") + 1
            ],
            "toolchain_lock_sha256": arguments[
                arguments.index("--expected-toolchain-lock-sha256") + 1
            ],
        }
        assert all(identity[name] == value for name, value in expected.items())
        receipt = {
            "schema": "model-factory-autodl-submission/v1",
            "state": "submitted",
            **identity,
            "created_at": "2026-08-12T00:00:00Z",
        }
        raw = _canonical(receipt)
        self.backend.remote_files[submission_path] = raw
        self.backend.inference_tasks[task_dir] = {
            "identity": identity,
            "bundle_path": bundle_path,
        }
        return ExecResult(exit_code=0, stdout=raw, stderr=b"")

    def _build_outputs(self, task_dir: str, task: dict[str, Any]) -> dict[str, Any]:
        identity = task["identity"]
        bundle_raw = self.backend.remote_files[task["bundle_path"]]
        with zipfile.ZipFile(io.BytesIO(bundle_raw), "r") as archive:
            plan = json.loads(archive.read("run-manifest.json"))
            selection = json.loads(archive.read("selection/manifest.json"))
            inputs = {
                f"selection/{chunk['input_relpath']}": archive.read(
                    f"selection/{chunk['input_relpath']}"
                )
                for chunk in selection["chunks"]
            }

        output_files: dict[str, bytes] = {}
        members: list[dict[str, Any]] = []
        for chunk in selection["chunks"]:
            chunk_id = chunk["chunk_id"]
            input_relpath = f"selection/{chunk['input_relpath']}"
            response = json.dumps(
                {"choices": [{"message": {"content": "fixture atom"}}]},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            payload = {
                "schema": "model-factory-mf0-base-inference-chunk/v1",
                "plan_run_id": plan["run_id"],
                "run_id": identity["run_id"],
                "request_id": identity["request_id"],
                "candidate_id": plan["candidate"]["id"],
                "chunk_id": chunk_id,
                "input_relpath": input_relpath,
                "input_sha256": _sha256(inputs[input_relpath]),
                "request_sha256": "a" * 64,
                "response_sha256": _sha256(response.encode("utf-8")),
                "raw_response_utf8": response,
                "http_status": 200,
                "created_at": "2026-08-12T00:00:00Z",
            }
            member_raw = _canonical(payload)
            relpath = f"chunks/{chunk_id}.json"
            output_files[relpath] = member_raw
            members.append(
                {
                    "chunk_id": chunk_id,
                    "input_relpath": input_relpath,
                    "input_sha256": _sha256(inputs[input_relpath]),
                    "relpath": relpath,
                    "sha256": _sha256(member_raw),
                    "size": len(member_raw),
                }
            )
        manifest_without_root = {
            "schema": "model-factory-mf0-base-inference-output/v1",
            "phase": "mf0_base_inference",
            "plan_run_id": plan["run_id"],
            "run_id": identity["run_id"],
            "request_id": identity["request_id"],
            "pair_id": plan["pair_id"],
            "candidate_id": plan["candidate"]["id"],
            "candidate_repository": plan["candidate"]["repository"],
            "candidate_revision": plan["candidate"]["revision"],
            "selection_generation_id": plan["selection"]["generation_id"],
            "selection_root_sha256": plan["selection"]["root_sha256"],
            "bundle_sha256": identity["bundle_sha256"],
            "runtime_manifest_sha256": identity["runtime_manifest_sha256"],
            "run_manifest_root_sha256": plan["root_sha256"],
            "runner_sha256": identity["runner_sha256"],
            "toolchain_lock_sha256": identity["toolchain_lock_sha256"],
            "candidate": plan["candidate"],
            "selection": plan["selection"],
            "contracts": plan["contracts"],
            "runtime": plan["runtime"],
            "artifacts": {
                "model_snapshot": "/fixture/model",
                "f16_gguf": {"path": "/fixture/f16.gguf", "sha256": "b" * 64},
                "q4_k_m_gguf": {"path": "/fixture/q4.gguf", "sha256": "c" * 64},
            },
            "chunk_count": 200,
            "members": members,
            "created_at": "2026-08-12T00:00:00Z",
            "root_algorithm": "sha256(canonical-json(manifest-without-root_sha256))",
        }
        if self.backend.inference_output_mutation is not None:
            self.backend.inference_output_mutation(manifest_without_root, output_files)
        manifest = {
            **manifest_without_root,
            "root_sha256": _sha256(_canonical(manifest_without_root, newline=False)),
        }
        manifest_raw = _canonical(manifest)
        all_files = {**output_files, "output-manifest.json": manifest_raw}
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for relpath, content in sorted(all_files.items()):
                archive.writestr(relpath, content)
        bundle = buffer.getvalue()
        output_root = f"{task_dir}/outputs/base-inference/{identity['run_id']}"
        manifest_path = f"{output_root}/output-manifest.json"
        bundle_path = f"{output_root}/output-bundle.zip"
        self.backend.remote_files[manifest_path] = manifest_raw
        self.backend.remote_files[bundle_path] = bundle
        return {
            "manifest": manifest,
            "manifest_raw": manifest_raw,
            "bundle": bundle,
            "manifest_path": manifest_path,
            "bundle_path": bundle_path,
        }

    def _reconcile_inference(self, arguments: list[str]) -> ExecResult:
        task_dir = arguments[arguments.index("--task-dir") + 1]
        run_id = arguments[arguments.index("--run-id") + 1]
        request_id = arguments[arguments.index("--request-id") + 1]
        task = self.backend.inference_tasks[task_dir]
        identity = task["identity"]
        assert identity["run_id"] == run_id and identity["request_id"] == request_id
        expected_flags = {
            "bundle_sha256": "--expected-bundle-sha256",
            "runtime_manifest_sha256": "--expected-runtime-manifest-sha256",
            "runner_sha256": "--expected-runner-sha256",
            "toolchain_lock_sha256": "--expected-toolchain-lock-sha256",
            "plan_run_id": "--expected-plan-run-id",
            "run_manifest_root_sha256": "--expected-run-manifest-root-sha256",
        }
        for name, flag in expected_flags.items():
            assert arguments[arguments.index(flag) + 1] == identity[name]

        outputs = self._build_outputs(task_dir, task)
        phase = {
            "schema": "nmf-phase-receipt/v1",
            "state": "succeeded",
            **identity,
            "started_at": "2026-08-12T00:00:00Z",
            "finished_at": "2026-08-12T00:01:00Z",
            "exit_code": 0,
            "completed_chunks": 200,
            "status_path": f"{task_dir}/receipts/status.json",
            "output_manifest_path": outputs["manifest_path"],
            "output_manifest_sha256": _sha256(outputs["manifest_raw"]),
            "output_bundle_path": outputs["bundle_path"],
            "output_bundle_sha256": _sha256(outputs["bundle"]),
            "output_root_sha256": outputs["manifest"]["root_sha256"],
            "command_records": [],
        }
        phase_path = f"{task_dir}/receipts/phases/mf0_base_inference.json"
        self.backend.remote_files[phase_path] = _canonical(phase)
        payload = {
            "schema": "model-factory-autodl-reconcile/v1",
            "phase": "mf0_base_inference",
            "state": "succeeded",
            "run_id": run_id,
            "request_id": request_id,
            "completed_chunks": 200,
            "status": {"state": "succeeded", "completed_chunks": 200},
            "phase_receipt": phase,
            "tmux": {
                "session": identity["tmux_session"],
                "active": False,
                "returncode": 1,
            },
        }
        return ExecResult(exit_code=0, stdout=_canonical(payload), stderr=b"")


class InferenceSshBackend(FakeSshBackend):
    def __init__(self) -> None:
        super().__init__()
        self.inference_tasks: dict[str, dict[str, Any]] = {}
        self.inference_output_mutation = None

    def connect(
        self,
        profile: RemoteProfile,
        *,
        secret: str | None,
        known_hosts_path: Path,
    ) -> InferenceRemoteSession:
        super().connect(profile, secret=secret, known_hosts_path=known_hosts_path)
        return InferenceRemoteSession(self)


def _prepare_profile(client: TestClient) -> dict[str, Any]:
    profile = client.post(
        "/api/v1/autodl/profiles",
        json={
            "name": "Inference fixture",
            "host": "connect.example.com",
            "port": 22550,
            "username": "root",
            "auth_kind": "password",
            "secret": "fixture-secret",
        },
    ).json()["data"]
    probe = client.post(f"/api/v1/autodl/profiles/{profile['id']}/probe-host-key", json={}).json()[
        "data"
    ]
    confirmed = client.post(
        f"/api/v1/autodl/profiles/{profile['id']}/probe-host-key",
        json={
            "confirmation": "confirm-exact-host-key",
            "expected_algorithm": probe["algorithm"],
            "expected_fingerprint": probe["fingerprint"],
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    host = client.post(
        f"/api/v1/autodl/profiles/{profile['id']}/preflight",
        json={"phase": "host", "request_id": "inference-host-001"},
    )
    assert host.status_code == 200, host.text
    bootstrap = client.post(
        f"/api/v1/autodl/profiles/{profile['id']}/toolchain-bootstrap",
        json={"request_id": "inference-bootstrap-001"},
    )
    assert bootstrap.status_code == 200, bootstrap.text
    task_id = bootstrap.json()["data"]["id"]
    reconciled = client.get(f"/api/v1/autodl/remote-tasks/{task_id}")
    assert reconciled.status_code == 200, reconciled.text
    assert reconciled.json()["data"]["state"] == "succeeded"
    training = client.post(
        f"/api/v1/autodl/profiles/{profile['id']}/preflight",
        json={"phase": "training", "request_id": "inference-training-001"},
    )
    assert training.status_code == 200, training.text
    assert training.json()["data"]["state"] == "succeeded"
    return profile


@pytest.fixture
def inference_workspace(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[TestClient, InferenceSshBackend, dict[str, Any], str, str]]:
    root = tmp_path_factory.mktemp("mf0-inference")
    home = root / "home"
    source_root = root / "novels"
    source_root.mkdir()
    sources: list[SelectionSource] = []
    for index in range(5):
        path = source_root / f"作品{index + 1}.txt"
        path.write_text(
            "\n".join(
                f"## 第{chapter}章\n"
                + (f"作品{index + 1}人物作出决定，随后承担结果。\n" * 140).rstrip()
                for chapter in range(1, 51)
            ),
            encoding="utf-8",
            newline="",
        )
        sources.append(SelectionSource(path=path, title=f"作品{index + 1}", author="测试作者"))
    selection_root = home / "workspace" / "mf0" / "model-selection" / "generations"
    generation = create_selection_generation(
        sources=sources,
        output_root=selection_root,
        target_chunks=200,
    )
    generation_id = str(generation["generation_id"])

    credentials = FakeCredentialStore()
    backend = InferenceSshBackend()
    app = create_app(data_dir=home, credential_store=credentials, ssh_backend=backend)
    with TestClient(app) as client:
        profile = _prepare_profile(client)
        gold_root = home / "workspace" / "mf0" / "model-selection" / "gold"
        selection_manifest = json.loads(Path(generation["manifest_path"]).read_bytes())
        connection = connect_database(home / "database" / "model-factory.sqlite3")
        try:
            connection.execute("BEGIN IMMEDIATE")
            for chunk in selection_manifest["chunks"]:
                input_payload = json.loads(
                    (Path(generation["manifest_path"]).parent / chunk["input_relpath"]).read_bytes()
                )
                payload, _items = _build_record_payload(
                    manifest=selection_manifest,
                    chunk=chunk,
                    input_payload=input_payload,
                    revision=1,
                    items=[],
                )
                relpath, target_sha256 = _write_record_asset(gold_root, payload)
                record_id = f"gold-record-{uuid.uuid4().hex}"
                connection.execute(
                    """
                    INSERT INTO mf0_selection_gold_record(
                        id, selection_generation_id, selection_root_sha256, chunk_id, work_id,
                        revision, parent_record_id, target_asset_relpath, target_sha256,
                        target_items_count
                    ) VALUES (?, ?, ?, ?, ?, 1, NULL, ?, ?, 0)
                    """,
                    (
                        record_id,
                        generation_id,
                        selection_manifest["root_sha256"],
                        chunk["chunk_id"],
                        chunk["work_id"],
                        relpath,
                        target_sha256,
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO mf0_selection_gold_record_decision(
                        id, record_id, decision, authority_kind, local_reviewer_ref,
                        policy_sha256
                    ) VALUES (?, ?, 'approved', 'human_local', 'fixture-reviewer', ?)
                    """,
                    (
                        f"gold-decision-{uuid.uuid4().hex}",
                        record_id,
                        sha256_file(GOLD_POLICY_PATH),
                    ),
                )
            connection.commit()
            frozen = freeze_gold_generation(
                connection,
                selection_output_root=selection_root,
                gold_root=gold_root,
                generation_id=generation_id,
                reviewer_ref="fixture-reviewer",
            )
        finally:
            connection.close()
        yield client, backend, profile, generation_id, frozen["gold_generation_id"]


def _create_pair(
    client: TestClient, profile_id: str, generation_id: str, gold_generation_id: str
) -> dict[str, Any]:
    response = client.post(
        "/api/v1/mf0/inference/pairs",
        json={
            "profile_id": profile_id,
            "selection_generation_id": generation_id,
            "gold_generation_id": gold_generation_id,
            "confirmation": "run-real-base-model-selection",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _insert_queue_blocker(
    client: TestClient,
    *,
    profile_id: str,
    state: str,
    suffix: str,
) -> str:
    task_id = f"fifo-blocker-{suffix}-{uuid.uuid4().hex}"
    with sqlite3.connect(client.app.state.database_path) as connection:
        connection.row_factory = sqlite3.Row
        queue_seq = int(
            connection.execute(
                "SELECT coalesce(max(queue_seq), 0) + 1 FROM autodl_remote_task "
                "WHERE profile_id = ?",
                (profile_id,),
            ).fetchone()[0]
        )
        connection.execute(
            """
            INSERT INTO autodl_remote_task(
                id, profile_id, phase, attempt_no, request_id, run_id, input_fingerprint,
                state, queue_seq, runner_sha256, toolchain_lock_sha256, remote_relpath,
                started_at
            ) VALUES (?, ?, 'bootstrap_toolchain', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                profile_id,
                f"fifo-blocker-request-{suffix}-{uuid.uuid4().hex}",
                f"fifo-blocker-run-{suffix}-{uuid.uuid4().hex}",
                "a" * 64,
                state,
                queue_seq,
                "b" * 64,
                "c" * 64,
                f"jobs/{task_id}",
                "2026-08-13T00:00:00+00:00" if state == "running" else None,
            ),
        )
    return task_id


def _finish_blocker(client: TestClient, task_id: str, state: str) -> None:
    with sqlite3.connect(client.app.state.database_path) as connection:
        connection.row_factory = sqlite3.Row
        transition_remote_task(
            connection,
            task_id,
            expected_state=state,
            state="failed",
            error_code="fixture_blocker_finished",
        )


def _complete_pair(client: TestClient, pair: dict[str, Any]) -> dict[str, Any]:
    for candidate_id in ("qwen25-7b-instruct", "qwen3-8b-nonthinking"):
        submitted = client.post(
            f"/api/v1/mf0/inference/pairs/{pair['id']}/candidates/{candidate_id}/submit",
            json={},
        )
        assert submitted.status_code == 200, submitted.text
        refreshed = client.get(f"/api/v1/mf0/inference/pairs/{pair['id']}")
        assert refreshed.status_code == 200, refreshed.text
    completed = client.get(f"/api/v1/mf0/inference/pairs/{pair['id']}")
    assert completed.status_code == 200, completed.text
    assert completed.json()["data"]["two_real_outputs_ready"] is True
    return completed.json()["data"]


def _create_study(client: TestClient, pair_id: str):
    return client.post(
        "/api/v1/mf0/evaluation/studies",
        json={
            "pair_id": pair_id,
            "confirmation": "create-anonymous-base-model-study",
        },
    )


def test_readiness_rejects_non_200_selection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        inference_service,
        "_latest_current_selection",
        lambda _root: {
            "generation_id": "selection-150",
            "root_sha256": "a" * 64,
            "manifest_sha256": "b" * 64,
            "chunk_count": 150,
            "contract_status": "current",
        },
    )
    app = create_app(
        data_dir=tmp_path,
        credential_store=FakeCredentialStore(),
        ssh_backend=InferenceSshBackend(),
    )
    with TestClient(app) as client:
        readiness = client.get("/api/v1/mf0/inference/readiness").json()["data"]
    assert readiness["gates"]["selection_current"] is True
    assert readiness["gates"]["selection_exact_200"] is False
    assert readiness["ready"] is False


def test_deleted_selection_blocks_readiness_and_pair_database_race(
    inference_workspace: tuple[TestClient, InferenceSshBackend, dict[str, Any], str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _backend, profile, generation_id, gold_generation_id = inference_workspace
    manifest = json.loads(
        (client.app.state.selection_output_root / generation_id / "manifest.json").read_bytes()
    )
    chunk = manifest["chunks"][0]
    with sqlite3.connect(client.app.state.database_path) as connection:
        # Forge the narrow state that can only occur across the service/DB race window.
        # The normal lifecycle trigger rejects deletion once frozen Gold exists.
        connection.execute("DROP TRIGGER mf0_selection_chunk_delete_locked")
        connection.execute(
            """
            INSERT INTO mf0_selection_chunk_lifecycle_event(
                id, selection_generation_id, selection_root_sha256, chunk_id, work_id,
                revision, action, authority_kind, local_reviewer_ref, reason
            ) VALUES (?, ?, ?, ?, ?, 1, 'deleted', 'human_local', ?, ?)
            """,
            (
                f"lifecycle-race-{uuid.uuid4().hex}",
                generation_id,
                manifest["root_sha256"],
                chunk["chunk_id"],
                chunk["work_id"],
                "fixture-reviewer",
                "验证正式推理数据库兜底",
            ),
        )

    readiness = client.get(
        f"/api/v1/mf0/inference/readiness?profile_id={profile['id']}"
    ).json()["data"]
    assert readiness["gates"]["selection_all_chunks_active"] is False
    assert readiness["ready"] is False

    monkeypatch.setattr(inference_service, "_selection_all_chunks_active", lambda *_args: True)
    blocked = client.post(
        "/api/v1/mf0/inference/pairs",
        json={
            "profile_id": profile["id"],
            "selection_generation_id": generation_id,
            "gold_generation_id": gold_generation_id,
            "confirmation": "run-real-base-model-selection",
        },
    )
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["error"]["code"] == "inference_selection_chunk_deleted"


def test_readiness_pair_and_two_complete_remote_outputs(
    inference_workspace: tuple[TestClient, InferenceSshBackend, dict[str, Any], str, str],
) -> None:
    client, backend, profile, generation_id, gold_generation_id = inference_workspace
    readiness = client.get(f"/api/v1/mf0/inference/readiness?profile_id={profile['id']}").json()[
        "data"
    ]
    assert readiness["ready"] is True
    assert readiness["gates"]["selection_exact_200"] is True
    assert readiness["gates"]["profile_enabled"] is True
    assert readiness["selection"]["chunk_count"] == 200
    assert readiness["gold"]["record_count"] == 200
    assert [item["candidate_id"] for item in readiness["candidates"]] == [
        "qwen25-7b-instruct",
        "qwen3-8b-nonthinking",
    ]

    with sqlite3.connect(client.app.state.database_path) as connection:
        connection.execute(
            "UPDATE remote_instance_profile SET enabled = 0 WHERE id = ?", (profile["id"],)
        )
    disabled = client.get(f"/api/v1/mf0/inference/readiness?profile_id={profile['id']}").json()[
        "data"
    ]
    assert disabled["ready"] is False
    assert disabled["gates"]["profile_enabled"] is False
    with sqlite3.connect(client.app.state.database_path) as connection:
        connection.execute(
            "UPDATE remote_instance_profile SET enabled = 1 WHERE id = ?", (profile["id"],)
        )

    pair = _create_pair(client, profile["id"], generation_id, gold_generation_id)
    assert pair["state"] == "planned"
    assert pair["two_real_outputs_ready"] is False
    assert len(pair["runtime_manifest_sha256"]) == 64
    assert [run["state"] for run in pair["runs"]] == ["planned", "planned"]
    assert (
        _create_pair(client, profile["id"], generation_id, gold_generation_id)["id"] == pair["id"]
    )

    out_of_order = client.post(
        f"/api/v1/mf0/inference/pairs/{pair['id']}/candidates/qwen3-8b-nonthinking/submit",
        json={"request_id": "inference-out-of-order-001"},
    )
    assert out_of_order.status_code == 409, out_of_order.text
    assert out_of_order.json()["error"]["code"] == "inference_baseline_required"

    for candidate_id in ("qwen25-7b-instruct", "qwen3-8b-nonthinking"):
        submitted = client.post(
            f"/api/v1/mf0/inference/pairs/{pair['id']}/candidates/{candidate_id}/submit",
            json={},
        )
        assert submitted.status_code == 200, submitted.text
        assert submitted.json()["data"]["state"] == "running"
        refreshed = client.get(f"/api/v1/mf0/inference/pairs/{pair['id']}")
        assert refreshed.status_code == 200, refreshed.text
        pair = refreshed.json()["data"]
        completed = next(item for item in pair["runs"] if item["candidate_id"] == candidate_id)
        assert completed["state"] == "succeeded", completed

    assert pair["state"] == "outputs_ready"
    assert pair["two_real_outputs_ready"] is True
    assert all(run["state"] == "succeeded" for run in pair["runs"])
    assert all(run["completed_chunks"] == 200 for run in pair["runs"])
    assert all(run["output_manifest_sha256"] for run in pair["runs"])
    plan_run_ids = {run["plan_run_id"] for run in pair["runs"]}
    assert {
        task["identity"]["runtime_manifest_sha256"]
        for task in backend.inference_tasks.values()
        if task["identity"]["plan_run_id"] in plan_run_ids
    } == {pair["runtime_manifest_sha256"]}


def test_inference_waits_in_fifo_without_remote_side_effects_then_submits(
    inference_workspace: tuple[TestClient, InferenceSshBackend, dict[str, Any], str, str],
) -> None:
    client, backend, profile, generation_id, gold_generation_id = inference_workspace
    pair = _create_pair(client, profile["id"], generation_id, gold_generation_id)
    blocker_id = _insert_queue_blocker(
        client,
        profile_id=profile["id"],
        state="running",
        suffix="active",
    )
    probes_before = backend.probe_calls
    connects_before = backend.connect_calls
    tasks_before = len(backend.inference_tasks)

    queued = client.post(
        f"/api/v1/mf0/inference/pairs/{pair['id']}"
        "/candidates/qwen25-7b-instruct/submit",
        json={"request_id": "inference-fifo-queued-001"},
    )

    assert queued.status_code == 200, queued.text
    queued_run = next(
        item
        for item in queued.json()["data"]["runs"]
        if item["candidate_id"] == "qwen25-7b-instruct"
    )
    assert queued_run["state"] == "queued"
    assert backend.probe_calls == probes_before
    assert backend.connect_calls == connects_before
    assert len(backend.inference_tasks) == tasks_before

    replay = client.post(
        f"/api/v1/mf0/inference/pairs/{pair['id']}"
        "/candidates/qwen25-7b-instruct/submit",
        json={"request_id": "inference-fifo-queued-001"},
    )
    assert replay.status_code == 200, replay.text
    with sqlite3.connect(client.app.state.database_path) as connection:
        task_count = connection.execute(
            "SELECT COUNT(*) FROM autodl_remote_task WHERE request_id = ?",
            ("inference-fifo-queued-001",),
        ).fetchone()[0]
    assert task_count == 1
    assert backend.probe_calls == probes_before
    assert backend.connect_calls == connects_before

    _finish_blocker(client, blocker_id, "running")
    submitted = client.post(
        f"/api/v1/mf0/inference/pairs/{pair['id']}"
        "/candidates/qwen25-7b-instruct/submit",
        json={"request_id": "inference-fifo-queued-001"},
    )
    assert submitted.status_code == 200, submitted.text
    submitted_run = next(
        item
        for item in submitted.json()["data"]["runs"]
        if item["candidate_id"] == "qwen25-7b-instruct"
    )
    assert submitted_run["state"] == "running"
    assert backend.probe_calls == probes_before + 1
    assert backend.connect_calls == connects_before + 1
    assert len(backend.inference_tasks) == tasks_before + 1


def test_inference_non_head_queued_task_never_starts_backend(
    inference_workspace: tuple[TestClient, InferenceSshBackend, dict[str, Any], str, str],
) -> None:
    client, backend, profile, generation_id, gold_generation_id = inference_workspace
    pair = _create_pair(client, profile["id"], generation_id, gold_generation_id)
    first_blocker_id = _insert_queue_blocker(
        client,
        profile_id=profile["id"],
        state="queued",
        suffix="head",
    )
    probes_before = backend.probe_calls
    connects_before = backend.connect_calls

    queued = client.post(
        f"/api/v1/mf0/inference/pairs/{pair['id']}"
        "/candidates/qwen25-7b-instruct/submit",
        json={"request_id": "inference-fifo-non-head-001"},
    )

    assert queued.status_code == 200, queued.text
    queued_run = next(
        item
        for item in queued.json()["data"]["runs"]
        if item["candidate_id"] == "qwen25-7b-instruct"
    )
    assert queued_run["state"] == "queued"
    assert backend.probe_calls == probes_before
    assert backend.connect_calls == connects_before
    assert backend.inference_tasks == {}

    _finish_blocker(client, first_blocker_id, "queued")
    submitted = client.post(
        f"/api/v1/mf0/inference/pairs/{pair['id']}"
        "/candidates/qwen25-7b-instruct/submit",
        json={"request_id": "inference-fifo-non-head-001"},
    )
    assert submitted.status_code == 200, submitted.text
    assert next(
        item
        for item in submitted.json()["data"]["runs"]
        if item["candidate_id"] == "qwen25-7b-instruct"
    )["state"] == "running"


def test_backend_rejects_self_consistent_wrong_chunk_set(
    inference_workspace: tuple[TestClient, InferenceSshBackend, dict[str, Any], str, str],
) -> None:
    client, backend, profile, generation_id, gold_generation_id = inference_workspace
    pair = _create_pair(client, profile["id"], generation_id, gold_generation_id)

    with sqlite3.connect(client.app.state.database_path) as connection:
        runtime_row = connection.execute(
            "SELECT runtime_manifest_relpath FROM mf0_base_inference_pair WHERE id = ?",
            (pair["id"],),
        ).fetchone()
    assert runtime_row is not None
    runtime_path = client.app.state.home / runtime_row[0]
    runtime_original = runtime_path.read_bytes()
    runtime_path.write_bytes(runtime_original + b"\n")
    invalid_runtime = client.post(
        f"/api/v1/mf0/inference/pairs/{pair['id']}/candidates/qwen25-7b-instruct/submit",
        json={"request_id": "inference-runtime-tamper-001"},
    )
    assert invalid_runtime.status_code == 200, invalid_runtime.text
    failed_run = invalid_runtime.json()["data"]["runs"][0]
    assert failed_run["state"] == "failed"
    assert failed_run["error_code"] == "inference_runtime_manifest_hash_mismatch"
    runtime_path.write_bytes(runtime_original)

    def replace_first_chunk(manifest: dict[str, Any], _files: dict[str, bytes]) -> None:
        manifest["members"][0]["chunk_id"] = "forged-chunk-id"

    backend.inference_output_mutation = replace_first_chunk
    try:
        submitted = client.post(
            f"/api/v1/mf0/inference/pairs/{pair['id']}/candidates/qwen25-7b-instruct/submit",
            json={"request_id": "inference-forged-output-001"},
        )
        assert submitted.status_code == 200, submitted.text
        rejected = client.get(f"/api/v1/mf0/inference/pairs/{pair['id']}")
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()["error"]["code"] == "inference_output_member_invalid"
        current = client.get("/api/v1/mf0/inference/pairs").json()["data"]["pairs"]
        forged_pair = next(item for item in current if item["id"] == pair["id"])
        assert forged_pair["two_real_outputs_ready"] is False
        assert forged_pair["runs"][0]["output_manifest_sha256"] is None
    finally:
        backend.inference_output_mutation = None


def test_complete_pair_enters_anonymous_scoring_review_and_unique_fallback_selection(
    inference_workspace: tuple[TestClient, InferenceSshBackend, dict[str, Any], str, str],
) -> None:
    client, _backend, profile, generation_id, gold_generation_id = inference_workspace
    pair = _create_pair(client, profile["id"], generation_id, gold_generation_id)
    pair = _complete_pair(client, pair)

    created = _create_study(client, pair["id"])
    assert created.status_code == 200, created.text
    study = created.json()["data"]
    assert study["state"] == "reviewing"
    assert study["primary_required"] == 100
    assert study["control_required"] == 10
    assert study["report"] is None

    blind = client.get(f"/api/v1/mf0/evaluation/studies/{study['id']}/blind-items/0")
    assert blind.status_code == 200, blind.text
    blind_data = blind.json()["data"]
    assert blind_data["blind"] is True
    serialized_blind = json.dumps(blind_data, ensure_ascii=False).lower()
    assert "qwen25" not in serialized_blind
    assert "qwen3" not in serialized_blind
    assert "candidate_id" not in serialized_blind
    assert "repository" not in serialized_blind
    assert "revision" not in serialized_blind
    assert "raw_content" not in serialized_blind
    assert "raw_quote_bindings" not in serialized_blind
    assert set(blind_data["a"]) == {"error_code", "items"}
    assert set(blind_data["b"]) == {"error_code", "items"}
    assert blind_data["a"]["items"] == []
    assert blind_data["b"]["items"] == []

    choices = {
        "evidence": "a",
        "subject": "a",
        "over_inference": "a",
        "classification": "a",
        "granularity": "a",
        "omission": "a",
        "overall": "a",
    }
    first = client.put(
        f"/api/v1/mf0/evaluation/studies/{study['id']}/blind-items/{blind_data['id']}/decision",
        json={"choices": choices, "reviewer_ref": "fixture-reviewer"},
    )
    assert first.status_code == 200, first.text
    assert first.json()["data"]["primary_decided"] == 1

    too_early = client.post(
        f"/api/v1/mf0/evaluation/studies/{study['id']}/finalize",
        json={
            "reviewer_ref": "fixture-reviewer",
            "confirmation": "freeze-unblind-and-select",
        },
    )
    assert too_early.status_code == 409, too_early.text
    assert too_early.json()["error"]["code"] == "blind_review_incomplete"

    with sqlite3.connect(client.app.state.database_path) as connection:
        item_rows = connection.execute(
            """
            SELECT id FROM mf0_model_selection_blind_item
            WHERE study_id = ? AND id <> ? ORDER BY ordinal
            """,
            (study["id"], blind_data["id"]),
        ).fetchall()
        encoded = json.dumps(choices, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        connection.executemany(
            """
            INSERT INTO mf0_model_selection_blind_decision(
                id, study_id, blind_item_id, revision, choices_json, reviewer_ref
            ) VALUES (?, ?, ?, 1, ?, 'fixture-reviewer')
            """,
            [
                (f"fixture-decision-{index}", study["id"], row[0], encoded)
                for index, row in enumerate(item_rows, start=1)
            ],
        )

    finalized = client.post(
        f"/api/v1/mf0/evaluation/studies/{study['id']}/finalize",
        json={
            "reviewer_ref": "fixture-reviewer",
            "confirmation": "freeze-unblind-and-select",
        },
    )
    assert finalized.status_code == 200, finalized.text
    final_study = finalized.json()["data"]
    assert final_study["state"] == "finalized"
    assert final_study["report"]["selected_candidate_id"] == "qwen25-7b-instruct"
    assert final_study["report"]["qwen3_replaces_baseline"] is False
    assert final_study["report"]["decision_reason"] == "fallback_gate_failed_or_insufficient"
    assert len(final_study["report"]["gate_results"]) == 8

    selected_base = client.get("/api/v1/mf0/evaluation/selected-base")
    assert selected_base.status_code == 200, selected_base.text
    selection = selected_base.json()["data"]["selection"]
    assert selection["study_id"] == study["id"]
    assert selection["pair_id"] == pair["id"]
    assert selection["candidate_id"] == "qwen25-7b-instruct"
    assert selection["repository"] == "Qwen/Qwen2.5-7B-Instruct"
    assert len(selection["revision"]) == 40
    assert selection["report_root_sha256"] == final_study["report"]["root_sha256"]

    replay = client.post(
        f"/api/v1/mf0/evaluation/studies/{study['id']}/finalize",
        json={
            "reviewer_ref": "fixture-reviewer",
            "confirmation": "freeze-unblind-and-select",
        },
    )
    assert replay.status_code == 200
    assert replay.json()["data"]["report"] == final_study["report"]

    frozen_decision = client.put(
        f"/api/v1/mf0/evaluation/studies/{study['id']}/blind-items/{blind_data['id']}/decision",
        json={"choices": choices, "reviewer_ref": "fixture-reviewer"},
    )
    assert frozen_decision.status_code == 409, frozen_decision.text
    assert frozen_decision.json()["error"]["code"] == "blind_review_frozen"


def test_study_requires_two_complete_outputs(
    inference_workspace: tuple[TestClient, InferenceSshBackend, dict[str, Any], str, str],
) -> None:
    client, _backend, profile, generation_id, gold_generation_id = inference_workspace
    planned = _create_pair(client, profile["id"], generation_id, gold_generation_id)

    rejected = _create_study(client, planned["id"])

    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["error"]["code"] == "selection_outputs_incomplete"


def test_study_rechecks_output_gold_and_gate_hash_anchors(
    inference_workspace: tuple[TestClient, InferenceSshBackend, dict[str, Any], str, str],
) -> None:
    client, _backend, profile, generation_id, gold_generation_id = inference_workspace
    pair = _complete_pair(
        client, _create_pair(client, profile["id"], generation_id, gold_generation_id)
    )
    database_path = client.app.state.database_path

    with sqlite3.connect(database_path) as connection:
        output_relpath = connection.execute(
            """
            SELECT output_bundle_relpath FROM mf0_base_inference_run
            WHERE pair_id = ? AND candidate_id = 'qwen25-7b-instruct'
            """,
            (pair["id"],),
        ).fetchone()[0]
        gold_relpath = connection.execute(
            "SELECT manifest_relpath FROM mf0_selection_gold_generation WHERE id = ?",
            (gold_generation_id,),
        ).fetchone()[0]
        gate_hash = connection.execute(
            "SELECT selection_gate_sha256 FROM mf0_base_inference_pair WHERE id = ?",
            (pair["id"],),
        ).fetchone()[0]

    output_path = filesystem_path(client.app.state.home / output_relpath)
    original_output = output_path.read_bytes()
    output_path.write_bytes(original_output + b"tampered")
    try:
        output_rejected = _create_study(client, pair["id"])
        assert output_rejected.status_code == 422, output_rejected.text
        assert output_rejected.json()["error"]["code"] == "inference_output_hash_mismatch"
    finally:
        output_path.write_bytes(original_output)

    gold_path = filesystem_path(client.app.state.selection_gold_root / gold_relpath)
    original_gold = gold_path.read_bytes()
    gold_path.write_bytes(original_gold + b"tampered")
    try:
        gold_rejected = _create_study(client, pair["id"])
        assert gold_rejected.status_code == 422, gold_rejected.text
        assert gold_rejected.json()["error"]["code"] in {
            "gold_manifest_invalid",
            "gold_manifest_database_anchor_mismatch",
        }
    finally:
        gold_path.write_bytes(original_gold)

    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "UPDATE mf0_base_inference_pair SET selection_gate_sha256 = ? WHERE id = ?",
            ("0" * 64, pair["id"]),
        )
    try:
        gate_rejected = _create_study(client, pair["id"])
        assert gate_rejected.status_code == 422, gate_rejected.text
        assert gate_rejected.json()["error"]["code"] == "selection_contract_mismatch"
    finally:
        with sqlite3.connect(database_path) as connection:
            connection.execute(
                "UPDATE mf0_base_inference_pair SET selection_gate_sha256 = ? WHERE id = ?",
                (gate_hash, pair["id"]),
            )


def test_second_pair_cannot_consume_the_one_time_mf0_challenge(
    inference_workspace: tuple[TestClient, InferenceSshBackend, dict[str, Any], str, str],
) -> None:
    client, _backend, profile, generation_id, gold_generation_id = inference_workspace
    first_pair = _complete_pair(
        client, _create_pair(client, profile["id"], generation_id, gold_generation_id)
    )
    first_study = _create_study(client, first_pair["id"])
    assert first_study.status_code == 200, first_study.text

    second_pair_id = f"second-pair-{uuid.uuid4().hex}"
    with sqlite3.connect(client.app.state.database_path) as connection:
        connection.execute(
            """
            INSERT INTO mf0_base_inference_pair(
                id, profile_id, selection_generation_id, selection_manifest_sha256,
                selection_root_sha256, gold_generation_id, gold_manifest_sha256,
                gold_root_sha256, model_lock_sha256, selection_gate_sha256,
                response_schema_sha256, prompt_sha256, toolchain_lock_sha256,
                bootstrap_task_id, runtime_manifest_relpath, runtime_manifest_sha256,
                chunk_count, confirmation
            )
            SELECT ?, profile_id, 'independent-second-selection', selection_manifest_sha256,
                   selection_root_sha256, gold_generation_id, gold_manifest_sha256,
                   gold_root_sha256, model_lock_sha256, selection_gate_sha256,
                   response_schema_sha256, prompt_sha256, toolchain_lock_sha256,
                   bootstrap_task_id,
                   'workspace/mf0/base-inference/pairs/second/runtime-manifest.json',
                   runtime_manifest_sha256, chunk_count, confirmation
            FROM mf0_base_inference_pair WHERE id = ?
            """,
            (second_pair_id, first_pair["id"]),
        )

    rejected = _create_study(client, second_pair_id)

    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["error"]["code"] == "base_model_challenge_already_consumed"
