from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from model_factory.candidates.service import CandidateService
from model_factory.candidates.models import BookAtomCandidateItem
from model_factory.core.database import migrate
from model_factory.datasets.assets import canonical_line, sha256
from model_factory.datasets.service import DatasetService
from model_factory.partitions.service import (
    create_partition_plan,
    freeze_partition_plan,
    set_partition_assignments,
)
from model_factory.projects.errors import Mf1DataError
from model_factory.projects.service import create_project
from model_factory.provenance import canonical_json_bytes
from model_factory.sources.models import ParserOptions
from model_factory.sources.persistence import SourceImportPersistence


def _candidate_item(quote: str) -> dict:
    return {
        "atom_kind": "dialogue",
        "title": "逐字对话",
        "observation": "人物说出了这句话",
        "interpretation": "",
        "applicability": "",
        "limitations": "",
        "model_quote": quote,
        "paragraph_id_hint": "",
        "subject_mentions": [],
        "observation_confidence": "confirmed",
        "interpretation_confidence": "inferred",
    }


def _database() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    migrate(
        connection,
        Path(__file__).parents[1] / "model_factory" / "core" / "migrations",
    )
    return connection


def _import_work(
    connection: sqlite3.Connection,
    home: Path,
    project_id: str,
    *,
    key: str,
    title: str,
    text: str,
) -> tuple[str, str, str]:
    path = home / f"{key}.txt"
    path.write_text(f"第一章 {title}\n{text}\n", encoding="utf-8")
    source = SourceImportPersistence(connection, home)
    preflight = source.preflight(
        project_id=project_id,
        request_key=key,
        file_path=path,
        title=title,
        options=ParserOptions(chunk_min_chars=1, chunk_max_chars=1000),
    )
    committed = source.commit(preflight["id"], preflight["revision"])
    document_id = str(committed["committed_document_id"])
    row = connection.execute(
        """
        SELECT c.id AS chunk_id,d.work_id FROM mf_source_chunk c
        JOIN mf_source_document d ON d.id=c.document_id
        WHERE c.document_id=? ORDER BY c.ordinal LIMIT 1
        """,
        (document_id,),
    ).fetchone()
    assert row is not None
    return document_id, str(row["chunk_id"]), str(row["work_id"])


@pytest.fixture
def mf2(tmp_path: Path) -> dict:
    connection = _database()
    project = create_project(connection, "MF-2 训练数据")
    train_quote = "青灯映着少年，他说今日必定归来。"
    train = _import_work(
        connection,
        tmp_path,
        project["id"],
        key="train-book",
        title="青灯录",
        text=train_quote,
    )
    validation = _import_work(
        connection,
        tmp_path,
        project["id"],
        key="validation-book",
        title="雪原记",
        text="北风越过孤城，旅人把旧地图收入行囊。",
    )
    plan = create_partition_plan(connection, project["id"])
    plan = set_partition_assignments(
        connection,
        plan_id=plan["id"],
        expected_revision=plan["revision"],
        assignments=[
            {"work_id": train[2], "partition": "train", "reason": "整书训练"},
            {
                "work_id": validation[2],
                "partition": "validation",
                "reason": "整书验证",
            },
        ],
    )
    plan = freeze_partition_plan(
        connection,
        workspace_root=tmp_path / "workspace",
        plan_id=plan["id"],
        expected_revision=plan["revision"],
    )
    return {
        "connection": connection,
        "home": tmp_path,
        "project": project,
        "plan": plan,
        "train": train,
        "validation": validation,
        "train_quote": train_quote,
    }


def _accept_candidate(
    connection: sqlite3.Connection,
    home: Path,
    project_id: str,
    document_id: str,
    chunk_id: str,
    quote: str,
) -> str:
    service = CandidateService(connection, home)
    attempt = service.import_attempt(
        project_id=project_id,
        document_id=document_id,
        chunk_id=chunk_id,
        origin="manual",
        model_ref="",
        raw_response={"schema": "book-atom-candidate/v1", "items": [_candidate_item(quote)]},
    )
    candidate = attempt["candidates"][0]
    accepted = service.decide(
        candidate["id"],
        expected_review_revision=1,
        decision="accepted",
        reason="逐字来源成立",
        authority_kind="human_local",
        local_reviewer_ref="local-author",
        confirmation="accept-human-local-candidate",
    )
    return str(accepted["id"])


def _approve_record(service: DatasetService, record: dict) -> dict:
    return service.decide_record(
        record["id"],
        expected_review_revision=record["review_revision"],
        decision="accepted",
        reason="完整 target 已人工确认",
        authority_kind="human_local",
        local_reviewer_ref="local-author",
    )


def _prepare_publishable_dataset(mf2: dict) -> DatasetService:
    service = DatasetService(mf2["connection"], mf2["home"])
    candidate_id = _accept_candidate(
        mf2["connection"],
        mf2["home"],
        mf2["project"]["id"],
        mf2["train"][0],
        mf2["train"][1],
        mf2["train_quote"],
    )
    for chunk_id, candidate_ids in (
        (mf2["train"][1], [candidate_id]),
        (mf2["validation"][1], []),
    ):
        _approve_record(
            service,
            service.create_record(
                project_id=mf2["project"]["id"],
                chunk_id=chunk_id,
                candidate_ids=candidate_ids,
            ),
        )
    return service


def test_empty_and_nonempty_records_need_independent_human_approval(mf2: dict) -> None:
    service = DatasetService(mf2["connection"], mf2["home"])
    candidate_id = _accept_candidate(
        mf2["connection"],
        mf2["home"],
        mf2["project"]["id"],
        mf2["train"][0],
        mf2["train"][1],
        mf2["train_quote"],
    )
    nonempty = service.create_record(
        project_id=mf2["project"]["id"],
        chunk_id=mf2["train"][1],
        candidate_ids=[candidate_id],
    )
    empty = service.create_record(
        project_id=mf2["project"]["id"],
        chunk_id=mf2["validation"][1],
        candidate_ids=[],
    )
    assert nonempty["eligibility"]["reasons"][0]["code"] == "record_not_accepted"
    assert empty["target"] == {"schema": "book-atom-candidate/v1", "items": []}
    assert _approve_record(service, nonempty)["review_state"] == "accepted"
    assert _approve_record(service, empty)["review_state"] == "accepted"


def test_one_chunk_has_one_root_and_changes_are_revisions(mf2: dict) -> None:
    service = DatasetService(mf2["connection"], mf2["home"])
    record = service.create_record(
        project_id=mf2["project"]["id"],
        chunk_id=mf2["train"][1],
        candidate_ids=[],
    )
    with pytest.raises(Mf1DataError) as raised:
        service.create_record(
            project_id=mf2["project"]["id"],
            chunk_id=mf2["train"][1],
            candidate_ids=[],
        )
    assert raised.value.code == "sample_record_chunk_already_has_root"
    revised = service.revise_record(record["id"], expected_revision_no=1, candidate_ids=[])
    assert revised["revision_no"] == 2
    assert revised["parent_revision_id"] == record["id"]
    assert revised["root_id"] == record["root_id"]


def test_old_candidate_revision_and_revoked_approval_block_dataset(mf2: dict) -> None:
    candidate_id = _accept_candidate(
        mf2["connection"],
        mf2["home"],
        mf2["project"]["id"],
        mf2["train"][0],
        mf2["train"][1],
        mf2["train_quote"],
    )
    candidates = CandidateService(mf2["connection"], mf2["home"])
    original = candidates.get_candidate(candidate_id)
    revised = candidates.revise_candidate(
        candidate_id,
        expected_revision_no=1,
        payload=BookAtomCandidateItem.model_validate(original["payload"]),
    )
    assert revised["revision_no"] == 2
    service = DatasetService(mf2["connection"], mf2["home"])
    with pytest.raises(Mf1DataError) as raised:
        service.create_record(
            project_id=mf2["project"]["id"],
            chunk_id=mf2["train"][1],
            candidate_ids=[candidate_id],
        )
    assert raised.value.code == "sample_record_candidate_ineligible"

    record = _approve_record(
        service,
        service.create_record(
            project_id=mf2["project"]["id"],
            chunk_id=mf2["train"][1],
            candidate_ids=[],
        ),
    )
    revoked = service.decide_record(
        record["id"],
        expected_review_revision=2,
        decision="revoked",
        reason="重新检查",
        authority_kind="human_local",
        local_reviewer_ref="local-author",
    )
    assert revoked["review_state"] == "pending"
    eligibility = service.eligibility(mf2["project"]["id"], mf2["plan"]["id"])
    codes = {item["code"] for item in eligibility["blockers"]}
    assert "record_not_accepted" in codes


def test_publish_is_deterministic_nonreplacing_and_keeps_provenance(mf2: dict) -> None:
    service = _prepare_publishable_dataset(mf2)
    eligibility = service.eligibility(mf2["project"]["id"], mf2["plan"]["id"])
    assert eligibility["eligible"] is True, eligibility
    assert eligibility["diagnostics"]["distributions"]["empty_sample_count"] == 1
    dataset = service.publish(mf2["project"]["id"], mf2["plan"]["id"])
    repeated = service.publish(mf2["project"]["id"], mf2["plan"]["id"])
    assert repeated["id"] == dataset["id"]
    assert {item["split"] for item in dataset["splits"]} == {"train", "validation"}
    assert len({item["work_id"] for item in dataset["members"]}) == 2
    manifest = service.manifest(dataset["id"])
    assert manifest["schema"] == "training-dataset-manifest/v1"
    assert manifest["purpose"] == "training"
    assert not any(file["path"].startswith("test") for file in manifest["files"])
    assert {file["role"] for file in manifest["files"]} == {
        "samples",
        "provenance",
        "validation_report",
    }
    assert service.validate_dataset(dataset["id"])["result"] == "passed"
    registry = (
        mf2["connection"]
        .execute("SELECT * FROM mf0_training_dataset WHERE id=?", (dataset["id"],))
        .fetchone()
    )
    assert registry is not None and registry["root_sha256"] == dataset["root_sha256"]
    snapshot = json.loads((mf2["home"] / registry["snapshot_relpath"]).read_text(encoding="utf-8"))
    assert {item["role"] for item in snapshot["files"]} == {
        "samples",
        "provenance",
        "validation_report",
    }
    registry_snapshot = mf2["home"] / registry["snapshot_relpath"]
    registry_snapshot.unlink()
    recovered = service.publish(mf2["project"]["id"], mf2["plan"]["id"])
    assert recovered["id"] == dataset["id"]
    assert registry_snapshot.is_file()
    registry_count = (
        mf2["connection"]
        .execute("SELECT count(*) AS total FROM mf0_training_dataset WHERE id=?", (dataset["id"],))
        .fetchone()
    )
    assert registry_count["total"] == 1
    root = mf2["home"] / "workspace" / Path(dataset["manifest_relpath"]).parent
    provenance = [
        json.loads(line)
        for line in (root / "provenance.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(provenance) == 2
    assert all(item["provenance"]["sample_record_decision_id"] for item in provenance)


def test_manifest_commits_pipeline_teacher_and_decision_provenance(mf2: dict) -> None:
    service = _prepare_publishable_dataset(mf2)
    dataset = service.publish(mf2["project"]["id"], mf2["plan"]["id"])
    manifest = service.manifest(dataset["id"])

    assert manifest["contract_versions"] == {
        "canonical_json": "novel-agent-canonical-json/v1",
        "dataset_manifest": "training-dataset-manifest/v1",
        "source_chunk": "novel-agent-source-chunk/v1",
        "sample": "model-factory-training-sample/v1",
        "candidate": "book-atom-candidate/v1",
        "provenance": "model-factory-training-provenance/v1",
        "validation_report": "model-factory-mf2-dataset-validation/v1",
    }
    assert set(manifest["pipeline_versions"]) == {
        "importer_normalizer",
        "chunker",
        "binder",
        "teacher_prompts",
    }
    assert manifest["pipeline_versions"]["importer_normalizer"]
    assert manifest["pipeline_versions"]["chunker"]
    assert manifest["teacher_provenance"] == {
        "profiles": [],
        "attempts": [],
        "validator_receipts": [],
        "cross_review_receipts": [],
    }
    decisions = manifest["decision_summary"]
    assert decisions["sample_records"]["accepted"] == 2
    assert decisions["sample_records"]["rejected"] == 0
    assert decisions["sample_records"]["revised"] == 0
    assert decisions["candidates"]["accepted"] == 1
    assert decisions["candidates"]["rejected"] == 0
    assert decisions["candidates"]["revised"] == 0


def _rewrite_manifest_and_db(mf2: dict, dataset: dict, mutate: object) -> None:
    """Test-only attacker simulation: change manifest then coherently re-root DB."""
    root = mf2["home"] / "workspace" / Path(dataset["manifest_relpath"]).parent
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    mutate(manifest)
    without_root = {key: value for key, value in manifest.items() if key != "root_sha256"}
    without_root["members"] = sorted(without_root["members"], key=lambda item: item["sample_id"])
    without_root["files"] = sorted(without_root["files"], key=lambda item: item["path"])
    manifest["root_sha256"] = sha256(canonical_json_bytes(without_root))
    raw = canonical_line(manifest)
    manifest_path.write_bytes(raw)
    mf2["connection"].execute("DROP TRIGGER mf_training_dataset_transition")
    mf2["connection"].execute(
        "UPDATE mf_training_dataset SET manifest_sha256=?,root_sha256=? WHERE id=?",
        (sha256(raw), manifest["root_sha256"], dataset["id"]),
    )
    mf2["connection"].commit()


@pytest.mark.parametrize(
    ("field", "mutate"),
    [
        (
            "toolchain",
            lambda manifest: manifest["toolchain"]["importer"][0].update(
                {"name": "forged-importer"}
            ),
        ),
        (
            "source_materials",
            lambda manifest: manifest["source_materials"][0].update(
                {"parser_version": "forged-parser-version"}
            ),
        ),
        (
            "teacher_provenance",
            lambda manifest: manifest.update(
                {
                    "teacher_provenance": {
                        "profiles": [
                            {
                                "id": "forged-profile",
                                "resolved_model": "forged-model",
                                "model_revision": "forged-revision",
                                "params_sha256": "0" * 64,
                                "params": {},
                            }
                        ],
                        "attempts": [],
                        "validator_receipts": [],
                        "cross_review_receipts": [],
                    }
                }
            ),
        ),
        (
            "decision_summary",
            lambda manifest: manifest["decision_summary"]["sample_records"].update(
                {"accepted": 999}
            ),
        ),
    ],
)
def test_validator_recomputes_authoritative_metadata_after_hash_coherent_reroot(
    mf2: dict, field: str, mutate: object
) -> None:
    service = _prepare_publishable_dataset(mf2)
    dataset = service.publish(mf2["project"]["id"], mf2["plan"]["id"])
    assert service.validate_dataset(dataset["id"])["result"] == "passed"

    _rewrite_manifest_and_db(mf2, dataset, mutate)

    invalid = service.validate_dataset(dataset["id"])
    assert invalid["result"] == "failed"
    assert f"manifest_{field}_authority_mismatch" in {
        item["code"] for item in invalid["errors"]
    }


def test_manifest_contract_commits_toolchain_source_and_decisions_to_root(mf2: dict) -> None:
    service = _prepare_publishable_dataset(mf2)
    dataset = service.publish(mf2["project"]["id"], mf2["plan"]["id"])
    manifest = service.manifest(dataset["id"])
    assert set(manifest["toolchain"]) == {
        "importer",
        "normalizer",
        "chunker",
        "binder",
        "schemas",
        "teacher_prompts",
    }
    assert manifest["toolchain"]["importer"]
    assert manifest["toolchain"]["normalizer"]
    assert manifest["toolchain"]["schemas"]["candidate"] == "book-atom-candidate/v1"
    assert manifest["source_materials"]
    assert manifest["root_sha256"] == sha256(
        canonical_json_bytes(
            {key: value for key, value in manifest.items() if key != "root_sha256"}
        )
    )
    assert set(manifest["teacher_provenance"]) == {
        "profiles",
        "attempts",
        "validator_receipts",
        "cross_review_receipts",
    }
    assert set(manifest["decision_summary"]) == {"sample_records", "candidates"}

    def remove_toolchain(value: dict) -> None:
        value.pop("toolchain")

    _rewrite_manifest_and_db(mf2, dataset, remove_toolchain)
    invalid = service.validate_dataset(dataset["id"])
    assert invalid["result"] == "failed"
    assert "manifest_toolchain_invalid" in {item["code"] for item in invalid["errors"]}


def test_closed_world_validator_detects_db_split_and_validation_receipt_tamper(mf2: dict) -> None:
    service = _prepare_publishable_dataset(mf2)
    dataset = service.publish(mf2["project"]["id"], mf2["plan"]["id"])
    connection = mf2["connection"]
    connection.execute("DROP TRIGGER mf_training_dataset_split_immutable_update")
    connection.execute(
        "UPDATE mf_training_dataset_split SET assignment_reason='tampered' WHERE dataset_id=?",
        (dataset["id"],),
    )
    connection.commit()
    invalid = service.validate_dataset(dataset["id"])
    assert invalid["result"] == "failed"
    assert "dataset_db_splits_mismatch" in {item["code"] for item in invalid["errors"]}

    # Restore the split then tamper the otherwise separate validation receipt.
    frozen = [
        item
        for item in service._partition_assignments(mf2["plan"]["id"])
        if item["partition"] in {"train", "validation"}
    ]
    for item in frozen:
        connection.execute(
            "UPDATE mf_training_dataset_split SET assignment_reason=? "
            "WHERE dataset_id=? AND work_id=?",
            (item["reason"], dataset["id"], item["work_id"]),
        )
    connection.execute("DROP TRIGGER mf_training_dataset_validation_immutable_update")
    connection.execute(
        "UPDATE mf_training_dataset_validation SET result='failed' WHERE dataset_id=?",
        (dataset["id"],),
    )
    connection.commit()
    invalid = service.validate_dataset(dataset["id"])
    assert invalid["result"] == "failed"
    assert "validation_db_closure_invalid" in {item["code"] for item in invalid["errors"]}


def test_closed_world_validator_rejects_unlisted_and_hash_coherent_mapping_tamper(
    mf2: dict,
) -> None:
    service = _prepare_publishable_dataset(mf2)
    dataset = service.publish(mf2["project"]["id"], mf2["plan"]["id"])
    root = mf2["home"] / "workspace" / Path(dataset["manifest_relpath"]).parent
    rogue = root / "rogue.jsonl"
    rogue.write_text("{}\n", encoding="utf-8")
    invalid = service.validate_dataset(dataset["id"])
    assert invalid["result"] == "failed"
    assert "dataset_unlisted_file" in {item["code"] for item in invalid["errors"]}
    rogue.unlink()

    provenance_path = root / "provenance.jsonl"
    provenance = [
        json.loads(line) for line in provenance_path.read_text(encoding="utf-8").splitlines()
    ]
    provenance[0]["sample_record_id"] = "sample-record-not-in-dataset"
    provenance_raw = b"".join(canonical_line(item) for item in provenance)
    provenance_path.write_bytes(provenance_raw)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    provenance_file = next(item for item in manifest["files"] if item["role"] == "provenance")
    provenance_file["sha256"] = sha256(provenance_raw)
    provenance_file["size"] = len(provenance_raw)
    without_root = {key: value for key, value in manifest.items() if key != "root_sha256"}
    without_root["members"] = sorted(without_root["members"], key=lambda item: item["sample_id"])
    without_root["files"] = sorted(without_root["files"], key=lambda item: item["path"])
    manifest["root_sha256"] = sha256(canonical_json_bytes(without_root))
    manifest_raw = canonical_line(manifest)
    manifest_path.write_bytes(manifest_raw)
    mf2["connection"].execute("DROP TRIGGER mf_training_dataset_transition")
    mf2["connection"].execute(
        "UPDATE mf_training_dataset SET manifest_sha256=?,root_sha256=? WHERE id=?",
        (sha256(manifest_raw), manifest["root_sha256"], dataset["id"]),
    )
    mf2["connection"].commit()
    invalid = service.validate_dataset(dataset["id"])
    assert invalid["result"] == "failed"
    assert "provenance_member_mapping_mismatch" in {item["code"] for item in invalid["errors"]}


def test_publish_recovers_exact_orphan_and_rejects_different_content(
    mf2: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _prepare_publishable_dataset(mf2)
    original_freeze = service._freeze_publishing_dataset

    def freeze_then_fail(*args: object, **kwargs: object) -> None:
        raise sqlite3.IntegrityError("simulated database freeze failure")

    monkeypatch.setattr(service, "_freeze_publishing_dataset", freeze_then_fail)
    with pytest.raises(Mf1DataError) as failed:
        service.publish(mf2["project"]["id"], mf2["plan"]["id"])
    assert failed.value.code == "training_dataset_publish_failed"
    pending = (
        mf2["connection"]
        .execute(
            "SELECT * FROM mf_training_dataset WHERE project_id=?",
            (mf2["project"]["id"],),
        )
        .fetchone()
    )
    assert pending is not None and pending["state"] == "publishing"
    root = mf2["home"] / "workspace" / Path(pending["manifest_relpath"]).parent
    train = root / "train.jsonl"
    expected = train.read_bytes()

    monkeypatch.setattr(service, "_freeze_publishing_dataset", original_freeze)
    train.write_bytes(expected + b"{}\n")
    with pytest.raises(Mf1DataError) as conflict:
        service.publish(mf2["project"]["id"], mf2["plan"]["id"])
    assert conflict.value.code == "training_dataset_generation_conflict"

    train.write_bytes(expected)
    recovered = service.publish(mf2["project"]["id"], mf2["plan"]["id"])
    assert recovered["id"] == pending["id"]
    assert recovered["state"] == "frozen"
    assert service.validate_dataset(recovered["id"])["result"] == "passed"


def test_frozen_dataset_tables_reject_mutation(mf2: dict) -> None:
    connection = mf2["connection"]
    service = DatasetService(connection, mf2["home"])
    service.create_record(
        project_id=mf2["project"]["id"],
        chunk_id=mf2["train"][1],
        candidate_ids=[],
    )
    with pytest.raises(sqlite3.IntegrityError, match="mf_sample_record_chunk_already_has_root"):
        with connection:
            # Trigger-level concurrency/alternate-caller guard, independent of service checks.
            connection.execute(
                """
                INSERT INTO mf_sample_record(
                    id,project_id,document_id,chunk_id,root_id,revision_no,
                    target_asset_relpath,target_asset_sha256,target_asset_byte_count,
                    target_items_count
                ) VALUES ('direct-root',?,?,?,?,1,'x',?,1,0)
                """,
                (
                    mf2["project"]["id"],
                    mf2["train"][0],
                    mf2["train"][1],
                    "direct-root",
                    "0" * 64,
                ),
            )
