from __future__ import annotations

import hashlib
import json
import sqlite3
import shutil
import uuid
from pathlib import Path
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from model_factory.mf0.contracts import (
    GOLD_POLICY_PATH,
    sha256_file,
)
from model_factory.mf0.selection import canonical_json
from model_factory.mf0.selection_service import SelectionSource, create_selection_generation
from model_factory.server.app import create_app


@pytest.fixture(scope="module")
def gold_workspace(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Path, str]]:
    root = tmp_path_factory.mktemp("mf0-gold")
    home = root / "home"
    source_root = root / "novels"
    source_root.mkdir()
    sources = []
    for index in range(5):
        path = source_root / f"作品{index + 1}.txt"
        path.write_text(
            "\n".join(
                f"## 第{chapter}章\n"
                + (f"作品{index + 1}人物作出决定，随后承担结果。\n" * 120).rstrip()
                for chapter in range(1, 41)
            ),
            encoding="utf-8",
            newline="",
        )
        sources.append(SelectionSource(path=path, title=f"作品{index + 1}", author="测试作者"))
    generation = create_selection_generation(
        sources=sources,
        output_root=home / "workspace" / "mf0" / "model-selection" / "generations",
        target_chunks=150,
    )
    yield home, str(generation["generation_id"])


def _gold_item(paragraph: dict[str, object]) -> dict[str, object]:
    quote = str(paragraph["text"])[:12]
    return {
        "atom_kind": "decision",
        "title": "人物作出关键决定",
        "observation": "人物明确作出决定。",
        "interpretation": "该决定将推动后续因果。",
        "applicability": "用于提取决定类原子。",
        "limitations": "只依据当前引文。",
        "model_quote": quote,
        "paragraph_id": paragraph["paragraph_id"],
        "paragraph_offset_start": 0,
        "subject_mentions": [{"name": "人物", "role": "actor"}],
        "observation_confidence": "confirmed",
        "interpretation_confidence": "inferred",
        "importance": "critical",
        "importance_reason": "影响后续剧情",
    }


def test_gold_api_supports_record_revision_human_approval_and_empty_gold(
    gold_workspace: tuple[Path, str],
) -> None:
    home, generation_id = gold_workspace
    app = create_app(data_dir=home)
    with TestClient(app) as client:
        overview_response = client.get(f"/api/v1/mf0/selection/generations/{generation_id}/gold")
        assert overview_response.status_code == 200, overview_response.text
        overview = overview_response.json()["data"]
        assert overview["progress"] == {
            "total": 150,
            "active_total": 150,
            "deleted": 0,
            "replacement_required": 0,
            "approved": 0,
            "draft": 0,
            "unstarted": 150,
            "ready_to_freeze": False,
            "empty_approved": 0,
            "nonempty_approved": 0,
            "approved_items": 0,
            "critical_items": 0,
            "normal_items": 0,
        }
        assert [item["work_title"] for item in overview["chunks"][:10]] == [
            f"作品{index}" for _ in range(2) for index in range(1, 6)
        ]
        assert [item["ordinal"] for item in overview["chunks"][:10]] == list(range(10))
        first_chunk_id = overview["chunks"][0]["chunk_id"]
        second_chunk_id = overview["chunks"][1]["chunk_id"]
        detail = client.get(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/chunks/{first_chunk_id}"
        ).json()["data"]
        paragraph = detail["chunk"]["paragraphs"][0]

        saved = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/chunks/"
            f"{first_chunk_id}/records",
            json={"expected_current_revision": 0, "items": [_gold_item(paragraph)]},
        )
        assert saved.status_code == 200, saved.text
        first_record = saved.json()["data"]["current_record"]
        assert first_record["revision"] == 1
        assert first_record["state"] == "draft"
        assert first_record["items"][0]["paragraph_id"] == paragraph["paragraph_id"]

        database_path = home / "database" / "model-factory.sqlite3"
        with sqlite3.connect(database_path) as connection:
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM mf0_selection_gold_record_decision"
                ).fetchone()[0]
                == 0
            )
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM mf0_selection_gold_item_decision"
                ).fetchone()[0]
                == 0
            )

        approved = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/records/"
            f"{first_record['record_id']}/approve",
            json={
                "local_reviewer_ref": "local-author",
                "confirmation": "approve-human-local-gold-record",
            },
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["data"]["current_record"]["state"] == "approved"
        with sqlite3.connect(database_path) as connection:
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM mf0_selection_gold_item_decision"
                ).fetchone()[0]
                == 1
            )
            expected_policy_sha256 = sha256_file(GOLD_POLICY_PATH)
            assert connection.execute(
                "SELECT policy_sha256 FROM mf0_selection_gold_record_decision "
                "WHERE record_id = ?",
                (first_record["record_id"],),
            ).fetchone()[0] == expected_policy_sha256
            assert connection.execute(
                "SELECT policy_sha256 FROM mf0_selection_gold_item_decision "
                "WHERE record_id = ? AND item_ordinal = 0",
                (first_record["record_id"],),
            ).fetchone()[0] == expected_policy_sha256
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(
                    """
                    INSERT INTO mf0_selection_gold_record_decision(
                        id, record_id, decision, authority_kind,
                        local_reviewer_ref, policy_sha256
                    ) VALUES (?, ?, 'revoked', 'human_local', ?, ?)
                    """,
                    (
                        f"gold-decision-{uuid.uuid4().hex}",
                        first_record["record_id"],
                        "local-author",
                        expected_policy_sha256,
                    ),
                )

        changed_item = dict(first_record["items"][0])
        changed_item["title"] = "修订后的关键决定"
        revised = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/chunks/"
            f"{first_chunk_id}/records",
            json={"expected_current_revision": 1, "items": [changed_item]},
        )
        assert revised.status_code == 200, revised.text
        second_record = revised.json()["data"]["current_record"]
        assert second_record["revision"] == 2
        assert second_record["state"] == "draft"
        assert len(revised.json()["data"]["revisions"]) == 2

        stale = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/records/"
            f"{first_record['record_id']}/approve",
            json={
                "local_reviewer_ref": "local-author",
                "confirmation": "approve-human-local-gold-record",
            },
        )
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "gold_record_stale"

        conflict = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/chunks/"
            f"{first_chunk_id}/records",
            json={"expected_current_revision": 1, "items": [changed_item]},
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "gold_revision_conflict"

        approve_second = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/records/"
            f"{second_record['record_id']}/approve",
            json={
                "local_reviewer_ref": "local-author",
                "confirmation": "approve-human-local-gold-record",
            },
        )
        assert approve_second.status_code == 200, approve_second.text

        empty = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/chunks/"
            f"{second_chunk_id}/records",
            json={"expected_current_revision": 0, "items": []},
        )
        assert empty.status_code == 200, empty.text
        empty_record = empty.json()["data"]["current_record"]
        assert empty_record["items_count"] == 0
        assert empty_record["state"] == "draft"

        wrong_empty_confirmation = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/records/"
            f"{empty_record['record_id']}/approve",
            json={
                "local_reviewer_ref": "local-author",
                "confirmation": "approve-human-local-gold-record",
            },
        )
        assert wrong_empty_confirmation.status_code == 422
        assert (
            wrong_empty_confirmation.json()["error"]["code"] == "gold_approval_confirmation_invalid"
        )
        approved_empty = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/records/"
            f"{empty_record['record_id']}/approve",
            json={
                "local_reviewer_ref": "local-author",
                "confirmation": "approve-human-local-empty-gold-record",
            },
        )
        assert approved_empty.status_code == 200, approved_empty.text

        progress = client.get(f"/api/v1/mf0/selection/generations/{generation_id}/gold").json()[
            "data"
        ]["progress"]
        assert progress["approved"] == 2
        assert progress["unstarted"] == 148
        freeze = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/freeze",
            json={
                "local_reviewer_ref": "local-author",
                "confirmation": "freeze-complete-human-approved-gold",
            },
        )
        assert freeze.status_code == 409
        assert freeze.json()["error"]["code"] == "gold_not_fully_approved"


def test_gold_api_hard_rejects_a_superseded_selection_generation(
    gold_workspace: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    home, generation_id = gold_workspace
    from model_factory.mf0 import selection_service

    hashes = selection_service.current_selection_contract_hashes()
    monkeypatch.setattr(
        selection_service,
        "current_selection_contract_hashes",
        lambda: {**hashes, "prompt": "0" * 64},
    )
    app = create_app(data_dir=home)
    with TestClient(app) as client:
        response = client.get(f"/api/v1/mf0/selection/generations/{generation_id}/gold")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "selection_generation_invalid"
    assert "superseded" in response.json()["error"]["message"]


def test_gold_chunk_can_be_deleted_restored_and_never_mutates_frozen_members(
    gold_workspace: tuple[Path, str],
) -> None:
    home, generation_id = gold_workspace
    app = create_app(data_dir=home)
    with TestClient(app) as client:
        overview = client.get(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold"
        ).json()["data"]
        target = overview["chunks"][-1]
        chunk_id = target["chunk_id"]
        detail = client.get(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/chunks/{chunk_id}"
        ).json()["data"]
        paragraph = detail["chunk"]["paragraphs"][0]
        saved = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/chunks/"
            f"{chunk_id}/records",
            json={"expected_current_revision": 0, "items": [_gold_item(paragraph)]},
        )
        assert saved.status_code == 200, saved.text
        record_id = saved.json()["data"]["current_record"]["record_id"]

        deleted = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/chunks/{chunk_id}/delete",
            json={
                "expected_lifecycle_revision": 0,
                "local_reviewer_ref": "local-author",
                "reason": "人工判定该片段不连贯",
                "confirmation": "delete-selection-chunk-from-review",
            },
        )
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["data"]["lifecycle"] == {
            "state": "deleted",
            "revision": 1,
            "reason": "人工判定该片段不连贯",
            "reviewer_ref": "local-author",
            "changed_at": deleted.json()["data"]["lifecycle"]["changed_at"],
        }

        deleted_overview = client.get(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold"
        ).json()["data"]
        assert deleted_overview["progress"]["ready_to_freeze"] is False
        assert deleted_overview["progress"]["total"] == 150
        assert deleted_overview["progress"]["active_total"] == 149
        assert deleted_overview["progress"]["deleted"] == 1
        assert deleted_overview["progress"]["replacement_required"] == 1
        assert chunk_id not in {item["chunk_id"] for item in deleted_overview["chunks"]}
        deleted_summary = next(
            item for item in deleted_overview["deleted_chunks"] if item["chunk_id"] == chunk_id
        )
        assert deleted_summary["state"] == "deleted"
        assert deleted_summary["record"]["record_id"] == record_id

        deleted_detail = client.get(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/chunks/{chunk_id}"
        )
        assert deleted_detail.status_code == 200, deleted_detail.text
        assert deleted_detail.json()["data"]["lifecycle"]["state"] == "deleted"
        blocked_save = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/chunks/"
            f"{chunk_id}/records",
            json={"expected_current_revision": 1, "items": [_gold_item(paragraph)]},
        )
        assert blocked_save.status_code == 409
        assert blocked_save.json()["error"]["code"] == "gold_chunk_deleted"
        blocked_approve = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/records/"
            f"{record_id}/approve",
            json={
                "local_reviewer_ref": "local-author",
                "confirmation": "approve-human-local-gold-record",
            },
        )
        assert blocked_approve.status_code == 409
        assert blocked_approve.json()["error"]["code"] == "gold_chunk_deleted"
        blocked_freeze = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/freeze",
            json={
                "local_reviewer_ref": "local-author",
                "confirmation": "freeze-complete-human-approved-gold",
            },
        )
        assert blocked_freeze.status_code == 409
        assert (
            blocked_freeze.json()["error"]["code"]
            == "gold_chunks_deleted_replacement_required"
        )

        database_path = home / "database" / "model-factory.sqlite3"
        with sqlite3.connect(database_path) as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM mf0_selection_gold_record WHERE id = ?", (record_id,)
            ).fetchone()[0] == 1
            event_id = connection.execute(
                "SELECT id FROM mf0_selection_chunk_lifecycle_event "
                "WHERE selection_generation_id = ? AND chunk_id = ?",
                (generation_id, chunk_id),
            ).fetchone()[0]
            with pytest.raises(sqlite3.IntegrityError, match="lifecycle_immutable"):
                connection.execute(
                    "UPDATE mf0_selection_chunk_lifecycle_event "
                    "SET reason = 'changed' WHERE id = ?",
                    (event_id,),
                )
            with pytest.raises(sqlite3.IntegrityError, match="lifecycle_immutable"):
                connection.execute(
                    "DELETE FROM mf0_selection_chunk_lifecycle_event WHERE id = ?", (event_id,)
                )

        restored = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/chunks/{chunk_id}/restore",
            json={
                "expected_lifecycle_revision": 1,
                "local_reviewer_ref": "local-author",
                "reason": "复核后恢复到有效队列",
                "confirmation": "restore-selection-chunk-to-review",
            },
        )
        assert restored.status_code == 200, restored.text
        assert restored.json()["data"]["lifecycle"]["state"] == "active"
        assert restored.json()["data"]["lifecycle"]["revision"] == 2
        restored_overview = client.get(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold"
        ).json()["data"]
        assert restored_overview["progress"]["active_total"] == 150
        assert restored_overview["progress"]["deleted"] == 0
        assert restored_overview["deleted_chunks"] == []
        restored_summary = next(
            item for item in restored_overview["chunks"] if item["chunk_id"] == chunk_id
        )
        assert restored_summary["record"]["record_id"] == record_id


def test_fully_approved_gold_freezes_nonreplace_bundle_and_detects_tampering(
    gold_workspace: tuple[Path, str], tmp_path: Path
) -> None:
    home, generation_id = gold_workspace
    from model_factory.mf0.gold_service import (
        GoldAuthoringError,
        _build_record_payload,
        _load_selection_context,
        _selection_chunk,
        _write_record_asset,
        validate_gold_generation,
    )

    app = create_app(data_dir=home)
    with TestClient(app) as client:
        database_path = home / "database" / "model-factory.sqlite3"
        gold_root = home / "workspace" / "mf0" / "model-selection" / "gold"
        generation_dir, manifest = _load_selection_context(
            home / "workspace" / "mf0" / "model-selection" / "generations",
            generation_id,
        )
        with sqlite3.connect(database_path) as connection:
            connection.row_factory = sqlite3.Row
            for chunk in manifest["chunks"]:
                current = connection.execute(
                    """
                    SELECT * FROM mf0_selection_gold_record
                    WHERE selection_generation_id = ? AND chunk_id = ?
                    ORDER BY revision DESC LIMIT 1
                    """,
                    (generation_id, chunk["chunk_id"]),
                ).fetchone()
                if current is None:
                    _chunk, _work, input_payload = _selection_chunk(
                        generation_dir, manifest, chunk["chunk_id"]
                    )
                    payload, database_items = _build_record_payload(
                        manifest=manifest,
                        chunk=chunk,
                        input_payload=input_payload,
                        revision=1,
                        items=[],
                    )
                    assert database_items == []
                    relpath, digest = _write_record_asset(gold_root, payload)
                    record_id = f"gold-record-{uuid.uuid4().hex}"
                    connection.execute(
                        """
                        INSERT INTO mf0_selection_gold_record(
                            id, selection_generation_id, selection_root_sha256, chunk_id,
                            work_id, revision, parent_record_id, target_asset_relpath,
                            target_sha256, target_items_count
                        ) VALUES (?, ?, ?, ?, ?, 1, NULL, ?, ?, 0)
                        """,
                        (
                            record_id,
                            generation_id,
                            manifest["root_sha256"],
                            chunk["chunk_id"],
                            chunk["work_id"],
                            relpath,
                            digest,
                        ),
                    )
                    current = connection.execute(
                        "SELECT * FROM mf0_selection_gold_record WHERE id = ?", (record_id,)
                    ).fetchone()
                assert current is not None
                decision = connection.execute(
                    """
                    SELECT id FROM mf0_selection_gold_record_decision
                    WHERE record_id = ? AND decision = 'approved'
                    """,
                    (current["id"],),
                ).fetchone()
                if decision is None:
                    connection.execute(
                        """
                        INSERT INTO mf0_selection_gold_record_decision(
                            id, record_id, decision, authority_kind,
                            local_reviewer_ref, policy_sha256
                        ) VALUES (?, ?, 'approved', 'human_local', 'fixture-author', ?)
                        """,
                        (
                            f"gold-decision-{uuid.uuid4().hex}",
                            current["id"],
                            sha256_file(GOLD_POLICY_PATH),
                        ),
                    )
                for item in connection.execute(
                    "SELECT ordinal FROM mf0_selection_gold_item WHERE record_id = ?",
                    (current["id"],),
                ).fetchall():
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO mf0_selection_gold_item_decision(
                            id, record_id, item_ordinal, decision, authority_kind,
                            local_reviewer_ref, policy_sha256
                        ) VALUES (?, ?, ?, 'approved', 'human_local', 'fixture-author', ?)
                        """,
                        (
                            f"gold-item-decision-{uuid.uuid4().hex}",
                            current["id"],
                            item["ordinal"],
                            sha256_file(GOLD_POLICY_PATH),
                        ),
                    )
            connection.commit()

        frozen_response = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/freeze",
            json={
                "local_reviewer_ref": "fixture-author",
                "confirmation": "freeze-complete-human-approved-gold",
            },
        )
        assert frozen_response.status_code == 200, frozen_response.text
        frozen = frozen_response.json()["data"]
        assert frozen["status"] == "pass"
        assert frozen["record_count"] == 150
        manifest_path = Path(frozen["manifest_path"])

        def validate_frozen(path: Path) -> dict[str, object]:
            with sqlite3.connect(database_path) as validation_connection:
                validation_connection.row_factory = sqlite3.Row
                return validate_gold_generation(
                    path,
                    selection_output_root=home
                    / "workspace"
                    / "mf0"
                    / "model-selection"
                    / "generations",
                    connection=validation_connection,
                )

        assert validate_frozen(manifest_path)["status"] == "pass"

        frozen_payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert len(frozen_payload["records"]) == 150
        assert all(
            len(item["item_decision_ids"]) == item["items_count"]
            for item in frozen_payload["records"]
        )
        copied = tmp_path / "tampered-gold"
        shutil.copytree(manifest_path.parent, copied)
        first_member = copied / frozen_payload["members"][0]["relpath"]
        first_member.write_bytes(first_member.read_bytes() + b"tampered")
        with pytest.raises(GoldAuthoringError, match="成员哈希"):
            validate_frozen(copied / "manifest.json")

        forged = tmp_path / "forged-approval-gold"
        shutil.copytree(manifest_path.parent, forged)
        forged_manifest_path = forged / "manifest.json"
        forged_payload = json.loads(forged_manifest_path.read_text(encoding="utf-8"))
        forged_payload["records"][0]["decision_id"] = "forged-decision-id"
        forged_without_root = {
            key: value for key, value in forged_payload.items() if key != "root_sha256"
        }
        forged_payload["root_sha256"] = hashlib.sha256(
            canonical_json(forged_without_root)
        ).hexdigest()
        forged_manifest_path.write_bytes(canonical_json(forged_payload) + b"\n")
        with pytest.raises(GoldAuthoringError, match="批准收据"):
            validate_frozen(forged_manifest_path)

        extra = tmp_path / "extra-member-gold"
        shutil.copytree(manifest_path.parent, extra)
        (extra / "UNLISTED-EXTRA.bin").write_bytes(b"extra")
        with pytest.raises(GoldAuthoringError, match="未声明"):
            validate_frozen(extra / "manifest.json")

        original_manifest_content = manifest_path.read_bytes()
        disk_payload = json.loads(original_manifest_content.decode("utf-8"))
        disk_payload["authority"]["reviewer_ref"] = "tampered-reviewer"
        disk_without_root = {
            key: value for key, value in disk_payload.items() if key != "root_sha256"
        }
        disk_payload["root_sha256"] = hashlib.sha256(
            canonical_json(disk_without_root)
        ).hexdigest()
        try:
            manifest_path.write_bytes(canonical_json(disk_payload) + b"\n")
            overview = client.get(
                f"/api/v1/mf0/selection/generations/{generation_id}/gold"
            )
            assert overview.status_code == 200, overview.text
            frozen_overview = overview.json()["data"]["frozen_generations"][0]
            assert frozen_overview["validation_status"] == "corrupt"
            assert frozen_overview["root_sha256"] == frozen["root_sha256"]
            assert frozen_overview["manifest_sha256"] == frozen["manifest_sha256"]
        finally:
            manifest_path.write_bytes(original_manifest_content)

        restored_overview = client.get(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold"
        )
        assert restored_overview.status_code == 200, restored_overview.text
        assert (
            restored_overview.json()["data"]["frozen_generations"][0]["validation_status"]
            == "valid"
        )


def test_gold_chunk_delete_is_locked_after_gold_freeze(
    gold_workspace: tuple[Path, str],
) -> None:
    home, generation_id = gold_workspace
    app = create_app(data_dir=home)
    with TestClient(app) as client:
        overview = client.get(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold"
        ).json()["data"]
        target = overview["chunks"][0]
        with sqlite3.connect(home / "database" / "model-factory.sqlite3") as connection:
            frozen_exists = connection.execute(
                "SELECT 1 FROM mf0_selection_gold_generation "
                "WHERE selection_generation_id = ? LIMIT 1",
                (generation_id,),
            ).fetchone()
            if frozen_exists is None:
                connection.execute(
                    """
                    INSERT INTO mf0_selection_gold_generation(
                        id, selection_generation_id, selection_root_sha256, manifest_relpath,
                        manifest_sha256, root_sha256, record_count, item_count, state,
                        authority_kind, local_reviewer_ref
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, 0, 'frozen', 'human_local', 'fixture-author')
                    """,
                    (
                        f"fixture-frozen-{uuid.uuid4().hex}",
                        generation_id,
                        overview["selection_root_sha256"],
                        f"fixture/{uuid.uuid4().hex}/manifest.json",
                        uuid.uuid4().hex * 2,
                        uuid.uuid4().hex * 2,
                    ),
                )
        response = client.post(
            f"/api/v1/mf0/selection/generations/{generation_id}/gold/chunks/"
            f"{target['chunk_id']}/delete",
            json={
                "expected_lifecycle_revision": target["lifecycle"]["revision"],
                "local_reviewer_ref": "local-author",
                "reason": "冻结后不允许删除",
                "confirmation": "delete-selection-chunk-from-review",
            },
        )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "gold_chunk_lifecycle_locked"
