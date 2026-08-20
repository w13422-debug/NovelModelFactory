from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from model_factory.core.database import migrate
from model_factory.partitions.service import (
    create_partition_plan,
    freeze_partition_plan,
    get_partition_plan,
    list_partition_plans,
    register_mf0_selection_reservations,
    set_partition_assignments,
)
from model_factory.provenance import work_metadata_fingerprint
from model_factory.projects.errors import Mf1DataError
from model_factory.projects.service import (
    create_project,
    create_source_work,
    list_projects,
    list_source_works,
)


def _migrate() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    root = Path(__file__).resolve().parents[1] / "model_factory" / "core" / "migrations"
    migrate(connection, root)
    return connection


def _identity(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _work(connection: sqlite3.Connection, project_id: str, seed: str) -> dict:
    return create_source_work(
        connection,
        project_id=project_id,
        title=f"中文小说 {seed}",
        author="作者",
        identity_key=_identity(seed),
    )


def _attach_leakage_fingerprint(
    connection: sqlite3.Connection, project_id: str, work_id: str, fingerprint: str
) -> None:
    alias_id = f"alias-{work_id[-12:]}"
    document_id = f"document-{work_id[-12:]}"
    connection.execute(
        """INSERT INTO mf_source_alias(
            id, project_id, work_id, display_name, raw_asset_relpath, raw_sha256
        ) VALUES (?, ?, ?, 'fixture.txt', 'source-assets/f/fixture.txt', ?)""",
        (alias_id, project_id, work_id, "b" * 64),
    )
    connection.execute(
        """INSERT INTO mf_source_document(
            id, project_id, work_id, alias_id, title, author, source_format,
            raw_asset_relpath, raw_sha256, canonical_asset_relpath, canonical_sha256,
            leakage_fingerprint, canonical_codepoints, encoding, parser_name,
            parser_version, metadata_json
        ) VALUES (?, ?, ?, ?, 'fixture', '', 'txt', ?, ?, ?, ?, ?, 0,
                  'utf-8', 'fixture', '1', '{}')""",
        (
            document_id,
            project_id,
            work_id,
            alias_id,
            "source-assets/f/fixture.txt",
            "b" * 64,
            "source-assets/f/canonical.txt",
            "c" * 64,
            fingerprint,
        ),
    )


def test_project_and_source_work_create_list_are_idempotent() -> None:
    connection = _migrate()
    project = create_project(connection, " 中文小说拆书实验 ")
    assert project["name"] == "中文小说拆书实验"
    assert project["mode"] == "book_atom_extraction"
    assert project["language"] == "zh-CN"
    assert list_projects(connection) == [project]

    first = _work(connection, project["id"], "甲")
    same = create_source_work(
        connection,
        project_id=project["id"],
        title="不会覆盖旧标题",
        author="另一作者",
        identity_key=first["identity_key"],
    )
    assert same == first
    listed = list_source_works(connection, project["id"])
    assert len(listed) == 1
    assert {key: listed[0][key] for key in first} == first
    assert listed[0]["documents"] == []
    assert listed[0]["document_id"] is None
    with pytest.raises(Mf1DataError) as raised:
        create_source_work(
            connection,
            project_id=project["id"],
            title="坏身份",
            author="",
            identity_key="A" * 64,
        )
    assert raised.value.code == "source_work_identity_invalid"


def test_draft_assignments_use_cas_and_one_partition_per_work() -> None:
    connection = _migrate()
    project = create_project(connection, "分区实验")
    a = _work(connection, project["id"], "a")
    b = _work(connection, project["id"], "b")
    plan = create_partition_plan(connection, project["id"])
    saved = set_partition_assignments(
        connection,
        plan_id=plan["id"],
        expected_revision=1,
        assignments=[
            {"work_id": a["id"], "partition": "train", "reason": "训练"},
            {"work_id": b["id"], "partition": "validation", "reason": "验证"},
        ],
    )
    assert saved["revision"] == 2
    assert [item["partition"] for item in saved["assignments"]] == ["train", "validation"]
    with pytest.raises(Mf1DataError) as stale:
        set_partition_assignments(
            connection,
            plan_id=plan["id"],
            expected_revision=1,
            assignments=[{"work_id": a["id"], "partition": "test"}],
        )
    assert stale.value.code == "partition_plan_stale"
    with pytest.raises(Mf1DataError) as duplicate:
        set_partition_assignments(
            connection,
            plan_id=plan["id"],
            expected_revision=2,
            assignments=[
                {"work_id": a["id"], "partition": "train"},
                {"work_id": a["id"], "partition": "test"},
            ],
        )
    assert duplicate.value.code == "partition_work_duplicate"


def test_cross_project_assignment_is_rejected() -> None:
    connection = _migrate()
    p1 = create_project(connection, "项目一")
    p2 = create_project(connection, "项目二")
    alien = _work(connection, p2["id"], "alien")
    plan = create_partition_plan(connection, p1["id"])
    with pytest.raises(Mf1DataError) as raised:
        set_partition_assignments(
            connection,
            plan_id=plan["id"],
            expected_revision=1,
            assignments=[{"work_id": alien["id"], "partition": "train"}],
        )
    assert raised.value.code == "partition_project_mismatch"


def test_source_work_project_cannot_move_across_project_owners(tmp_path: Path) -> None:
    connection = _migrate()
    p1 = create_project(connection, "作品归属一")
    p2 = create_project(connection, "作品归属二")
    work = _work(connection, p1["id"], "project-owner")
    _attach_leakage_fingerprint(connection, p1["id"], work["id"], "c" * 64)
    connection.commit()
    draft = create_partition_plan(connection, p1["id"])
    draft = set_partition_assignments(
        connection,
        plan_id=draft["id"],
        expected_revision=draft["revision"],
        assignments=[{"work_id": work["id"], "partition": "train"}],
    )
    frozen = create_partition_plan(connection, p1["id"])
    frozen = set_partition_assignments(
        connection,
        plan_id=frozen["id"],
        expected_revision=frozen["revision"],
        assignments=[{"work_id": work["id"], "partition": "validation"}],
    )
    frozen = freeze_partition_plan(
        connection,
        workspace_root=tmp_path,
        plan_id=frozen["id"],
        expected_revision=frozen["revision"],
    )

    with pytest.raises(sqlite3.IntegrityError, match="mf_source_work_project_immutable"):
        connection.execute(
            "UPDATE mf_source_work SET project_id = ? WHERE id = ?", (p2["id"], work["id"])
        )
    connection.rollback()

    for table in ("mf_source_work", "mf_source_alias", "mf_source_document"):
        assert connection.execute(
            f"SELECT project_id FROM {table} WHERE "
            f"{'id' if table == 'mf_source_work' else 'work_id'} = ?",
            (work["id"],),
        ).fetchone()[0] == p1["id"]
    assert get_partition_plan(connection, draft["id"])["assignments"][0]["work_id"] == work["id"]
    assert get_partition_plan(connection, frozen["id"])["assignments"][0]["work_id"] == work["id"]

    connection.execute(
        "UPDATE mf_source_work SET project_id = ? WHERE id = ?", (p1["id"], work["id"])
    )
    connection.execute("UPDATE mf_source_work SET title = '允许更新' WHERE id = ?", (work["id"],))
    connection.commit()
    assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_mf0_reserved_identity_can_only_remain_model_selection() -> None:
    connection = _migrate()
    project = create_project(connection, "永久保留")
    work = _work(connection, project["id"], "reserved")
    fingerprint = "a" * 64
    _attach_leakage_fingerprint(connection, project["id"], work["id"], fingerprint)
    connection.execute(
        """
        INSERT INTO mf_mf0_reserved_work(
            leakage_fingerprint, mf0_work_id, selection_generation_id, selection_root_sha256
        ) VALUES (?, 'old-mf0-id', 'mf0-generation', ?)
        """,
        (fingerprint, "a" * 64),
    )
    connection.commit()
    plan = create_partition_plan(connection, project["id"])
    revision = plan["revision"]
    for forbidden in ("train", "validation", "test"):
        with pytest.raises(Mf1DataError) as raised:
            set_partition_assignments(
                connection,
                plan_id=plan["id"],
                expected_revision=revision,
                assignments=[{"work_id": work["id"], "partition": forbidden}],
            )
        assert raised.value.code == "mf0_work_permanently_never_train"
    saved = set_partition_assignments(
        connection,
        plan_id=plan["id"],
        expected_revision=revision,
        assignments=[{"work_id": work["id"], "partition": "model_selection"}],
    )
    assert saved["assignments"][0]["partition"] == "model_selection"


def test_mf0_reserved_work_metadata_blocks_split_multi_document_work() -> None:
    connection = _migrate()
    project = create_project(connection, "多卷保留作品")
    identity = work_metadata_fingerprint("同一作品", "作者")
    work = create_source_work(
        connection,
        project_id=project["id"],
        title="同一作品",
        author="作者",
        identity_key=identity,
    )
    # Neither imported volume has the whole-book MF-0 body fingerprint.  The
    # metadata reservation must nevertheless protect the entire editorial work.
    for index, body_fingerprint in enumerate(("b" * 64, "c" * 64), 1):
        alias_id = f"split-alias-{index}"
        document_id = f"split-document-{index}"
        connection.execute(
            """INSERT INTO mf_source_alias(
                id, project_id, work_id, display_name, raw_asset_relpath, raw_sha256
            ) VALUES (?, ?, ?, ?, ?, ?)""",
            (
                alias_id,
                project["id"],
                work["id"],
                f"第{index}卷.txt",
                f"source-assets/{index}/raw.txt",
                f"{index}" * 64,
            ),
        )
        connection.execute(
            """INSERT INTO mf_source_document(
                id, project_id, work_id, alias_id, title, author, source_format,
                raw_asset_relpath, raw_sha256, canonical_asset_relpath, canonical_sha256,
                leakage_fingerprint, canonical_codepoints, encoding, parser_name,
                parser_version, metadata_json
            ) VALUES (?, ?, ?, ?, '同一作品', '作者', 'txt', ?, ?, ?, ?, ?, 1,
                      'utf-8', 'fixture', '1', '{}')""",
            (
                document_id,
                project["id"],
                work["id"],
                alias_id,
                f"source-assets/{index}/raw.txt",
                f"{index}" * 64,
                f"source-assets/{index}/canonical.txt",
                f"{index + 2}" * 64,
                body_fingerprint,
            ),
        )
    connection.execute(
        """INSERT INTO mf_mf0_reserved_work(
            fingerprint_kind, leakage_fingerprint, mf0_work_id,
            selection_generation_id, selection_root_sha256
        ) VALUES ('metadata', ?, 'mf0-whole-book', 'mf0-generation', ?)""",
        (identity, "d" * 64),
    )
    connection.commit()
    plan = create_partition_plan(connection, project["id"])
    revision = plan["revision"]
    for forbidden in ("train", "validation", "test"):
        with pytest.raises(Mf1DataError) as raised:
            set_partition_assignments(
                connection,
                plan_id=plan["id"],
                expected_revision=revision,
                assignments=[{"work_id": work["id"], "partition": forbidden}],
            )
        assert raised.value.code == "mf0_work_permanently_never_train"
    allowed = set_partition_assignments(
        connection,
        plan_id=plan["id"],
        expected_revision=revision,
        assignments=[{"work_id": work["id"], "partition": "model_selection"}],
    )
    assert allowed["assignments"][0]["partition"] == "model_selection"


def test_mf0_manifest_registration_records_body_and_work_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = _migrate()
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "generation_id": "mf0-generation",
                "root_sha256": "e" * 64,
                "works": [
                    {
                        "work_id": "mf0-work",
                        "title": "整本作品",
                        "author": "作者",
                        "identity_sha256": "f" * 64,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "model_factory.partitions.service.validate_selection_generation",
        lambda _path: {"status": "pass"},
    )
    assert register_mf0_selection_reservations(connection, manifest_path) == 1
    rows = connection.execute(
        """SELECT fingerprint_kind, leakage_fingerprint
           FROM mf_mf0_reserved_work ORDER BY fingerprint_kind"""
    ).fetchall()
    assert [(row["fingerprint_kind"], row["leakage_fingerprint"]) for row in rows] == [
        ("body", "f" * 64),
        ("metadata", work_metadata_fingerprint("整本作品", "作者")),
    ]


def test_mf0_exact_fragment_witness_blocks_renamed_split_work() -> None:
    connection = _migrate()
    project = create_project(connection, "改名分卷")
    work = _work(connection, project["id"], "renamed-volume")
    _attach_leakage_fingerprint(connection, project["id"], work["id"], "1" * 64)
    document_id = connection.execute(
        "SELECT id FROM mf_source_document WHERE work_id = ?", (work["id"],)
    ).fetchone()[0]
    connection.execute(
        """INSERT INTO mf_source_document_mf0_match(
            document_id, mf0_work_id, selection_generation_id,
            selection_root_sha256, match_kind, matched_codepoints
        ) VALUES (?, 'mf0-original', 'mf0-generation', ?, 'exact_fragment', 2048)""",
        (document_id, "2" * 64),
    )
    connection.commit()
    plan = create_partition_plan(connection, project["id"])
    revision = plan["revision"]
    for forbidden in ("train", "validation", "test"):
        with pytest.raises(Mf1DataError) as raised:
            set_partition_assignments(
                connection,
                plan_id=plan["id"],
                expected_revision=revision,
                assignments=[{"work_id": work["id"], "partition": forbidden}],
            )
        assert raised.value.code == "mf0_work_permanently_never_train"
    allowed = set_partition_assignments(
        connection,
        plan_id=plan["id"],
        expected_revision=revision,
        assignments=[{"work_id": work["id"], "partition": "model_selection"}],
    )
    assert allowed["assignments"][0]["partition"] == "model_selection"


def test_partition_service_requires_evidence_context_when_body_reservations_exist() -> None:
    connection = _migrate()
    project = create_project(connection, "证据上下文")
    work = _work(connection, project["id"], "renamed-with-missing-evidence")
    connection.execute(
        """INSERT INTO mf_mf0_reserved_work(
            fingerprint_kind, leakage_fingerprint, mf0_work_id,
            selection_generation_id, selection_root_sha256
        ) VALUES ('body', ?, 'missing-work', 'missing-generation', ?)""",
        ("a" * 64, "b" * 64),
    )
    connection.commit()
    plan = create_partition_plan(connection, project["id"])
    with pytest.raises(Mf1DataError) as raised:
        set_partition_assignments(
            connection,
            plan_id=plan["id"],
            expected_revision=plan["revision"],
            assignments=[{"work_id": work["id"], "partition": "train"}],
        )
    assert raised.value.code == "mf0_selection_evidence_context_required"

    allowed = set_partition_assignments(
        connection,
        plan_id=plan["id"],
        expected_revision=plan["revision"],
        assignments=[{"work_id": work["id"], "partition": "model_selection"}],
    )
    assert allowed["assignments"][0]["partition"] == "model_selection"


def test_freeze_publishes_canonical_nonreplace_manifest_and_is_immutable(
    tmp_path: Path,
) -> None:
    connection = _migrate()
    project = create_project(connection, "冻结计划")
    work = _work(connection, project["id"], "freeze")
    plan = create_partition_plan(connection, project["id"])
    plan = set_partition_assignments(
        connection,
        plan_id=plan["id"],
        expected_revision=1,
        assignments=[{"work_id": work["id"], "partition": "train", "reason": "正式训练"}],
    )
    frozen = freeze_partition_plan(
        connection,
        workspace_root=tmp_path,
        plan_id=plan["id"],
        expected_revision=plan["revision"],
    )
    assert frozen["state"] == "frozen"
    manifest_path = tmp_path / frozen["manifest_relpath"]
    raw = manifest_path.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == frozen["manifest_sha256"]
    payload = json.loads(raw)
    root_payload = {key: value for key, value in payload.items() if key != "root_sha256"}
    from model_factory.mf0.selection import canonical_json

    assert hashlib.sha256(canonical_json(root_payload)).hexdigest() == frozen["root_sha256"]
    assert freeze_partition_plan(
        connection,
        workspace_root=tmp_path,
        plan_id=plan["id"],
        expected_revision=0,
    ) == frozen
    with pytest.raises(Mf1DataError) as raised:
        set_partition_assignments(
            connection,
            plan_id=plan["id"],
            expected_revision=frozen["revision"],
            assignments=[{"work_id": work["id"], "partition": "test"}],
        )
    assert raised.value.code == "partition_plan_frozen"
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        connection.execute(
            "UPDATE mf_work_partition_assignment SET partition = 'test' WHERE plan_id = ?",
            (plan["id"],),
        )
    connection.rollback()
    assert get_partition_plan(connection, plan["id"]) == frozen
    assert list_partition_plans(connection, project["id"]) == [frozen]
    assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_existing_different_manifest_is_never_replaced(tmp_path: Path) -> None:
    connection = _migrate()
    project = create_project(connection, "碰撞")
    work = _work(connection, project["id"], "collision")
    plan = create_partition_plan(connection, project["id"])
    plan = set_partition_assignments(
        connection,
        plan_id=plan["id"],
        expected_revision=1,
        assignments=[{"work_id": work["id"], "partition": "train"}],
    )
    collision = tmp_path / project["root_relpath"] / "partition-plans" / plan["id"]
    collision.mkdir(parents=True)
    (collision / "manifest.json").write_text("not ours", encoding="utf-8")
    with pytest.raises(Mf1DataError) as raised:
        freeze_partition_plan(
            connection,
            workspace_root=tmp_path,
            plan_id=plan["id"],
            expected_revision=plan["revision"],
        )
    assert raised.value.code == "partition_manifest_collision"
    assert (collision / "manifest.json").read_text(encoding="utf-8") == "not ours"
    assert get_partition_plan(connection, plan["id"])["state"] == "draft"


def test_freeze_database_failure_removes_manifest_and_leaves_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = _migrate()
    project = create_project(connection, "冻结失败")
    work = _work(connection, project["id"], "freeze-failure")
    plan = create_partition_plan(connection, project["id"])
    plan = set_partition_assignments(
        connection,
        plan_id=plan["id"],
        expected_revision=1,
        assignments=[{"work_id": work["id"], "partition": "train"}],
    )

    from model_factory.partitions import service

    original_atomic = service._atomic

    @contextmanager
    def fail_after_publish(target: sqlite3.Connection):
        with original_atomic(target):
            raise sqlite3.OperationalError("injected database failure")
            yield

    monkeypatch.setattr(service, "_atomic", fail_after_publish)
    with pytest.raises(Mf1DataError) as raised:
        freeze_partition_plan(
            connection,
            workspace_root=tmp_path,
            plan_id=plan["id"],
            expected_revision=plan["revision"],
        )
    assert raised.value.code == "partition_plan_freeze_failed"
    assert not (
        tmp_path / project["root_relpath"] / "partition-plans" / plan["id"]
    ).exists()
    assert get_partition_plan(connection, plan["id"])["state"] == "draft"


def test_assignment_cannot_be_moved_into_or_out_of_frozen_plan() -> None:
    connection = _migrate()
    project = create_project(connection, "冻结分区旁路")
    first = _work(connection, project["id"], "frozen")
    second = _work(connection, project["id"], "draft")
    frozen_plan = create_partition_plan(connection, project["id"])
    frozen_plan = set_partition_assignments(
        connection,
        plan_id=frozen_plan["id"],
        expected_revision=1,
        assignments=[{"work_id": first["id"], "partition": "train"}],
    )
    draft_plan = create_partition_plan(connection, project["id"])
    set_partition_assignments(
        connection,
        plan_id=draft_plan["id"],
        expected_revision=1,
        assignments=[{"work_id": second["id"], "partition": "validation"}],
    )
    # Freeze directly inside SQLite so this test focuses only on trigger invariants.
    connection.execute("DROP TRIGGER mf_work_partition_plan_update_guard")
    connection.execute("DROP TRIGGER mf_work_partition_plan_freeze_snapshot_guard")
    connection.execute(
        """
        UPDATE mf_work_partition_plan
        SET state = 'frozen', manifest_relpath = 'manifest.json',
            manifest_sha256 = ?, root_sha256 = ?, frozen_at = '2026-08-12T00:00:00Z'
        WHERE id = ?
        """,
        ("a" * 64, "b" * 64, frozen_plan["id"]),
    )
    connection.commit()

    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        connection.execute(
            "UPDATE mf_work_partition_assignment SET plan_id = ? WHERE plan_id = ?",
            (frozen_plan["id"], draft_plan["id"]),
        )
    connection.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        connection.execute(
            "UPDATE mf_work_partition_assignment SET plan_id = ? WHERE plan_id = ?",
            (draft_plan["id"], frozen_plan["id"]),
        )


def test_frozen_plan_reads_manifest_snapshot_not_live_work(tmp_path: Path) -> None:
    connection = _migrate()
    project = create_project(connection, "冻结快照")
    work = _work(connection, project["id"], "snapshot")
    plan = create_partition_plan(connection, project["id"])
    plan = set_partition_assignments(
        connection,
        plan_id=plan["id"],
        expected_revision=1,
        assignments=[{"work_id": work["id"], "partition": "train", "reason": "原始"}],
    )
    frozen = freeze_partition_plan(
        connection,
        workspace_root=tmp_path,
        plan_id=plan["id"],
        expected_revision=plan["revision"],
    )
    manifest = json.loads((tmp_path / frozen["manifest_relpath"]).read_text(encoding="utf-8"))
    connection.execute("UPDATE mf_source_work SET title = '已变更' WHERE id = ?", (work["id"],))
    connection.commit()
    reread = get_partition_plan(connection, plan["id"])
    assert reread == frozen
    assert reread["assignments"] == frozen["assignments"]
    assert manifest["assignments"][0]["work_id"] == work["id"]
