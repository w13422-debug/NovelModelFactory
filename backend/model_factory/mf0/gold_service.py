from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import unicodedata
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Sequence

from model_factory.mf0.contracts import (
    GOLD_POLICY_PATH,
    current_selection_contract_hashes,
    load_gold_policy,
    sha256_file,
)
from model_factory.mf0.selection import canonical_json, filesystem_path
from model_factory.mf0.selection_service import get_selection_generation


GOLD_RECORD_SCHEMA = "model-factory-mf0-selection-gold-record/v1"
GOLD_GENERATION_SCHEMA = "model-factory-mf0-selection-gold-generation/v1"
TARGET_SCHEMA = "book-atom-candidate/v1"
GOLD_RECORD_KEYS = frozenset(
    {
        "schema",
        "language",
        "capability",
        "selection_generation_id",
        "selection_root_sha256",
        "work_id",
        "chunk_id",
        "revision",
        "source_input_sha256",
        "target",
        "bindings",
        "importance",
    }
)
CRITICAL_KINDS = frozenset(
    {
        "decision",
        "promise",
        "concealment",
        "setup",
        "foreshadow",
        "payoff",
        "relationship_change",
        "hook",
        "climax",
    }
)
ATOM_KINDS = frozenset(
    {
        "dialogue",
        "character_voice",
        "action",
        "signature_action",
        "decision",
        "promise",
        "concealment",
        "inner_monologue",
        "emotion",
        "relationship_change",
        "conflict",
        "setup",
        "foreshadow",
        "payoff",
        "suspense",
        "hook",
        "climax",
        "rhythm",
        "description",
        "scene_turn",
        "other",
    }
)
SUBJECT_ROLES = frozenset({"speaker", "actor", "target", "observer"})
OBSERVATION_CONFIDENCE = frozenset({"confirmed", "uncertain", "conflict"})
INTERPRETATION_CONFIDENCE = frozenset({"inferred", "uncertain", "conflict"})


class GoldAuthoringError(RuntimeError):
    """A stable, user-correctable failure in the local Gold workflow."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 422,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.details = details or {}


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _safe_child(root: Path, relpath: str) -> Path:
    supplied = Path(relpath)
    if supplied.is_absolute() or ".." in supplied.parts or supplied.as_posix() != relpath:
        raise GoldAuthoringError("gold_path_invalid", "Gold 资产路径无效")
    resolved_root = root.expanduser().resolve()
    resolved = (resolved_root / supplied).resolve()
    if resolved_root not in resolved.parents:
        raise GoldAuthoringError("gold_path_escape", "Gold 资产路径越过工作区")
    return filesystem_path(resolved)


def _load_selection_context(
    selection_output_root: Path,
    generation_id: str,
) -> tuple[Path, dict[str, Any]]:
    try:
        loaded = get_selection_generation(
            selection_output_root,
            generation_id,
            require_current=True,
        )
    except RuntimeError as error:
        raise GoldAuthoringError("selection_generation_invalid", str(error)) from error
    return Path(loaded["manifest_path"]).parent, loaded["manifest"]


def _selection_chunk(
    generation_dir: Path,
    manifest: dict[str, Any],
    chunk_id: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    chunk = next((item for item in manifest["chunks"] if item["chunk_id"] == chunk_id), None)
    if chunk is None:
        raise GoldAuthoringError("gold_chunk_not_found", "选型 chunk 不存在", status_code=404)
    work = next(item for item in manifest["works"] if item["work_id"] == chunk["work_id"])
    input_path = _safe_child(generation_dir, chunk["input_relpath"])
    try:
        input_payload = json.loads(input_path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise GoldAuthoringError("gold_chunk_input_invalid", "选型 chunk 输入损坏") from error
    if (
        input_payload.get("chunk_id") != chunk_id
        or input_payload.get("work_id") != chunk["work_id"]
    ):
        raise GoldAuthoringError("gold_chunk_input_mismatch", "选型 chunk 输入身份不一致")
    return chunk, work, input_payload


def _normalize_subjects(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        raise GoldAuthoringError("gold_subjects_invalid", "人物主体必须是数组")
    normalized: set[tuple[str, str]] = set()
    for subject in raw:
        if not isinstance(subject, dict):
            raise GoldAuthoringError("gold_subject_invalid", "人物主体格式无效")
        name = subject.get("name")
        role = subject.get("role")
        if not isinstance(name, str) or not isinstance(role, str) or role not in SUBJECT_ROLES:
            raise GoldAuthoringError("gold_subject_invalid", "人物主体名称或角色无效")
        normalized_name = unicodedata.normalize("NFC", name).strip()
        if not normalized_name:
            raise GoldAuthoringError("gold_subject_empty", "人物主体名称不能为空")
        normalized.add((normalized_name, role))
    return [{"name": name, "role": role} for name, role in sorted(normalized)]


def _required_text(item: dict[str, Any], field: str) -> str:
    value = item.get(field)
    if not isinstance(value, str) or not value.strip():
        raise GoldAuthoringError("gold_item_field_invalid", f"Gold 条目的 {field} 不能为空")
    return value.strip()


def _optional_text(item: dict[str, Any], field: str) -> str:
    value = item.get(field, "")
    if not isinstance(value, str):
        raise GoldAuthoringError("gold_item_field_invalid", f"Gold 条目的 {field} 必须是文字")
    return value.strip()


def _build_record_payload(
    *,
    manifest: dict[str, Any],
    chunk: dict[str, Any],
    input_payload: dict[str, Any],
    revision: int,
    items: Sequence[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    paragraphs = {item["paragraph_id"]: item for item in input_payload["paragraphs"]}
    target_items: list[dict[str, Any]] = []
    bindings: list[dict[str, Any]] = []
    importance_entries: list[dict[str, Any]] = []
    database_items: list[dict[str, Any]] = []
    seen_match_keys: set[tuple[str, int, int, str]] = set()

    for ordinal, item in enumerate(items):
        if not isinstance(item, dict):
            raise GoldAuthoringError("gold_item_invalid", "Gold 条目格式无效")
        atom_kind = item.get("atom_kind")
        paragraph_id = item.get("paragraph_id")
        offset = item.get("paragraph_offset_start")
        quote = item.get("model_quote")
        importance = item.get("importance")
        if atom_kind not in ATOM_KINDS:
            raise GoldAuthoringError("gold_atom_kind_invalid", "Gold 原子类型无效")
        if paragraph_id not in paragraphs:
            raise GoldAuthoringError("gold_paragraph_invalid", "Gold 引文不属于当前 chunk")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise GoldAuthoringError("gold_quote_offset_invalid", "Gold 引文段内坐标无效")
        if not isinstance(quote, str) or not quote:
            raise GoldAuthoringError("gold_quote_empty", "Gold 引文不能为空")
        paragraph = paragraphs[paragraph_id]
        local_end = offset + len(quote)
        if local_end > len(paragraph["text"]) or paragraph["text"][offset:local_end] != quote:
            raise GoldAuthoringError(
                "gold_quote_mismatch",
                "Gold 引文必须逐字等于所选段落的真实切片",
                details={"ordinal": ordinal, "paragraph_id": paragraph_id},
            )
        start_cp = paragraph["start_cp"] + offset
        end_cp = start_cp + len(quote)
        if not chunk["start_cp"] <= start_cp < end_cp <= chunk["end_cp"]:
            raise GoldAuthoringError("gold_quote_outside_chunk", "Gold 引文坐标越过当前 chunk")
        match_key = (paragraph_id, start_cp, end_cp, atom_kind)
        if match_key in seen_match_keys:
            raise GoldAuthoringError("gold_item_duplicate", "同一引文和原子类型不能重复")
        seen_match_keys.add(match_key)

        if importance not in {"critical", "normal"}:
            raise GoldAuthoringError(
                "gold_importance_invalid", "Gold 重要性必须为 critical 或 normal"
            )
        importance_reason = _optional_text(item, "importance_reason")
        if atom_kind in CRITICAL_KINDS and importance == "normal" and not importance_reason:
            raise GoldAuthoringError(
                "gold_importance_reason_required",
                "默认关键原子降为 normal 时必须填写理由",
            )
        observation_confidence = item.get("observation_confidence")
        interpretation_confidence = item.get("interpretation_confidence")
        if observation_confidence not in OBSERVATION_CONFIDENCE:
            raise GoldAuthoringError("gold_confidence_invalid", "观察可信度无效")
        if interpretation_confidence not in INTERPRETATION_CONFIDENCE:
            raise GoldAuthoringError("gold_confidence_invalid", "解释可信度无效")
        quote_sha256 = _sha256(quote.encode("utf-8"))
        target_items.append(
            {
                "atom_kind": atom_kind,
                "title": _required_text(item, "title"),
                "observation": _required_text(item, "observation"),
                "interpretation": _optional_text(item, "interpretation"),
                "applicability": _optional_text(item, "applicability"),
                "limitations": _optional_text(item, "limitations"),
                "model_quote": quote,
                "paragraph_id_hint": paragraph_id,
                "subject_mentions": _normalize_subjects(item.get("subject_mentions", [])),
                "observation_confidence": observation_confidence,
                "interpretation_confidence": interpretation_confidence,
            }
        )
        bindings.append(
            {
                "ordinal": ordinal,
                "binding_method": "manual",
                "selection_state": "resolved",
                "paragraph_id": paragraph_id,
                "char_start": start_cp,
                "char_end": end_cp,
                "quote_sha256": quote_sha256,
            }
        )
        importance_entries.append(
            {
                "ordinal": ordinal,
                "importance": importance,
                "importance_reason": importance_reason,
            }
        )
        database_items.append(
            {
                "ordinal": ordinal,
                "atom_kind": atom_kind,
                "paragraph_id": paragraph_id,
                "start_cp": start_cp,
                "end_cp": end_cp,
                "quote_sha256": quote_sha256,
                "importance": importance,
                "importance_reason": importance_reason or None,
            }
        )

    return (
        {
            "schema": GOLD_RECORD_SCHEMA,
            "language": "zh-CN",
            "capability": "book_atom_extraction",
            "selection_generation_id": manifest["generation_id"],
            "selection_root_sha256": manifest["root_sha256"],
            "work_id": chunk["work_id"],
            "chunk_id": chunk["chunk_id"],
            "revision": revision,
            "source_input_sha256": chunk["input_sha256"],
            "target": {"schema": TARGET_SCHEMA, "items": target_items},
            "bindings": bindings,
            "importance": importance_entries,
        },
        database_items,
    )


def _write_record_asset(gold_root: Path, payload: dict[str, Any]) -> tuple[str, str]:
    content = canonical_json(payload) + b"\n"
    digest = _sha256(content)
    relpath = f"record-assets/{digest}.json"
    path = _safe_child(gold_root, relpath)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb") as handle:
            handle.write(content)
    except FileExistsError:
        if path.read_bytes() != content:
            raise GoldAuthoringError("gold_asset_collision", "Gold 内容寻址资产发生冲突")
    return relpath, digest


def _read_record_asset(gold_root: Path, row: sqlite3.Row) -> dict[str, Any]:
    path = _safe_child(gold_root, str(row["target_asset_relpath"]))
    try:
        content = path.read_bytes()
    except OSError as error:
        raise GoldAuthoringError("gold_asset_missing", "Gold revision 资产缺失") from error
    if _sha256(content) != row["target_sha256"]:
        raise GoldAuthoringError("gold_asset_hash_mismatch", "Gold revision 资产哈希不一致")
    try:
        payload = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise GoldAuthoringError("gold_asset_invalid", "Gold revision 资产无法解析") from error
    if (
        set(payload) != GOLD_RECORD_KEYS
        or payload.get("schema") != GOLD_RECORD_SCHEMA
        or payload.get("selection_generation_id") != row["selection_generation_id"]
        or payload.get("selection_root_sha256") != row["selection_root_sha256"]
        or payload.get("chunk_id") != row["chunk_id"]
        or payload.get("work_id") != row["work_id"]
        or payload.get("revision") != row["revision"]
        or len(payload.get("target", {}).get("items", [])) != row["target_items_count"]
    ):
        raise GoldAuthoringError("gold_asset_scope_mismatch", "Gold revision 资产身份不一致")
    return payload


def _editor_items(
    payload: dict[str, Any], paragraph_by_id: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    target_envelope = payload.get("target")
    targets = target_envelope.get("items") if isinstance(target_envelope, dict) else None
    bindings = payload.get("bindings")
    importance = payload.get("importance")
    if (
        not isinstance(target_envelope, dict)
        or target_envelope.get("schema") != TARGET_SCHEMA
        or set(target_envelope) != {"schema", "items"}
        or not isinstance(targets, list)
        or not isinstance(bindings, list)
        or not isinstance(importance, list)
    ):
        raise GoldAuthoringError("gold_asset_shape_mismatch", "Gold revision target 格式无效")
    if not (len(targets) == len(bindings) == len(importance)):
        raise GoldAuthoringError("gold_asset_shape_mismatch", "Gold revision 条目数量不一致")
    target_keys = {
        "atom_kind",
        "title",
        "observation",
        "interpretation",
        "applicability",
        "limitations",
        "model_quote",
        "paragraph_id_hint",
        "subject_mentions",
        "observation_confidence",
        "interpretation_confidence",
    }
    binding_keys = {
        "ordinal",
        "binding_method",
        "selection_state",
        "paragraph_id",
        "char_start",
        "char_end",
        "quote_sha256",
    }
    importance_keys = {"ordinal", "importance", "importance_reason"}
    result: list[dict[str, Any]] = []
    for ordinal, (target, binding, importance_item) in enumerate(
        zip(targets, bindings, importance, strict=True)
    ):
        if (
            not isinstance(target, dict)
            or set(target) != target_keys
            or not isinstance(binding, dict)
            or set(binding) != binding_keys
            or not isinstance(importance_item, dict)
            or set(importance_item) != importance_keys
        ):
            raise GoldAuthoringError("gold_asset_shape_mismatch", "Gold revision 条目格式无效")
        if binding.get("ordinal") != ordinal or importance_item.get("ordinal") != ordinal:
            raise GoldAuthoringError("gold_asset_ordinal_mismatch", "Gold revision 条目顺序不一致")
        if (
            target.get("atom_kind") not in ATOM_KINDS
            or target.get("observation_confidence") not in OBSERVATION_CONFIDENCE
            or target.get("interpretation_confidence") not in INTERPRETATION_CONFIDENCE
            or not isinstance(target.get("title"), str)
            or not target["title"].strip()
            or not isinstance(target.get("observation"), str)
            or not target["observation"].strip()
            or any(
                not isinstance(target.get(field), str)
                for field in ("interpretation", "applicability", "limitations")
            )
            or _normalize_subjects(target.get("subject_mentions")) != target.get("subject_mentions")
        ):
            raise GoldAuthoringError("gold_asset_target_invalid", "Gold revision target 字段无效")
        if (
            binding.get("binding_method") not in {"exact_unique", "manual"}
            or binding.get("selection_state") != "resolved"
            or not isinstance(binding.get("char_start"), int)
            or isinstance(binding.get("char_start"), bool)
            or not isinstance(binding.get("char_end"), int)
            or isinstance(binding.get("char_end"), bool)
            or not isinstance(binding.get("quote_sha256"), str)
        ):
            raise GoldAuthoringError(
                "gold_asset_binding_unresolved", "Gold revision 证据没有解析完成"
            )
        if importance_item.get("importance") not in {"critical", "normal"} or not isinstance(
            importance_item.get("importance_reason"), str
        ):
            raise GoldAuthoringError("gold_asset_importance_invalid", "Gold revision 重要性无效")
        if (
            target["atom_kind"] in CRITICAL_KINDS
            and importance_item["importance"] == "normal"
            and not importance_item["importance_reason"].strip()
        ):
            raise GoldAuthoringError(
                "gold_asset_importance_reason_missing",
                "默认关键原子降为 normal 缺少理由",
            )
        paragraph = paragraph_by_id.get(binding.get("paragraph_id"))
        if paragraph is None:
            raise GoldAuthoringError("gold_asset_paragraph_missing", "Gold revision 引用段落不存在")
        quote = target.get("model_quote")
        local_offset = binding.get("char_start") - paragraph["start_cp"]
        if (
            not isinstance(quote, str)
            or local_offset < 0
            or paragraph["text"][local_offset : local_offset + len(quote)] != quote
            or binding.get("char_end") != binding.get("char_start") + len(quote)
            or binding.get("quote_sha256") != _sha256(quote.encode("utf-8"))
        ):
            raise GoldAuthoringError("gold_asset_quote_mismatch", "Gold revision 引文无法双链回查")
        result.append(
            {
                **{key: value for key, value in target.items() if key != "paragraph_id_hint"},
                "paragraph_id": binding["paragraph_id"],
                "paragraph_offset_start": local_offset,
                "importance": importance_item["importance"],
                "importance_reason": importance_item.get("importance_reason", ""),
            }
        )
    return result


def _current_record_rows(
    connection: sqlite3.Connection,
    generation_id: str,
) -> dict[str, sqlite3.Row]:
    rows = connection.execute(
        """
        SELECT r.*,
               d.id AS decision_id,
               d.local_reviewer_ref AS reviewer_ref,
               d.created_at AS approved_at,
               (
                   SELECT COUNT(*)
                   FROM mf0_selection_gold_item_decision AS item_decision
                   WHERE item_decision.record_id = r.id
                     AND item_decision.decision = 'approved'
               ) AS approved_item_count
        FROM mf0_selection_gold_record AS r
        JOIN (
            SELECT chunk_id, MAX(revision) AS revision
            FROM mf0_selection_gold_record
            WHERE selection_generation_id = ?
            GROUP BY chunk_id
        ) AS current
          ON current.chunk_id = r.chunk_id AND current.revision = r.revision
        LEFT JOIN mf0_selection_gold_record_decision AS d
          ON d.record_id = r.id AND d.decision = 'approved'
        WHERE r.selection_generation_id = ?
        """,
        (generation_id, generation_id),
    ).fetchall()
    return {str(row["chunk_id"]): row for row in rows}


def _record_summary(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    fully_approved = bool(row["decision_id"]) and (
        row["approved_item_count"] == row["target_items_count"]
    )
    return {
        "record_id": row["id"],
        "revision": row["revision"],
        "items_count": row["target_items_count"],
        "approved_items_count": row["approved_item_count"],
        "state": "approved" if fully_approved else "draft",
        "decision_id": row["decision_id"],
        "reviewer_ref": row["reviewer_ref"],
        "approved_at": row["approved_at"],
        "created_at": row["created_at"],
    }


def _round_robin_review_chunks(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Interleave works for human review without changing immutable manifest authority."""

    chunks_by_work: dict[str, list[dict[str, Any]]] = {
        work["work_id"]: [] for work in manifest["works"]
    }
    for chunk in manifest["chunks"]:
        chunks_by_work[chunk["work_id"]].append(chunk)
    ordered: list[dict[str, Any]] = []
    index = 0
    while True:
        added = False
        for work in manifest["works"]:
            work_chunks = chunks_by_work[work["work_id"]]
            if index < len(work_chunks):
                ordered.append(work_chunks[index])
                added = True
        if not added:
            return ordered
        index += 1


def _current_chunk_lifecycle_rows(
    connection: sqlite3.Connection,
    generation_id: str,
) -> dict[str, sqlite3.Row]:
    return {
        str(row["chunk_id"]): row
        for row in connection.execute(
            """
            SELECT event.*
            FROM mf0_selection_chunk_lifecycle_event AS event
            JOIN (
                SELECT chunk_id, MAX(revision) AS revision
                FROM mf0_selection_chunk_lifecycle_event
                WHERE selection_generation_id = ?
                GROUP BY chunk_id
            ) AS latest
              ON latest.chunk_id = event.chunk_id
             AND latest.revision = event.revision
            WHERE event.selection_generation_id = ?
            """,
            (generation_id, generation_id),
        ).fetchall()
    }


def _chunk_lifecycle_projection(row: sqlite3.Row | None) -> dict[str, Any]:
    if row is None:
        return {
            "state": "active",
            "revision": 0,
            "reason": None,
            "reviewer_ref": None,
            "changed_at": None,
        }
    return {
        "state": "deleted" if row["action"] == "deleted" else "active",
        "revision": int(row["revision"]),
        "reason": str(row["reason"]),
        "reviewer_ref": str(row["local_reviewer_ref"]),
        "changed_at": str(row["created_at"]),
    }


def _assert_chunk_active(
    connection: sqlite3.Connection,
    generation_id: str,
    chunk_id: str,
) -> None:
    row = _current_chunk_lifecycle_rows(connection, generation_id).get(chunk_id)
    if row is not None and row["action"] == "deleted":
        raise GoldAuthoringError(
            "gold_chunk_deleted",
            "该 chunk 已从有效审核队列删除；恢复后才能保存或批准 Gold",
            status_code=409,
            details={"chunk_id": chunk_id, "lifecycle_revision": int(row["revision"])},
        )


def _change_chunk_lifecycle(
    connection: sqlite3.Connection,
    *,
    selection_output_root: Path,
    generation_id: str,
    chunk_id: str,
    expected_revision: int,
    reviewer_ref: str,
    reason: str,
    action: str,
) -> dict[str, Any]:
    reviewer_ref = reviewer_ref.strip()
    reason = reason.strip()
    if not reviewer_ref:
        raise GoldAuthoringError(
            "gold_chunk_reviewer_required", "删除或恢复 chunk 必须填写本地审核者标识"
        )
    if not reason:
        raise GoldAuthoringError("gold_chunk_reason_required", "删除或恢复 chunk 必须填写原因")
    if len(reason) > 1000:
        raise GoldAuthoringError(
            "gold_chunk_reason_too_long", "chunk 删除或恢复原因不能超过 1000 字"
        )
    if action not in {"deleted", "restored"}:
        raise ValueError(f"unsupported chunk lifecycle action: {action}")
    generation_dir, manifest = _load_selection_context(selection_output_root, generation_id)
    chunk, _work, _input_payload = _selection_chunk(generation_dir, manifest, chunk_id)
    try:
        connection.execute("BEGIN IMMEDIATE")
        latest = connection.execute(
            """
            SELECT * FROM mf0_selection_chunk_lifecycle_event
            WHERE selection_generation_id = ? AND chunk_id = ?
            ORDER BY revision DESC
            LIMIT 1
            """,
            (generation_id, chunk_id),
        ).fetchone()
        actual_revision = int(latest["revision"]) if latest is not None else 0
        if actual_revision != expected_revision:
            raise GoldAuthoringError(
                "gold_chunk_lifecycle_conflict",
                "该 chunk 的删除状态已变化，请刷新后重试",
                status_code=409,
                details={"expected": expected_revision, "actual": actual_revision},
            )
        current_state = (
            "deleted" if latest is not None and latest["action"] == "deleted" else "active"
        )
        if action == "deleted" and current_state == "deleted":
            raise GoldAuthoringError(
                "gold_chunk_already_deleted", "该 chunk 已经删除", status_code=409
            )
        if action == "restored" and current_state == "active":
            raise GoldAuthoringError(
                "gold_chunk_not_deleted", "该 chunk 当前未被删除", status_code=409
            )
        if action == "deleted" and (
            connection.execute(
                "SELECT 1 FROM mf0_selection_gold_generation "
                "WHERE selection_generation_id = ? LIMIT 1",
                (generation_id,),
            ).fetchone()
            is not None
            or connection.execute(
                "SELECT 1 FROM mf0_base_inference_pair "
                "WHERE selection_generation_id = ? LIMIT 1",
                (generation_id,),
            ).fetchone()
            is not None
        ):
            raise GoldAuthoringError(
                "gold_chunk_lifecycle_locked",
                "该 generation 已冻结 Gold 或已绑定正式推理，不能再删除 chunk",
                status_code=409,
            )
        lifecycle_id = f"gold-chunk-lifecycle-{uuid.uuid4().hex}"
        connection.execute(
            """
            INSERT INTO mf0_selection_chunk_lifecycle_event(
                id, selection_generation_id, selection_root_sha256, chunk_id, work_id,
                revision, action, authority_kind, local_reviewer_ref, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'human_local', ?, ?)
            """,
            (
                lifecycle_id,
                generation_id,
                manifest["root_sha256"],
                chunk_id,
                chunk["work_id"],
                actual_revision + 1,
                action,
                reviewer_ref,
                reason,
            ),
        )
        connection.commit()
    except sqlite3.IntegrityError as error:
        connection.rollback()
        if "mf0_selection_chunk_lifecycle_locked" in str(error):
            raise GoldAuthoringError(
                "gold_chunk_lifecycle_locked",
                "该 generation 已冻结 Gold 或已绑定正式推理，不能再删除 chunk",
                status_code=409,
            ) from error
        raise
    except BaseException:
        connection.rollback()
        raise
    row = connection.execute(
        "SELECT * FROM mf0_selection_chunk_lifecycle_event WHERE id = ?",
        (lifecycle_id,),
    ).fetchone()
    if row is None:
        raise GoldAuthoringError("gold_chunk_lifecycle_missing", "chunk 删除状态写入后无法回读")
    return {
        "schema": "model-factory-mf0-selection-chunk-lifecycle/v1",
        "selection_generation_id": generation_id,
        "selection_root_sha256": manifest["root_sha256"],
        "chunk_id": chunk_id,
        "work_id": chunk["work_id"],
        "lifecycle": _chunk_lifecycle_projection(row),
    }


def delete_gold_chunk(
    connection: sqlite3.Connection,
    *,
    selection_output_root: Path,
    generation_id: str,
    chunk_id: str,
    expected_revision: int,
    reviewer_ref: str,
    reason: str,
) -> dict[str, Any]:
    return _change_chunk_lifecycle(
        connection,
        selection_output_root=selection_output_root,
        generation_id=generation_id,
        chunk_id=chunk_id,
        expected_revision=expected_revision,
        reviewer_ref=reviewer_ref,
        reason=reason,
        action="deleted",
    )


def restore_gold_chunk(
    connection: sqlite3.Connection,
    *,
    selection_output_root: Path,
    generation_id: str,
    chunk_id: str,
    expected_revision: int,
    reviewer_ref: str,
    reason: str,
) -> dict[str, Any]:
    return _change_chunk_lifecycle(
        connection,
        selection_output_root=selection_output_root,
        generation_id=generation_id,
        chunk_id=chunk_id,
        expected_revision=expected_revision,
        reviewer_ref=reviewer_ref,
        reason=reason,
        action="restored",
    )


def get_gold_overview(
    connection: sqlite3.Connection,
    *,
    selection_output_root: Path,
    gold_root: Path,
    generation_id: str,
) -> dict[str, Any]:
    _generation_dir, manifest = _load_selection_context(selection_output_root, generation_id)
    current = _current_record_rows(connection, generation_id)
    lifecycle_rows = _current_chunk_lifecycle_rows(connection, generation_id)
    work_by_id = {item["work_id"]: item for item in manifest["works"]}
    chunks: list[dict[str, Any]] = []
    deleted_chunks: list[dict[str, Any]] = []
    approved_count = 0
    draft_count = 0
    empty_approved_count = 0
    nonempty_approved_count = 0
    approved_item_count = 0
    critical_item_count = 0
    normal_item_count = 0
    for absolute_ordinal, chunk in enumerate(_round_robin_review_chunks(manifest)):
        record = current.get(chunk["chunk_id"])
        summary = _record_summary(record)
        lifecycle = _chunk_lifecycle_projection(lifecycle_rows.get(chunk["chunk_id"]))
        state = "unstarted"
        if summary is not None:
            state = summary["state"]
        work = work_by_id[chunk["work_id"]]
        projected = {
            "chunk_id": chunk["chunk_id"],
            "work_id": chunk["work_id"],
            "work_title": work["title"],
            "work_author": work["author"],
            "work_ordinal": chunk["ordinal"],
            "ordinal": absolute_ordinal,
            "paragraph_count": len(chunk["paragraph_ids"]),
            "state": "deleted" if lifecycle["state"] == "deleted" else state,
            "record": summary,
            "lifecycle": lifecycle,
        }
        if lifecycle["state"] == "deleted":
            deleted_chunks.append(projected)
            continue
        if summary is not None:
            if state == "approved":
                approved_count += 1
                approved_item_count += int(record["target_items_count"])
                if record["target_items_count"] == 0:
                    empty_approved_count += 1
                else:
                    nonempty_approved_count += 1
                    importance_counts = {
                        row["importance"]: row["count"]
                        for row in connection.execute(
                            """
                            SELECT importance, COUNT(*) AS count
                            FROM mf0_selection_gold_item
                            WHERE record_id = ?
                            GROUP BY importance
                            """,
                            (record["id"],),
                        ).fetchall()
                    }
                    critical_item_count += int(importance_counts.get("critical", 0))
                    normal_item_count += int(importance_counts.get("normal", 0))
            else:
                draft_count += 1
        chunks.append(projected)
    frozen = []
    for row in connection.execute(
        """
        SELECT * FROM mf0_selection_gold_generation
        WHERE selection_generation_id = ?
        ORDER BY created_at DESC, id DESC
        """,
        (generation_id,),
    ).fetchall():
        manifest_path = _safe_child(gold_root, str(row["manifest_relpath"]))
        status = "valid"
        try:
            validate_gold_generation(
                manifest_path,
                selection_output_root=selection_output_root,
                connection=connection,
                expected_root_sha256=str(row["root_sha256"]),
                expected_manifest_sha256=str(row["manifest_sha256"]),
            )
        except GoldAuthoringError:
            status = "corrupt"
        frozen.append(
            {
                "gold_generation_id": row["id"],
                "state": row["state"],
                "validation_status": status,
                "record_count": row["record_count"],
                "item_count": row["item_count"],
                "root_sha256": row["root_sha256"],
                "manifest_sha256": row["manifest_sha256"],
                "manifest_path": str(manifest_path),
                "reviewer_ref": row["local_reviewer_ref"],
                "created_at": row["created_at"],
            }
        )
    total = len(manifest["chunks"])
    active_total = len(chunks)
    deleted_total = len(deleted_chunks)
    return {
        "schema": "model-factory-mf0-selection-gold-overview/v1",
        "selection_generation_id": generation_id,
        "selection_root_sha256": manifest["root_sha256"],
        "contract_status": "current",
        "progress": {
            "total": total,
            "active_total": active_total,
            "deleted": deleted_total,
            "replacement_required": deleted_total,
            "approved": approved_count,
            "draft": draft_count,
            "unstarted": active_total - approved_count - draft_count,
            "ready_to_freeze": deleted_total == 0 and approved_count == total,
            "empty_approved": empty_approved_count,
            "nonempty_approved": nonempty_approved_count,
            "approved_items": approved_item_count,
            "critical_items": critical_item_count,
            "normal_items": normal_item_count,
        },
        "next_unapproved_chunk_id": next(
            (item["chunk_id"] for item in chunks if item["state"] != "approved"), None
        ),
        "chunks": chunks,
        "deleted_chunks": deleted_chunks,
        "frozen_generations": frozen,
    }


def get_gold_chunk(
    connection: sqlite3.Connection,
    *,
    selection_output_root: Path,
    gold_root: Path,
    generation_id: str,
    chunk_id: str,
) -> dict[str, Any]:
    generation_dir, manifest = _load_selection_context(selection_output_root, generation_id)
    chunk, work, input_payload = _selection_chunk(generation_dir, manifest, chunk_id)
    lifecycle = _chunk_lifecycle_projection(
        _current_chunk_lifecycle_rows(connection, generation_id).get(chunk_id)
    )
    paragraph_by_id = {item["paragraph_id"]: item for item in input_payload["paragraphs"]}
    current = _current_record_rows(connection, generation_id).get(chunk_id)
    current_record = _record_summary(current)
    if current is not None and current_record is not None:
        payload = _read_record_asset(gold_root, current)
        current_record["items"] = _editor_items(payload, paragraph_by_id)
        current_record["target_sha256"] = current["target_sha256"]
    revisions = []
    for row in connection.execute(
        """
        SELECT r.*, d.id AS decision_id, d.local_reviewer_ref AS reviewer_ref,
               d.created_at AS approved_at,
               (
                   SELECT COUNT(*)
                   FROM mf0_selection_gold_item_decision AS item_decision
                   WHERE item_decision.record_id = r.id
                     AND item_decision.decision = 'approved'
               ) AS approved_item_count
        FROM mf0_selection_gold_record AS r
        LEFT JOIN mf0_selection_gold_record_decision AS d
          ON d.record_id = r.id AND d.decision = 'approved'
        WHERE r.selection_generation_id = ? AND r.chunk_id = ?
        ORDER BY r.revision DESC
        """,
        (generation_id, chunk_id),
    ).fetchall():
        revisions.append(_record_summary(row))
    return {
        "schema": "model-factory-mf0-selection-gold-chunk/v1",
        "selection_generation_id": generation_id,
        "selection_root_sha256": manifest["root_sha256"],
        "lifecycle": lifecycle,
        "chunk": {
            "chunk_id": chunk_id,
            "work_id": chunk["work_id"],
            "work_title": work["title"],
            "work_author": work["author"],
            "work_ordinal": chunk["ordinal"],
            "start_cp": chunk["start_cp"],
            "end_cp": chunk["end_cp"],
            "paragraphs": input_payload["paragraphs"],
        },
        "current_record": current_record,
        "revisions": revisions,
    }


def save_gold_revision(
    connection: sqlite3.Connection,
    *,
    selection_output_root: Path,
    gold_root: Path,
    generation_id: str,
    chunk_id: str,
    expected_current_revision: int,
    items: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    generation_dir, manifest = _load_selection_context(selection_output_root, generation_id)
    chunk, _work, input_payload = _selection_chunk(generation_dir, manifest, chunk_id)
    try:
        connection.execute("BEGIN IMMEDIATE")
        _assert_chunk_active(connection, generation_id, chunk_id)
        current = connection.execute(
            """
            SELECT * FROM mf0_selection_gold_record
            WHERE selection_generation_id = ? AND chunk_id = ?
            ORDER BY revision DESC LIMIT 1
            """,
            (generation_id, chunk_id),
        ).fetchone()
        actual_revision = int(current["revision"]) if current is not None else 0
        if actual_revision != expected_current_revision:
            raise GoldAuthoringError(
                "gold_revision_conflict",
                "该 chunk 已被其他操作创建了新 revision，请刷新后重试",
                status_code=409,
                details={"expected": expected_current_revision, "actual": actual_revision},
            )
        revision = actual_revision + 1
        payload, database_items = _build_record_payload(
            manifest=manifest,
            chunk=chunk,
            input_payload=input_payload,
            revision=revision,
            items=items,
        )
        relpath, target_sha256 = _write_record_asset(gold_root, payload)
        record_id = f"gold-record-{uuid.uuid4().hex}"
        connection.execute(
            """
            INSERT INTO mf0_selection_gold_record(
                id, selection_generation_id, selection_root_sha256, chunk_id, work_id,
                revision, parent_record_id, target_asset_relpath, target_sha256,
                target_items_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_id,
                generation_id,
                manifest["root_sha256"],
                chunk_id,
                chunk["work_id"],
                revision,
                current["id"] if current is not None else None,
                relpath,
                target_sha256,
                len(database_items),
            ),
        )
        connection.executemany(
            """
            INSERT INTO mf0_selection_gold_item(
                record_id, ordinal, atom_kind, paragraph_id, start_cp, end_cp,
                quote_sha256, importance, importance_reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    record_id,
                    item["ordinal"],
                    item["atom_kind"],
                    item["paragraph_id"],
                    item["start_cp"],
                    item["end_cp"],
                    item["quote_sha256"],
                    item["importance"],
                    item["importance_reason"],
                )
                for item in database_items
            ],
        )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return get_gold_chunk(
        connection,
        selection_output_root=selection_output_root,
        gold_root=gold_root,
        generation_id=generation_id,
        chunk_id=chunk_id,
    )


def approve_gold_record(
    connection: sqlite3.Connection,
    *,
    selection_output_root: Path,
    gold_root: Path,
    generation_id: str,
    record_id: str,
    reviewer_ref: str,
    confirmation: str,
) -> dict[str, Any]:
    reviewer_ref = reviewer_ref.strip()
    if not reviewer_ref:
        raise GoldAuthoringError("gold_reviewer_required", "批准 Gold 必须填写本地审核者标识")
    _generation_dir, manifest = _load_selection_context(selection_output_root, generation_id)
    try:
        connection.execute("BEGIN IMMEDIATE")
        record = connection.execute(
            "SELECT * FROM mf0_selection_gold_record WHERE id = ? AND selection_generation_id = ?",
            (record_id, generation_id),
        ).fetchone()
        if record is None:
            raise GoldAuthoringError(
                "gold_record_not_found", "Gold revision 不存在", status_code=404
            )
        _assert_chunk_active(connection, generation_id, str(record["chunk_id"]))
        current = connection.execute(
            """
            SELECT id, revision FROM mf0_selection_gold_record
            WHERE selection_generation_id = ? AND chunk_id = ?
            ORDER BY revision DESC LIMIT 1
            """,
            (generation_id, record["chunk_id"]),
        ).fetchone()
        if current is None or current["id"] != record_id:
            raise GoldAuthoringError(
                "gold_record_stale",
                "只能批准当前最新 revision",
                status_code=409,
            )
        if record["selection_root_sha256"] != manifest["root_sha256"]:
            raise GoldAuthoringError("gold_record_selection_mismatch", "Gold revision 选型根不一致")
        _read_record_asset(gold_root, record)
        expected_confirmation = (
            "approve-human-local-empty-gold-record"
            if record["target_items_count"] == 0
            else "approve-human-local-gold-record"
        )
        if confirmation != expected_confirmation:
            raise GoldAuthoringError(
                "gold_approval_confirmation_invalid",
                "空 Gold 与非空 Gold 必须分别使用明确的人工批准确认",
            )
        existing = connection.execute(
            """
            SELECT * FROM mf0_selection_gold_record_decision
            WHERE record_id = ? AND decision = 'approved'
            """,
            (record_id,),
        ).fetchone()
        if existing is None:
            decision_id = f"gold-decision-{uuid.uuid4().hex}"
            connection.execute(
                """
                INSERT INTO mf0_selection_gold_record_decision(
                    id, record_id, decision, authority_kind, local_reviewer_ref, policy_sha256
                ) VALUES (?, ?, 'approved', 'human_local', ?, ?)
                """,
                (
                    decision_id,
                    record_id,
                    reviewer_ref,
                    sha256_file(GOLD_POLICY_PATH),
                ),
            )
            policy_sha256 = sha256_file(GOLD_POLICY_PATH)
            connection.executemany(
                """
                INSERT INTO mf0_selection_gold_item_decision(
                    id, record_id, item_ordinal, decision, authority_kind,
                    local_reviewer_ref, policy_sha256
                ) VALUES (?, ?, ?, 'approved', 'human_local', ?, ?)
                """,
                [
                    (
                        f"gold-item-decision-{uuid.uuid4().hex}",
                        record_id,
                        ordinal,
                        reviewer_ref,
                        policy_sha256,
                    )
                    for ordinal in range(int(record["target_items_count"]))
                ],
            )
        elif existing["local_reviewer_ref"] != reviewer_ref:
            raise GoldAuthoringError(
                "gold_approval_conflict",
                "该 revision 已由另一审核者标识批准",
                status_code=409,
            )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return get_gold_chunk(
        connection,
        selection_output_root=selection_output_root,
        gold_root=gold_root,
        generation_id=generation_id,
        chunk_id=str(record["chunk_id"]),
    )


def _gold_generation_id() -> str:
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return f"mf0-gold-{timestamp}-{uuid.uuid4().hex[:8]}"


def validate_gold_generation(
    manifest_path: Path,
    *,
    selection_output_root: Path,
    connection: sqlite3.Connection,
    expected_root_sha256: str | None = None,
    expected_manifest_sha256: str | None = None,
) -> dict[str, Any]:
    manifest_path = manifest_path.expanduser().resolve()
    try:
        content = filesystem_path(manifest_path).read_bytes()
        manifest = json.loads(content.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise GoldAuthoringError("gold_manifest_invalid", "无法读取冻结 Gold manifest") from error
    if (
        manifest.get("schema") != GOLD_GENERATION_SCHEMA
        or manifest.get("state") != "frozen"
        or manifest.get("language") != "zh-CN"
        or manifest.get("capability") != "book_atom_extraction"
        or manifest.get("partition") != "model_selection"
        or manifest.get("training_eligibility") != "never"
        or manifest.get("forbidden_uses") != ["train", "validation", "evaluation_test", "few_shot"]
    ):
        raise GoldAuthoringError("gold_manifest_scope_invalid", "冻结 Gold manifest 范围无效")
    actual_manifest_sha256 = _sha256(content)
    if (
        expected_manifest_sha256 is not None
        and actual_manifest_sha256 != expected_manifest_sha256
    ):
        raise GoldAuthoringError(
            "gold_manifest_database_anchor_mismatch",
            "冻结 Gold manifest 与本地数据库锚点不一致",
        )
    expected_root = manifest.get("root_sha256")
    without_root = {key: value for key, value in manifest.items() if key != "root_sha256"}
    if expected_root != _sha256(canonical_json(without_root)):
        raise GoldAuthoringError("gold_manifest_root_mismatch", "冻结 Gold root 哈希无效")
    if expected_root_sha256 is not None and expected_root != expected_root_sha256:
        raise GoldAuthoringError(
            "gold_manifest_database_anchor_mismatch",
            "冻结 Gold root 与本地数据库锚点不一致",
        )
    selection = manifest.get("selection_generation")
    if not isinstance(selection, dict):
        raise GoldAuthoringError("gold_manifest_selection_missing", "冻结 Gold 未绑定选型数据")
    generation_dir, selection_manifest = _load_selection_context(
        selection_output_root, selection.get("generation_id", "")
    )
    if selection.get("root_sha256") != selection_manifest["root_sha256"]:
        raise GoldAuthoringError("gold_manifest_selection_mismatch", "冻结 Gold 的选型根不一致")
    policy = load_gold_policy()
    expected_contracts = {
        **current_selection_contract_hashes(),
        "gold_policy": sha256_file(GOLD_POLICY_PATH),
        "binder_version": policy["binder"]["version"],
    }
    if manifest.get("contracts") != expected_contracts:
        raise GoldAuthoringError("gold_manifest_contract_mismatch", "冻结 Gold 合同哈希无效")
    records = manifest.get("records")
    members = manifest.get("members")
    if not isinstance(records, list) or not isinstance(members, list):
        raise GoldAuthoringError("gold_manifest_members_invalid", "冻结 Gold 成员格式无效")
    expected_chunks = [item["chunk_id"] for item in selection_manifest["chunks"]]
    if [item.get("chunk_id") for item in records] != expected_chunks:
        raise GoldAuthoringError("gold_manifest_coverage_invalid", "冻结 Gold 未逐一覆盖所有 chunk")
    if manifest.get("record_count") != len(records) or len(records) != len(expected_chunks):
        raise GoldAuthoringError("gold_manifest_count_mismatch", "冻结 Gold record 数量不一致")
    member_map: dict[str, str] = {}
    for member in members:
        if not isinstance(member, dict):
            raise GoldAuthoringError("gold_manifest_member_invalid", "冻结 Gold 成员无效")
        relpath = member.get("relpath")
        digest = member.get("sha256")
        if not isinstance(relpath, str) or not isinstance(digest, str) or relpath in member_map:
            raise GoldAuthoringError("gold_manifest_member_invalid", "冻结 Gold 成员身份无效")
        path = _safe_child(manifest_path.parent, relpath)
        try:
            actual = _sha256(path.read_bytes())
        except OSError as error:
            raise GoldAuthoringError(
                "gold_manifest_member_missing", "冻结 Gold 成员缺失"
            ) from error
        if actual != digest:
            raise GoldAuthoringError("gold_manifest_member_hash_mismatch", "冻结 Gold 成员哈希无效")
        member_map[relpath] = digest
    if len(member_map) != len(records):
        raise GoldAuthoringError("gold_manifest_member_count_mismatch", "冻结 Gold 成员数量不一致")
    declared_files = {manifest_path.name, *member_map}
    actual_files = {
        path.relative_to(manifest_path.parent).as_posix()
        for path in manifest_path.parent.rglob("*")
        if path.is_file()
    }
    if actual_files != declared_files:
        raise GoldAuthoringError(
            "gold_manifest_closed_world_mismatch",
            "冻结 Gold 目录包含未声明或缺失的文件",
            details={
                "missing": sorted(declared_files - actual_files),
                "extra": sorted(actual_files - declared_files),
            },
        )
    item_count = 0
    gold_policy_sha256 = sha256_file(GOLD_POLICY_PATH)
    selection_chunk_by_id = {item["chunk_id"]: item for item in selection_manifest["chunks"]}
    for record in records:
        relpath = record.get("relpath")
        if member_map.get(relpath) != record.get("sha256"):
            raise GoldAuthoringError(
                "gold_manifest_record_hash_mismatch", "冻结 Gold record 哈希未绑定"
            )
        payload = json.loads(
            _safe_child(manifest_path.parent, relpath).read_bytes().decode("utf-8")
        )
        if (
            set(payload) != GOLD_RECORD_KEYS
            or payload.get("schema") != GOLD_RECORD_SCHEMA
            or payload.get("language") != "zh-CN"
            or payload.get("capability") != "book_atom_extraction"
            or payload.get("selection_generation_id") != selection["generation_id"]
            or payload.get("chunk_id") != record.get("chunk_id")
            or payload.get("work_id") != record.get("work_id")
            or payload.get("revision") != record.get("revision")
            or payload.get("selection_root_sha256") != selection_manifest["root_sha256"]
        ):
            raise GoldAuthoringError(
                "gold_manifest_record_scope_mismatch", "冻结 Gold record 身份无效"
            )
        selection_chunk = selection_chunk_by_id[record["chunk_id"]]
        if payload.get("source_input_sha256") != selection_chunk["input_sha256"]:
            raise GoldAuthoringError(
                "gold_manifest_record_input_mismatch", "冻结 Gold record 输入哈希无效"
            )
        _chunk, _work, input_payload = _selection_chunk(
            generation_dir, selection_manifest, selection_chunk["chunk_id"]
        )
        editor_items = _editor_items(
            payload,
            {item["paragraph_id"]: item for item in input_payload["paragraphs"]},
        )
        count = len(editor_items)
        if count != record.get("items_count"):
            raise GoldAuthoringError(
                "gold_manifest_item_count_mismatch", "冻结 Gold 条目数量不一致"
            )
        item_decision_ids = record.get("item_decision_ids")
        if (
            not isinstance(record.get("decision_id"), str)
            or not isinstance(item_decision_ids, list)
            or len(item_decision_ids) != count
            or len(set(item_decision_ids)) != count
            or any(not isinstance(item, str) for item in item_decision_ids)
        ):
            raise GoldAuthoringError(
                "gold_manifest_approval_incomplete", "冻结 Gold 未完整绑定人工批准收据"
            )
        database_record = connection.execute(
            "SELECT * FROM mf0_selection_gold_record WHERE id = ?",
            (record.get("record_id"),),
        ).fetchone()
        if (
            database_record is None
            or database_record["selection_generation_id"] != selection["generation_id"]
            or database_record["selection_root_sha256"] != selection_manifest["root_sha256"]
            or database_record["chunk_id"] != record.get("chunk_id")
            or database_record["work_id"] != record.get("work_id")
            or database_record["revision"] != record.get("revision")
            or database_record["target_sha256"] != record.get("sha256")
            or database_record["target_items_count"] != count
        ):
            raise GoldAuthoringError(
                "gold_manifest_record_receipt_mismatch",
                "冻结 Gold record 与本地不可变记录不一致",
            )
        record_decision = connection.execute(
            "SELECT * FROM mf0_selection_gold_record_decision WHERE id = ?",
            (record.get("decision_id"),),
        ).fetchone()
        if (
            record_decision is None
            or record_decision["record_id"] != record.get("record_id")
            or record_decision["decision"] != "approved"
            or record_decision["authority_kind"] != "human_local"
            or record_decision["policy_sha256"] != gold_policy_sha256
        ):
            raise GoldAuthoringError(
                "gold_manifest_approval_receipt_mismatch",
                "冻结 Gold record 人工批准收据不存在或不一致",
            )
        for item_ordinal, item_decision_id in enumerate(item_decision_ids):
            item_decision = connection.execute(
                "SELECT * FROM mf0_selection_gold_item_decision WHERE id = ?",
                (item_decision_id,),
            ).fetchone()
            if (
                item_decision is None
                or item_decision["record_id"] != record.get("record_id")
                or item_decision["item_ordinal"] != item_ordinal
                or item_decision["decision"] != "approved"
                or item_decision["authority_kind"] != "human_local"
                or item_decision["policy_sha256"] != gold_policy_sha256
            ):
                raise GoldAuthoringError(
                    "gold_manifest_approval_receipt_mismatch",
                    "冻结 Gold 条目人工批准收据不存在或不一致",
                )
        item_count += count
    if manifest.get("item_count") != item_count:
        raise GoldAuthoringError("gold_manifest_item_total_mismatch", "冻结 Gold 总条目数不一致")
    return {
        "schema": "model-factory-mf0-selection-gold-validation/v1",
        "status": "pass",
        "gold_generation_id": manifest["gold_generation_id"],
        "selection_generation_id": selection["generation_id"],
        "root_sha256": expected_root,
        "manifest_sha256": actual_manifest_sha256,
        "record_count": len(records),
        "item_count": item_count,
    }


def freeze_gold_generation(
    connection: sqlite3.Connection,
    *,
    selection_output_root: Path,
    gold_root: Path,
    generation_id: str,
    reviewer_ref: str,
) -> dict[str, Any]:
    reviewer_ref = reviewer_ref.strip()
    if not reviewer_ref:
        raise GoldAuthoringError("gold_reviewer_required", "冻结 Gold 必须填写本地审核者标识")
    _generation_dir, manifest = _load_selection_context(selection_output_root, generation_id)
    gold_policy = load_gold_policy()
    deleted_chunk_ids = [
        chunk_id
        for chunk_id, row in _current_chunk_lifecycle_rows(connection, generation_id).items()
        if row["action"] == "deleted"
    ]
    if deleted_chunk_ids:
        raise GoldAuthoringError(
            "gold_chunks_deleted_replacement_required",
            f"存在已删除 chunk；正式 Gold 必须覆盖当前 generation 全部 "
            f"{len(manifest['chunks'])} 条，请恢复或补充后再冻结",
            status_code=409,
            details={
                "deleted": len(deleted_chunk_ids),
                "active": len(manifest["chunks"]) - len(deleted_chunk_ids),
                "required": len(manifest["chunks"]),
            },
        )
    current = _current_record_rows(connection, generation_id)
    chunks = manifest["chunks"]
    if len(current) != len(chunks) or any(
        current.get(item["chunk_id"]) is None
        or current[item["chunk_id"]]["decision_id"] is None
        or current[item["chunk_id"]]["approved_item_count"]
        != current[item["chunk_id"]]["target_items_count"]
        for item in chunks
    ):
        approved = sum(1 for row in current.values() if row["decision_id"] is not None)
        raise GoldAuthoringError(
            "gold_not_fully_approved",
            f"必须先逐条批准全部 Gold：当前 {approved}/{len(chunks)}",
            status_code=409,
        )
    gold_generation_id = _gold_generation_id()
    generations_root = gold_root.expanduser().resolve() / "generations"
    final_dir = generations_root / gold_generation_id
    partial_dir = generations_root / f".p-{uuid.uuid4().hex}"
    if filesystem_path(final_dir).exists():
        raise GoldAuthoringError(
            "gold_generation_exists", "Gold generation 已存在", status_code=409
        )
    filesystem_path(partial_dir).mkdir(parents=True)
    created_at = _utc_now()
    ordered_rows = [current[item["chunk_id"]] for item in chunks]
    try:
        records_dir = partial_dir / "records"
        filesystem_path(records_dir).mkdir()
        records = []
        members = []
        item_count = 0
        for ordinal, (chunk, row) in enumerate(zip(chunks, ordered_rows, strict=True)):
            source_path = _safe_child(gold_root, str(row["target_asset_relpath"]))
            content = source_path.read_bytes()
            if _sha256(content) != row["target_sha256"]:
                raise GoldAuthoringError("gold_asset_hash_mismatch", "待冻结 Gold 资产哈希不一致")
            relpath = f"records/{row['id']}.json"
            destination = _safe_child(partial_dir, relpath)
            destination.write_bytes(content)
            members.append({"relpath": relpath, "sha256": row["target_sha256"]})
            records.append(
                {
                    "ordinal": ordinal,
                    "chunk_id": chunk["chunk_id"],
                    "work_id": chunk["work_id"],
                    "record_id": row["id"],
                    "revision": row["revision"],
                    "decision_id": row["decision_id"],
                    "item_decision_ids": [
                        item_decision["id"]
                        for item_decision in connection.execute(
                            """
                            SELECT id FROM mf0_selection_gold_item_decision
                            WHERE record_id = ? AND decision = 'approved'
                            ORDER BY item_ordinal
                            """,
                            (row["id"],),
                        ).fetchall()
                    ],
                    "items_count": row["target_items_count"],
                    "relpath": relpath,
                    "sha256": row["target_sha256"],
                }
            )
            item_count += int(row["target_items_count"])
        without_root = {
            "schema": GOLD_GENERATION_SCHEMA,
            "gold_generation_id": gold_generation_id,
            "state": "frozen",
            "language": "zh-CN",
            "capability": "book_atom_extraction",
            "partition": "model_selection",
            "training_eligibility": "never",
            "forbidden_uses": ["train", "validation", "evaluation_test", "few_shot"],
            "selection_generation": {
                "generation_id": generation_id,
                "root_sha256": manifest["root_sha256"],
                "manifest_sha256": _sha256(canonical_json(manifest) + b"\n"),
            },
            "contracts": {
                **{name: digest for name, digest in current_selection_contract_hashes().items()},
                "gold_policy": sha256_file(GOLD_POLICY_PATH),
                "binder_version": gold_policy["binder"]["version"],
            },
            "authority": {"kind": "human_local", "reviewer_ref": reviewer_ref},
            "record_count": len(records),
            "item_count": item_count,
            "records": records,
            "members": members,
            "created_at": created_at,
            "root_algorithm": "sha256(jcs(manifest_without_root_sha256))",
        }
        root_sha256 = _sha256(canonical_json(without_root))
        frozen_manifest = {**without_root, "root_sha256": root_sha256}
        manifest_content = canonical_json(frozen_manifest) + b"\n"
        manifest_path = partial_dir / "manifest.json"
        filesystem_path(manifest_path).write_bytes(manifest_content)
        validate_gold_generation(
            manifest_path,
            selection_output_root=selection_output_root,
            connection=connection,
        )
        filesystem_path(partial_dir).rename(filesystem_path(final_dir))
        manifest_sha256 = _sha256(manifest_content)
        manifest_relpath = (final_dir / "manifest.json").relative_to(gold_root.resolve()).as_posix()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if any(
                row["action"] == "deleted"
                for row in _current_chunk_lifecycle_rows(connection, generation_id).values()
            ):
                raise GoldAuthoringError(
                    "gold_changed_during_freeze",
                    "Gold 冻结过程中有 chunk 被删除，请恢复或补充后重试",
                    status_code=409,
                )
            latest = _current_record_rows(connection, generation_id)
            if [latest.get(item["chunk_id"])["id"] for item in chunks] != [
                row["id"] for row in ordered_rows
            ] or any(latest[item["chunk_id"]]["decision_id"] is None for item in chunks):
                raise GoldAuthoringError(
                    "gold_changed_during_freeze",
                    "Gold 在冻结过程中发生变化，请重新冻结",
                    status_code=409,
                )
            connection.execute(
                """
                INSERT INTO mf0_selection_gold_generation(
                    id, selection_generation_id, selection_root_sha256, manifest_relpath,
                    manifest_sha256, root_sha256, record_count, item_count, state,
                    authority_kind, local_reviewer_ref, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'frozen', 'human_local', ?, ?)
                """,
                (
                    gold_generation_id,
                    generation_id,
                    manifest["root_sha256"],
                    manifest_relpath,
                    manifest_sha256,
                    root_sha256,
                    len(records),
                    item_count,
                    reviewer_ref,
                    created_at,
                ),
            )
            connection.executemany(
                """
                INSERT INTO mf0_selection_gold_generation_member(
                    gold_generation_id, record_id, chunk_id, ordinal
                ) VALUES (?, ?, ?, ?)
                """,
                [
                    (gold_generation_id, row["id"], chunk["chunk_id"], ordinal)
                    for ordinal, (chunk, row) in enumerate(zip(chunks, ordered_rows, strict=True))
                ],
            )
            connection.commit()
        except BaseException:
            connection.rollback()
            shutil.rmtree(filesystem_path(final_dir), ignore_errors=True)
            raise
    except BaseException:
        shutil.rmtree(filesystem_path(partial_dir), ignore_errors=True)
        raise
    return {
        "schema": "model-factory-mf0-selection-gold-validation/v1",
        "status": "pass",
        "gold_generation_id": gold_generation_id,
        "selection_generation_id": generation_id,
        "root_sha256": root_sha256,
        "manifest_sha256": manifest_sha256,
        "manifest_path": str(final_dir / "manifest.json"),
        "record_count": len(records),
        "item_count": item_count,
    }
