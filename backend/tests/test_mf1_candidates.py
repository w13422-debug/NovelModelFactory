from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from model_factory.candidates.api import router
from model_factory.candidates.models import BookAtomCandidateItem
from model_factory.candidates.service import CandidateService
from model_factory.core.database import migrate
from model_factory.projects.errors import Mf1DataError
from model_factory.projects.service import create_project
from model_factory.server.app import create_app
from model_factory.sources.models import ParserOptions
from model_factory.sources.persistence import SourceImportPersistence


def _item(quote: str, *, title: str = "证据") -> dict:
    return {
        "atom_kind": "dialogue",
        "title": title,
        "observation": "原文出现了这句话",
        "interpretation": "",
        "applicability": "",
        "limitations": "",
        "model_quote": quote,
        "paragraph_id_hint": "",
        "subject_mentions": [],
        "observation_confidence": "confirmed",
        "interpretation_confidence": "inferred",
    }


def _response(*items: dict) -> dict:
    return {"schema": "book-atom-candidate/v1", "items": list(items)}


def _fixture(tmp_path: Path) -> tuple[sqlite3.Connection, CandidateService, dict, str, str]:
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    migrate(connection, Path(__file__).parents[1] / "model_factory" / "core" / "migrations")
    project = create_project(connection, "候选测试")
    source_path = tmp_path / "book.txt"
    source_path.write_text(
        "第一章 测试\n唯一原句。重复句。重复句。结尾。",
        encoding="utf-8",
        newline="",
    )
    sources = SourceImportPersistence(connection, tmp_path)
    imported = sources.preflight(
        project_id=project["id"],
        request_key="candidate-source",
        file_path=source_path,
        options=ParserOptions(chunk_min_chars=1, chunk_max_chars=200),
    )
    committed = sources.commit(imported["id"], imported["revision"])
    chunk = connection.execute(
        "SELECT id FROM mf_source_chunk WHERE document_id = ? ORDER BY ordinal LIMIT 1",
        (committed["committed_document_id"],),
    ).fetchone()
    assert chunk is not None
    return (
        connection,
        CandidateService(connection, tmp_path),
        project,
        str(committed["committed_document_id"]),
        str(chunk["id"]),
    )


def _import(
    service: CandidateService,
    project: dict,
    document_id: str,
    chunk_id: str,
    value: object,
) -> dict:
    return service.import_attempt(
        project_id=project["id"],
        document_id=document_id,
        chunk_id=chunk_id,
        origin="manual",
        model_ref="",
        raw_response=value,
    )


def test_invalid_attempt_is_durable_and_assets_are_read_back(tmp_path: Path) -> None:
    connection, service, project, document_id, chunk_id = _fixture(tmp_path)

    invalid = _import(service, project, document_id, chunk_id, '{"schema":')

    assert invalid["state"] == "parse_failed"
    assert invalid["parse_error_code"] == "candidate_response_json_invalid"
    assert invalid["raw_response"] == '{"schema":'
    assert invalid["parsed_response"] is None
    assert connection.execute("SELECT COUNT(*) FROM mf_atom_attempt").fetchone()[0] == 1


def test_exact_unique_ambiguous_and_not_found_are_chunk_closed_world(tmp_path: Path) -> None:
    _connection, service, project, document_id, chunk_id = _fixture(tmp_path)

    attempt = _import(
        service,
        project,
        document_id,
        chunk_id,
        _response(_item("唯一原句。"), _item("重复句。"), _item("不存在。")),
    )

    assert attempt["state"] == "bound"
    assert attempt["parsed_response"]["schema"] == "book-atom-candidate/v1"
    assert [item["binding_status"] for item in attempt["candidates"]] == [
        "exact_unique",
        "exact_ambiguous",
        "not_found",
    ]
    evidence_counts = [
        len(service.get_evidence(item["id"])["bindings"])
        for item in attempt["candidates"]
    ]
    assert evidence_counts == [1, 2, 0]


def test_ambiguous_selection_creates_manual_child_without_mutating_parent(
    tmp_path: Path,
) -> None:
    connection, service, project, document_id, chunk_id = _fixture(tmp_path)
    attempt = _import(service, project, document_id, chunk_id, _response(_item("重复句。")))
    parent = attempt["candidates"][0]

    child = service.select_binding(
        parent["id"], expected_revision_no=1, binding_ordinal=2
    )

    assert child["binding_status"] == "manual"
    assert child["revision_no"] == 2
    assert child["parent_revision_id"] == parent["id"]
    assert child["root_id"] == parent["root_id"]
    assert len(child["lineage"]) == 2
    assert service.get_candidate(parent["id"])["binding_status"] == "exact_ambiguous"
    with pytest.raises(Mf1DataError, match="已有更新 revision"):
        service.select_binding(parent["id"], expected_revision_no=1, binding_ordinal=1)
    assert connection.execute(
        "SELECT COUNT(*) FROM mf_atom_candidate WHERE root_id = ?", (parent["root_id"],)
    ).fetchone()[0] == 2


def test_accept_reject_revoke_and_review_cas(tmp_path: Path) -> None:
    _connection, service, project, document_id, chunk_id = _fixture(tmp_path)
    attempt = _import(
        service,
        project,
        document_id,
        chunk_id,
        _response(_item("唯一原句。"), _item("不存在。")),
    )
    unique, missing = attempt["candidates"]

    accepted = service.decide(
        unique["id"],
        expected_review_revision=1,
        decision="accepted",
        reason="逐字证据成立",
        authority_kind="human_local",
        local_reviewer_ref="reviewer-1",
        confirmation="accept-human-local-candidate",
    )
    assert accepted["review_state"] == "accepted" and accepted["review_revision"] == 2
    with pytest.raises(Mf1DataError, match="已变化"):
        service.decide(
            unique["id"],
            expected_review_revision=1,
            decision="revoked",
            reason="",
            authority_kind="human_local",
            local_reviewer_ref="reviewer-1",
            confirmation="",
        )
    revoked = service.decide(
        unique["id"],
        expected_review_revision=2,
        decision="revoked",
        reason="撤回",
        authority_kind="human_local",
        local_reviewer_ref="reviewer-1",
        confirmation="",
    )
    assert revoked["review_state"] == "pending" and revoked["review_revision"] == 3
    assert [item["decision"] for item in revoked["decisions"]] == ["accepted", "revoked"]

    with pytest.raises(Mf1DataError, match="只有 exact_unique"):
        service.decide(
            missing["id"],
            expected_review_revision=1,
            decision="accepted",
            reason="",
            authority_kind="human_local",
            local_reviewer_ref="reviewer-1",
            confirmation="accept-human-local-candidate",
        )
    rejected = service.decide(
        missing["id"],
        expected_review_revision=1,
        decision="rejected",
        reason="无法绑定",
        authority_kind="human_local",
        local_reviewer_ref="reviewer-1",
        confirmation="",
    )
    assert rejected["review_state"] == "rejected"
    unreviewed = service.decide(
        missing["id"],
        expected_review_revision=2,
        decision="revoked",
        reason="恢复待审核",
        authority_kind="human_local",
        local_reviewer_ref="reviewer-1",
        confirmation="",
    )
    assert unreviewed["review_state"] == "pending"


def test_decision_transition_rejects_duplicate_or_cross_decision(tmp_path: Path) -> None:
    _connection, service, project, document_id, chunk_id = _fixture(tmp_path)
    attempt = _import(service, project, document_id, chunk_id, _response(_item("唯一原句。")))
    candidate = attempt["candidates"][0]
    service.decide(
        candidate["id"], expected_review_revision=1, decision="accepted", reason="",
        authority_kind="human_local", local_reviewer_ref="reviewer-1",
        confirmation="accept-human-local-candidate",
    )
    with pytest.raises(Mf1DataError) as raised:
        service.decide(
            candidate["id"], expected_review_revision=2, decision="rejected", reason="",
            authority_kind="human_local", local_reviewer_ref="reviewer-1", confirmation="",
        )
    assert raised.value.code == "candidate_reject_state_invalid"


def test_long_paragraph_binding_is_limited_to_current_chunk(tmp_path: Path) -> None:
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    migrate(connection, Path(__file__).parents[1] / "model_factory" / "core" / "migrations")
    project = create_project(connection, "长段切块")
    source_path = tmp_path / "long.txt"
    source_path.write_text("第一章\n" + "前" * 20 + "唯一尾句" + "后" * 20, encoding="utf-8")
    source = SourceImportPersistence(connection, tmp_path)
    imported = source.preflight(
        project_id=project["id"], request_key="long-chunk", file_path=source_path,
        options=ParserOptions(chunk_min_chars=1, chunk_max_chars=12),
    )
    committed = source.commit(imported["id"], imported["revision"])
    chunks = connection.execute(
        "SELECT id FROM mf_source_chunk WHERE document_id = ? ORDER BY ordinal",
        (committed["committed_document_id"],),
    ).fetchall()
    assert len(chunks) > 1
    service = CandidateService(connection, tmp_path)
    first = service.import_attempt(
        project_id=project["id"], document_id=committed["committed_document_id"],
        chunk_id=chunks[0]["id"], origin="manual", model_ref="",
        raw_response=_response(_item("唯一尾句")),
    )
    assert first["candidates"][0]["binding_status"] == "not_found"


def test_restart_and_candidate_asset_tamper_are_detected(tmp_path: Path) -> None:
    connection, service, project, document_id, chunk_id = _fixture(tmp_path)
    attempt = _import(service, project, document_id, chunk_id, _response(_item("唯一原句。")))
    candidate_id = attempt["candidates"][0]["id"]

    restarted = CandidateService(connection, tmp_path)
    assert restarted.get_candidate(candidate_id)["attempt"]["state"] == "bound"
    row = connection.execute(
        "SELECT payload_asset_relpath FROM mf_atom_candidate WHERE id = ?", (candidate_id,)
    ).fetchone()
    assert row is not None
    (tmp_path / row["payload_asset_relpath"]).write_text("{}", encoding="utf-8")

    with pytest.raises(Mf1DataError, match="哈希校验失败"):
        restarted.get_candidate(candidate_id)


def test_revision_payload_is_strictly_rebound(tmp_path: Path) -> None:
    _connection, service, project, document_id, chunk_id = _fixture(tmp_path)
    attempt = _import(service, project, document_id, chunk_id, _response(_item("不存在。")))
    parent = attempt["candidates"][0]

    child = service.revise_candidate(
        parent["id"],
        expected_revision_no=1,
        payload=BookAtomCandidateItem.model_validate(_item("唯一原句。", title="修订")),
    )

    assert child["binding_status"] == "exact_unique"
    assert child["review_state"] == "pending"
    assert service.get_evidence(child["id"])["bindings"][0]["source_quote"] == "唯一原句。"


def test_candidate_api_attempt_and_evidence_contract(tmp_path: Path) -> None:
    connection, _service, project, document_id, chunk_id = _fixture(tmp_path)
    app = FastAPI()
    app.state.database = connection
    app.state.home = tmp_path
    app.include_router(router)
    client = TestClient(app)

    created = client.post(
        f"/api/v1/projects/{project['id']}/candidate-attempts",
        json={
            "document_id": document_id,
            "chunk_id": chunk_id,
            "origin": "manual",
            "model_ref": "",
            "raw_response": _response(_item("唯一原句。")),
        },
    )

    assert created.status_code == 200
    attempt = created.json()["data"]["attempt"]
    candidate_id = attempt["candidates"][0]["id"]
    evidence = client.get(f"/api/v1/candidates/{candidate_id}/evidence")
    assert evidence.status_code == 200
    assert evidence.json()["data"]["evidence"][0]["source_quote"] == "唯一原句。"
    assert evidence.json()["data"]["evidence"][0]["document_id"] == document_id
    assert evidence.json()["data"]["metadata"]["binding_status"] == "exact_unique"


def test_paragraph_backlinks_default_to_current_and_can_include_history(tmp_path: Path) -> None:
    _connection, service, project, document_id, chunk_id = _fixture(tmp_path)
    attempt = _import(service, project, document_id, chunk_id, _response(_item("重复句。")))
    parent = attempt["candidates"][0]
    child = service.select_binding(
        parent["id"], expected_revision_no=1, binding_ordinal=2
    )
    paragraph_id = service.get_evidence(child["id"])["bindings"][0]["paragraph_id"]

    current = service.list_paragraph_backlinks(paragraph_id)
    history = service.list_paragraph_backlinks(paragraph_id, include_history=True)

    assert len(current) == 1
    assert current[0]["candidate"]["id"] == child["id"]
    assert current[0]["candidate"]["is_current"] is True
    assert current[0]["binding"]["document_id"] == document_id
    assert len(history) == 3
    assert {item["candidate"]["id"] for item in history} == {parent["id"], child["id"]}
    assert any(item["candidate"]["is_current"] is False for item in history)


def test_paragraph_backlink_api_exposes_current_and_historical_revisions(
    tmp_path: Path,
) -> None:
    connection, service, project, document_id, chunk_id = _fixture(tmp_path)
    attempt = _import(service, project, document_id, chunk_id, _response(_item("重复句。")))
    parent = attempt["candidates"][0]
    child = service.select_binding(parent["id"], expected_revision_no=1, binding_ordinal=1)
    paragraph_id = service.get_evidence(child["id"])["bindings"][0]["paragraph_id"]
    app = FastAPI()
    app.state.database = connection
    app.state.home = tmp_path
    app.include_router(router)
    client = TestClient(app)

    current = client.get(f"/api/v1/source-paragraphs/{paragraph_id}/candidate-bindings")
    history = client.get(
        f"/api/v1/source-paragraphs/{paragraph_id}/candidate-bindings?include_history=true"
    )

    assert current.status_code == 200
    assert current.json()["data"]["include_history"] is False
    assert [item["candidate"]["id"] for item in current.json()["data"]["links"]] == [
        child["id"]
    ]
    assert history.status_code == 200
    assert history.json()["data"]["include_history"] is True
    assert len(history.json()["data"]["links"]) == 3


def test_candidate_full_app_vertical_slice_survives_restart(tmp_path: Path) -> None:
    home = tmp_path / "home"
    source_path = tmp_path / "full-app.txt"
    source_path.write_text("第一章\n少年承诺：我会回来。", encoding="utf-8")
    candidate_id = ""
    with TestClient(create_app(data_dir=home)) as client:
        project = client.post("/api/v1/projects", json={"name": "候选全链"}).json()["data"][
            "project"
        ]
        imported = client.post(
            f"/api/v1/projects/{project['id']}/sources/preflight",
            json={
                "request_key": "candidate-full-app",
                "path": str(source_path),
                "title": "候选全链",
                "author": "",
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
        attempt = client.post(
            f"/api/v1/projects/{project['id']}/candidate-attempts",
            json={
                "document_id": document_id,
                "chunk_id": chunk_id,
                "origin": "manual",
                "model_ref": "",
                "raw_response": _response(_item("我会回来。")),
            },
        )
        assert attempt.status_code == 200, attempt.text
        candidate_id = attempt.json()["data"]["attempt"]["candidates"][0]["id"]
        accepted = client.post(
            f"/api/v1/candidates/{candidate_id}/decisions",
            json={
                "expected_review_revision": 1,
                "decision": "accepted",
                "reason": "逐字成立",
                "authority_kind": "human_local",
                "local_reviewer_ref": "local-editor",
                "confirmation": "accept-human-local-candidate",
            },
        )
        assert accepted.status_code == 200, accepted.text

    with TestClient(create_app(data_dir=home)) as client:
        detail = client.get(f"/api/v1/candidates/{candidate_id}")
        assert detail.status_code == 200, detail.text
        candidate = detail.json()["data"]["candidate"]
        assert candidate["review_state"] == "accepted"
        assert candidate["attempt"]["raw_response"]
        evidence = client.get(f"/api/v1/candidates/{candidate_id}/evidence").json()["data"]
        assert evidence["evidence"][0]["source_quote"] == "我会回来。"
