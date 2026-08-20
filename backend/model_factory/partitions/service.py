from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

from model_factory.mf0.selection import (
    SelectionPreparationError,
    canonical_json,
    validate_selection_generation,
)
from model_factory.provenance import work_metadata_fingerprint
from model_factory.projects.errors import Mf1DataError
from model_factory.projects.service import get_project


PLAN_SCHEMA = "model-factory-work-partition-plan/v1"
PARTITIONS = frozenset({"model_selection", "train", "validation", "test"})


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


@contextmanager
def _atomic(connection: sqlite3.Connection) -> Iterator[None]:
    savepoint = f"mf1_{uuid.uuid4().hex}"
    nested = connection.in_transaction
    try:
        if nested:
            connection.execute(f"SAVEPOINT {savepoint}")
        else:
            connection.execute("BEGIN IMMEDIATE")
        yield
        if nested:
            connection.execute(f"RELEASE SAVEPOINT {savepoint}")
        else:
            connection.commit()
    except BaseException:
        if nested:
            connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            connection.execute(f"RELEASE SAVEPOINT {savepoint}")
        else:
            connection.rollback()
        raise


def _plan_row(connection: sqlite3.Connection, plan_id: str) -> sqlite3.Row:
    row = connection.execute(
        "SELECT * FROM mf_work_partition_plan WHERE id = ?", (plan_id,)
    ).fetchone()
    if row is None:
        raise Mf1DataError("partition_plan_not_found", "作品分区计划不存在", status_code=404)
    return row


def _assignments(connection: sqlite3.Connection, plan_id: str) -> list[dict[str, Any]]:
    plan = _plan_row(connection, plan_id)
    if plan["state"] == "frozen":
        rows = connection.execute(
            """
            SELECT work_id, partition, reason, title, author, identity_key
            FROM mf_work_partition_assignment_snapshot
            WHERE plan_id = ?
            ORDER BY CASE partition
                WHEN 'model_selection' THEN 0
                WHEN 'train' THEN 1
                WHEN 'validation' THEN 2
                WHEN 'test' THEN 3
                ELSE 4
            END, identity_key, work_id
            """,
            (plan_id,),
        ).fetchall()
        return [_assignment_dict(row) for row in rows]
    rows = connection.execute(
        """
        SELECT a.work_id, a.partition, a.reason, w.title, w.author, w.identity_key
        FROM mf_work_partition_assignment a
        JOIN mf_source_work w ON w.id = a.work_id
        WHERE a.plan_id = ?
        ORDER BY CASE a.partition
            WHEN 'model_selection' THEN 0
            WHEN 'train' THEN 1
            WHEN 'validation' THEN 2
            WHEN 'test' THEN 3
            ELSE 4
        END, w.identity_key, a.work_id
        """,
        (plan_id,),
    ).fetchall()
    return [_assignment_dict(row) for row in rows]


def _assignment_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "work_id": str(row["work_id"]),
        "partition": str(row["partition"]),
        "reason": str(row["reason"]),
        "title": str(row["title"]),
        "author": str(row["author"]),
        "identity_key": str(row["identity_key"]),
    }


def _plan_dict(connection: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "project_id": str(row["project_id"]),
        "generation_no": int(row["generation_no"]),
        "revision": int(row["revision"]),
        "state": str(row["state"]),
        "manifest_relpath": row["manifest_relpath"],
        "manifest_sha256": row["manifest_sha256"],
        "root_sha256": row["root_sha256"],
        "created_at": str(row["created_at"]),
        "frozen_at": row["frozen_at"],
        "assignments": _assignments(connection, str(row["id"])),
    }


def create_partition_plan(connection: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    get_project(connection, project_id)
    plan_id = f"partition-plan-{uuid.uuid4().hex}"
    try:
        with _atomic(connection):
            generation_no = int(
                connection.execute(
                    """
                    SELECT COALESCE(MAX(generation_no), 0) + 1
                    FROM mf_work_partition_plan WHERE project_id = ?
                    """,
                    (project_id,),
                ).fetchone()[0]
            )
            connection.execute(
                """
                INSERT INTO mf_work_partition_plan(id, project_id, generation_no)
                VALUES (?, ?, ?)
                """,
                (plan_id, project_id, generation_no),
            )
    except sqlite3.Error as error:
        raise Mf1DataError("partition_plan_create_failed", "无法创建作品分区计划") from error
    return get_partition_plan(connection, plan_id)


def _normalize_assignments(items: Sequence[dict[str, Any]]) -> list[dict[str, str]]:
    if not items:
        raise Mf1DataError("partition_assignments_required", "作品分区不能为空", status_code=422)
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise Mf1DataError("partition_assignment_invalid", "作品分区条目无效", status_code=422)
        work_id = item.get("work_id")
        partition = item.get("partition")
        reason = item.get("reason", "")
        if not isinstance(work_id, str) or not work_id or work_id in seen:
            raise Mf1DataError(
                "partition_work_duplicate", "同一作品在计划中只能出现一次", status_code=422
            )
        if partition not in PARTITIONS:
            raise Mf1DataError("partition_value_invalid", "作品分区类型无效", status_code=422)
        if not isinstance(reason, str) or len(reason) > 1000:
            raise Mf1DataError("partition_reason_invalid", "作品分区理由无效", status_code=422)
        seen.add(work_id)
        result.append({"work_id": work_id, "partition": partition, "reason": reason.strip()})
    return sorted(result, key=lambda value: value["work_id"])


def _validate_plan_assignments(
    connection: sqlite3.Connection,
    *,
    project_id: str,
    assignments: Sequence[dict[str, str]],
) -> None:
    for item in assignments:
        work = connection.execute(
            "SELECT project_id, identity_key, status FROM mf_source_work WHERE id = ?",
            (item["work_id"],),
        ).fetchone()
        if work is None:
            raise Mf1DataError("source_work_not_found", "来源作品不存在", status_code=404)
        if work["project_id"] != project_id:
            raise Mf1DataError("partition_project_mismatch", "作品不属于当前项目")
        if work["status"] != "active":
            raise Mf1DataError("partition_work_inactive", "已失效作品不能进入分区计划")
        reserved = connection.execute(
            """
            SELECT 1
            WHERE EXISTS (
                SELECT 1 FROM mf_mf0_reserved_work r
                WHERE
                    (r.fingerprint_kind = 'metadata' AND r.leakage_fingerprint = ?)
                    OR
                    (r.fingerprint_kind = 'body' AND EXISTS (
                        SELECT 1 FROM mf_source_document d
                        WHERE d.work_id = ?
                          AND d.leakage_fingerprint = r.leakage_fingerprint
                    ))
            )
            OR EXISTS (
                SELECT 1
                FROM mf_source_document d
                JOIN mf_source_document_mf0_match m ON m.document_id = d.id
                WHERE d.work_id = ?
            )
            LIMIT 1
            """,
            (work["identity_key"], item["work_id"], item["work_id"]),
        ).fetchone()
        if reserved is not None and item["partition"] != "model_selection":
            raise Mf1DataError(
                "mf0_work_permanently_never_train",
                "MF-0 模型选型保留作品只能属于 model_selection，不能进入训练、验证或测试",
                details={"work_id": item["work_id"], "partition": item["partition"]},
            )


def prepare_mf0_partition_evidence(
    connection: sqlite3.Connection, *, data_home: Path, selection_output_root: Path
) -> int:
    """Synchronize/backfill the authority required by every partition caller."""

    registered = sync_mf0_selection_reservations(connection, selection_output_root)
    from model_factory.sources.persistence import SourceImportPersistence

    SourceImportPersistence(connection, data_home).backfill_mf0_content_matches(strict=True)
    return registered


def _require_mf0_evidence_context(
    connection: sqlite3.Connection,
    assignments: Sequence[dict[str, str]],
    evidence_context: tuple[Path, Path] | None,
) -> None:
    if evidence_context is not None:
        data_home, selection_output_root = evidence_context
        prepare_mf0_partition_evidence(
            connection,
            data_home=data_home,
            selection_output_root=selection_output_root,
        )
        return
    if not any(item["partition"] != "model_selection" for item in assignments):
        return
    if connection.execute(
        "SELECT 1 FROM mf_mf0_reserved_work WHERE fingerprint_kind = 'body' LIMIT 1"
    ).fetchone():
        raise Mf1DataError(
            "mf0_selection_evidence_context_required",
            "存在 MF-0 永久保留作品；训练类分区必须先复验并回填来源证据",
        )


def set_partition_assignments(
    connection: sqlite3.Connection,
    *,
    plan_id: str,
    expected_revision: int,
    assignments: Sequence[dict[str, Any]],
    evidence_context: tuple[Path, Path] | None = None,
) -> dict[str, Any]:
    normalized = _normalize_assignments(assignments)
    row = _plan_row(connection, plan_id)
    if row["state"] != "draft":
        raise Mf1DataError("partition_plan_frozen", "冻结的作品分区计划不可修改")
    if int(row["revision"]) != expected_revision:
        raise Mf1DataError(
            "partition_plan_stale",
            "作品分区计划已被修改，请刷新后重试",
            details={
                "expected_revision": expected_revision,
                "actual_revision": int(row["revision"]),
            },
        )
    _validate_plan_assignments(
        connection, project_id=str(row["project_id"]), assignments=normalized
    )
    _require_mf0_evidence_context(connection, normalized, evidence_context)
    try:
        with _atomic(connection):
            changed = connection.execute(
                """
                UPDATE mf_work_partition_plan SET revision = revision + 1
                WHERE id = ? AND state = 'draft' AND revision = ?
                """,
                (plan_id, expected_revision),
            ).rowcount
            if changed != 1:
                raise Mf1DataError("partition_plan_stale", "作品分区计划已被修改，请刷新后重试")
            connection.execute(
                "DELETE FROM mf_work_partition_assignment WHERE plan_id = ?", (plan_id,)
            )
            connection.executemany(
                """
                INSERT INTO mf_work_partition_assignment(plan_id, work_id, partition, reason)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (plan_id, item["work_id"], item["partition"], item["reason"])
                    for item in normalized
                ],
            )
    except sqlite3.Error as error:
        raise Mf1DataError("partition_assignment_failed", "无法保存作品分区") from error
    return get_partition_plan(connection, plan_id)


def register_mf0_selection_reservations(
    connection: sqlite3.Connection, manifest_path: Path
) -> int:
    try:
        validation = validate_selection_generation(manifest_path)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, SelectionPreparationError) as error:
        raise Mf1DataError(
            "mf0_selection_manifest_invalid", "无法读取 MF-0 选型 manifest"
        ) from error
    if validation.get("status") != "pass":
        raise Mf1DataError("mf0_selection_manifest_invalid", "MF-0 选型 manifest 未通过验证")
    rows = []
    try:
        works = manifest["works"]
        generation_id = manifest["generation_id"]
        root_sha256 = manifest["root_sha256"]
        if not isinstance(works, list):
            raise TypeError("works")
        for work in works:
            if not isinstance(work, dict):
                raise TypeError("work")
            fingerprint = work.get("identity_sha256")
            mf0_work_id = work.get("work_id")
            title = work.get("title")
            author = work.get("author")
            if not isinstance(fingerprint, str) or len(fingerprint) != 64:
                raise ValueError("fingerprint")
            if not isinstance(mf0_work_id, str) or not mf0_work_id:
                raise ValueError("work_id")
            if not isinstance(title, str) or not isinstance(author, str):
                raise ValueError("work metadata")
            rows.extend(
                (
                    ("body", fingerprint, mf0_work_id, generation_id, root_sha256),
                    (
                        "metadata",
                        work_metadata_fingerprint(title, author),
                        mf0_work_id,
                        generation_id,
                        root_sha256,
                    ),
                )
            )
    except (KeyError, TypeError, ValueError) as error:
        raise Mf1DataError(
            "mf0_selection_manifest_invalid", "MF-0 选型 manifest 结构无效"
        ) from error
    try:
        with _atomic(connection):
            connection.executemany(
                """
                INSERT INTO mf_mf0_reserved_work(
                    fingerprint_kind, leakage_fingerprint, mf0_work_id,
                    selection_generation_id, selection_root_sha256
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(fingerprint_kind, leakage_fingerprint, selection_generation_id)
                DO NOTHING
                """,
                rows,
            )
    except sqlite3.Error as error:
        raise Mf1DataError("mf0_reservation_register_failed", "无法登记 MF-0 保留作品") from error
    return len(rows) // 2


def sync_mf0_selection_reservations(connection: sqlite3.Connection, output_root: Path) -> int:
    """Register every currently verified MF-0 generation, restart-safe and idempotent."""

    root = output_root.expanduser().resolve()
    if not root.is_dir():
        return 0
    registered = 0
    for manifest_path in sorted(root.glob("*/manifest.json")):
        try:
            registered += register_mf0_selection_reservations(connection, manifest_path)
        except Mf1DataError:
            # An invalid/superseded folder is not a verified generation and is
            # intentionally excluded from automatic registration.
            continue
    return registered


def _safe_project_root(workspace_root: Path, root_relpath: str) -> Path:
    supplied = Path(root_relpath)
    if supplied.is_absolute() or ".." in supplied.parts or supplied.as_posix() != root_relpath:
        raise Mf1DataError("project_root_invalid", "项目存储路径无效")
    root = workspace_root.resolve()
    target = (root / supplied).resolve()
    if root not in target.parents:
        raise Mf1DataError("project_root_invalid", "项目存储路径越界")
    return target


def _manifest_payload(row: sqlite3.Row, assignments: Sequence[dict[str, Any]]) -> dict[str, Any]:
    members = [
        {
            "work_id": item["work_id"],
            "identity_key": item["identity_key"],
            "partition": item["partition"],
            "reason": item["reason"],
        }
        for item in assignments
    ]
    without_root = {
        "schema": PLAN_SCHEMA,
        "plan_id": str(row["id"]),
        "project_id": str(row["project_id"]),
        "generation_no": int(row["generation_no"]),
        "state": "frozen",
        "language": "zh-CN",
        "capability": "book_atom_extraction",
        "assignments": members,
        "root_algorithm": "sha256(jcs(manifest_without_root_sha256))",
    }
    return {**without_root, "root_sha256": _sha256(canonical_json(without_root))}


def _publish_manifest(project_root: Path, plan_id: str, content: bytes) -> tuple[Path, bool]:
    parent = project_root / "partition-plans"
    parent.mkdir(parents=True, exist_ok=True)
    final = parent / plan_id
    manifest_path = final / "manifest.json"
    if final.exists():
        if manifest_path.is_file() and manifest_path.read_bytes() == content:
            return manifest_path, False
        raise Mf1DataError("partition_manifest_collision", "分区计划发布路径已存在不同内容")
    partial = parent / f".p-{uuid.uuid4().hex}"
    partial.mkdir()
    try:
        target = partial / "manifest.json"
        with target.open("xb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        partial.rename(final)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return manifest_path, True


def freeze_partition_plan(
    connection: sqlite3.Connection,
    *,
    workspace_root: Path,
    plan_id: str,
    expected_revision: int,
    evidence_context: tuple[Path, Path] | None = None,
) -> dict[str, Any]:
    row = _plan_row(connection, plan_id)
    if row["state"] == "frozen":
        return _plan_dict(connection, row)
    if int(row["revision"]) != expected_revision:
        raise Mf1DataError("partition_plan_stale", "作品分区计划已被修改，请刷新后重试")
    assignments = _assignments(connection, plan_id)
    if not assignments:
        raise Mf1DataError("partition_assignments_required", "空分区计划不能冻结")
    _validate_plan_assignments(
        connection, project_id=str(row["project_id"]), assignments=assignments
    )
    _require_mf0_evidence_context(connection, assignments, evidence_context)
    project = get_project(connection, str(row["project_id"]))
    payload = _manifest_payload(row, assignments)
    content = canonical_json(payload) + b"\n"
    manifest_sha256 = _sha256(content)
    project_root = _safe_project_root(workspace_root, project["root_relpath"])
    manifest_path, created_manifest = _publish_manifest(project_root, plan_id, content)
    relpath = manifest_path.relative_to(workspace_root.resolve()).as_posix()
    try:
        with _atomic(connection):
            connection.execute(
                "DELETE FROM mf_work_partition_assignment_snapshot WHERE plan_id = ?",
                (plan_id,),
            )
            connection.executemany(
                """
                INSERT INTO mf_work_partition_assignment_snapshot(
                    plan_id, work_id, partition, reason, title, author, identity_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        plan_id,
                        item["work_id"],
                        item["partition"],
                        item["reason"],
                        item["title"],
                        item["author"],
                        item["identity_key"],
                    )
                    for item in assignments
                ],
            )
            changed = connection.execute(
                """
                UPDATE mf_work_partition_plan
                SET state = 'frozen', manifest_relpath = ?, manifest_sha256 = ?,
                    root_sha256 = ?, frozen_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                    revision = revision + 1
                WHERE id = ? AND state = 'draft' AND revision = ?
                """,
                (relpath, manifest_sha256, payload["root_sha256"], plan_id, expected_revision),
            ).rowcount
            if changed != 1:
                raise Mf1DataError("partition_plan_stale", "作品分区计划已被修改，请刷新后重试")
    except BaseException as error:
        # SQLite and the filesystem cannot share one native transaction.  Publishing first makes
        # a crash retryable (the same immutable bytes are accepted); a caught database/CAS failure
        # removes only the directory created by this attempt, so it cannot leave a half-published
        # plan behind.
        if created_manifest:
            shutil.rmtree(manifest_path.parent, ignore_errors=True)
        if isinstance(error, Mf1DataError):
            raise
        if not isinstance(error, sqlite3.Error):
            raise
        raise Mf1DataError("partition_plan_freeze_failed", "无法冻结作品分区计划") from error
    return get_partition_plan(connection, plan_id)


def get_partition_plan(connection: sqlite3.Connection, plan_id: str) -> dict[str, Any]:
    return _plan_dict(connection, _plan_row(connection, plan_id))


def list_partition_plans(
    connection: sqlite3.Connection, project_id: str
) -> list[dict[str, Any]]:
    get_project(connection, project_id)
    rows = connection.execute(
        """
        SELECT * FROM mf_work_partition_plan
        WHERE project_id = ? ORDER BY generation_no DESC
        """,
        (project_id,),
    ).fetchall()
    return [_plan_dict(connection, row) for row in rows]
