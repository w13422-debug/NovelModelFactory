from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import sqlite3
import unicodedata
import uuid
import zipfile
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from model_factory.autodl.profiles import AutoDLError
from model_factory.mf0.contracts import load_model_lock
from model_factory.mf0.gold_service import validate_gold_generation
from model_factory.mf0.selection import canonical_json, filesystem_path


BASELINE = "qwen25-7b-instruct"
CHALLENGER = "qwen3-8b-nonthinking"
CANDIDATES = (BASELINE, CHALLENGER)
CHOICES = frozenset({"a", "b", "tie"})
DIMENSIONS = (
    "evidence",
    "subject",
    "over_inference",
    "classification",
    "granularity",
    "omission",
    "overall",
)
STUDY_SCHEMA = "model-factory-mf0-selection-study/v1"
SCORE_SCHEMA = "model-factory-mf0-selection-score/v1"
BLIND_SCHEMA = "model-factory-mf0-selection-blind-receipt/v1"
REPORT_SCHEMA = "model-factory-mf0-base-model-selection/v1"
CREATE_CONFIRMATION = "create-anonymous-base-model-study"
FINALIZE_CONFIRMATION = "freeze-unblind-and-select"
PRIMARY_COUNT = 100
CONTROL_COUNT = 10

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
ITEM_KEYS = frozenset(
    {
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
)


class EvaluationError(AutoDLError):
    """A local MF-0 scoring or anonymous-review contract failure."""


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _json(raw: bytes, *, code: str, message: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise EvaluationError(code, message) from error
    if not isinstance(payload, dict):
        raise EvaluationError(code, message)
    return payload


def _evaluation_json(value: Any) -> bytes:
    """Canonical local encoding for evaluation receipts, including finite metrics."""

    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as error:
        raise EvaluationError("evaluation_number_invalid", "评测产物包含无效数值") from error
    return encoded.encode("utf-8")


def _safe_child(root: Path, relpath: str) -> Path:
    pure = PurePosixPath(relpath)
    if pure.is_absolute() or not pure.parts or any(part in {"", ".", ".."} for part in pure.parts):
        raise EvaluationError("evaluation_path_invalid", "评测产物路径无效")
    resolved_root = root.expanduser().resolve()
    candidate = resolved_root.joinpath(*pure.parts).resolve()
    if candidate != resolved_root and resolved_root not in candidate.parents:
        raise EvaluationError("evaluation_path_invalid", "评测产物路径越过数据目录")
    return candidate


def _data_path(data_home: Path, relpath: str) -> Path:
    normalized = relpath.replace("\\", "/")
    if normalized.startswith("workspace/"):
        return filesystem_path(_safe_child(data_home, normalized))
    return filesystem_path(
        _safe_child(data_home / "workspace" / "mf0" / "base-inference" / "pairs", normalized)
    )


def _write_nonreplace(path: Path, raw: bytes) -> str:
    path = filesystem_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = _sha256(raw)
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.partial"
    try:
        with temporary.open("xb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError as error:
            if path.read_bytes() != raw:
                raise EvaluationError(
                    "evaluation_artifact_conflict",
                    "评测产物已存在且内容冲突",
                    status_code=409,
                ) from error
    finally:
        temporary.unlink(missing_ok=True)
    return digest


def _rooted(payload: dict[str, Any]) -> dict[str, Any]:
    return {**payload, "root_sha256": _sha256(_evaluation_json(payload))}


def _study_row(connection: sqlite3.Connection, study_id: str) -> sqlite3.Row:
    row = connection.execute(
        "SELECT * FROM mf0_model_selection_study WHERE id = ?", (study_id,)
    ).fetchone()
    if row is None:
        raise EvaluationError(
            "selection_study_not_found", "基础模型匿名评测不存在", status_code=404
        )
    return row


def _pair_rows(
    connection: sqlite3.Connection, pair_id: str
) -> tuple[sqlite3.Row, dict[str, sqlite3.Row]]:
    pair = connection.execute(
        "SELECT * FROM mf0_base_inference_pair WHERE id = ?", (pair_id,)
    ).fetchone()
    if pair is None:
        raise EvaluationError("inference_pair_not_found", "双模型推理任务不存在", status_code=404)
    rows = connection.execute(
        "SELECT * FROM mf0_base_inference_run WHERE pair_id = ? ORDER BY candidate_id",
        (pair_id,),
    ).fetchall()
    runs = {str(row["candidate_id"]): row for row in rows}
    if set(runs) != set(CANDIDATES):
        raise EvaluationError(
            "selection_outputs_incomplete", "双模型输出集合不完整", status_code=409
        )
    if any(
        row["output_bundle_relpath"] is None
        or row["output_manifest_sha256"] is None
        or int(row["completed_chunks"]) != int(pair["chunk_count"])
        for row in rows
    ):
        raise EvaluationError(
            "selection_outputs_incomplete", "两份真实输出尚未完整冻结", status_code=409
        )
    return pair, runs


def _declared_zip(
    raw: bytes, *, code: str, message: str
) -> tuple[zipfile.ZipFile, dict[str, bytes]]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw), "r")
    except zipfile.BadZipFile as error:
        raise EvaluationError(code, message) from error
    names = archive.namelist()
    if len(names) != len(set(names)) or names != sorted(names):
        archive.close()
        raise EvaluationError(code, message)
    return archive, {name: archive.read(name) for name in names}


def _validate_gate(gate: dict[str, Any]) -> None:
    primary = gate.get("primary_metric")
    secondary = gate.get("secondary_metrics")
    bootstrap = gate.get("paired_bootstrap")
    rules = gate.get("replacement_gates")
    expected_rule_ids = [
        ("raw_work_macro_atom_f1", "ci_low", ">", 0),
        ("schema_valid_rate", "ci_low", ">=", -0.01),
        ("subject_accuracy", "ci_low", ">=", -0.01),
        ("not_found_quote_rate", "ci_high", "<=", 0.005),
        ("critical_atom_recall", "point", ">=", 0),
        ("critical_atom_recall", "ci_low", ">=", -0.01),
        ("blind_net_win_rate", "count", ">=", 100),
        ("blind_net_win_rate", "ci_low", ">", 0),
    ]
    if (
        gate.get("schema") != "model-factory-mf0-selection-gate/v1"
        or gate.get("state") != "preregistered"
        or gate.get("language") != "zh-CN"
        or gate.get("capability") != "book_atom_extraction"
        or gate.get("partition") != "model_selection"
        or gate.get("training_eligibility") != "never"
        or gate.get("raw_output_contract") != "book-atom-candidate/v1"
        or gate.get("minimum_works") != 5
        or not isinstance(primary, dict)
        or primary.get("id") != "raw_work_macro_atom_f1"
        or primary.get("parse_view") != "raw_strict_json"
        or primary.get("match_key")
        != ["work_id", "paragraph_id", "start_cp", "end_cp", "atom_kind"]
        or primary.get("matching") != "deterministic_one_to_one_maximum_cardinality"
        or primary.get("invalid_schema_sample") != "empty_prediction"
        or primary.get("work_aggregation") != "equal_weight_macro"
        or primary.get("empty_gold_and_prediction_f1") != 1
        or not isinstance(secondary, dict)
        or set(secondary)
        != {
            "schema_valid_rate",
            "subject_accuracy",
            "not_found_quote_rate",
            "critical_atom_recall",
        }
        or not isinstance(bootstrap, dict)
        or bootstrap.get("unit") != "work_id"
        or bootstrap.get("replicates") != 10000
        or bootstrap.get("seed") != 20260811
        or bootstrap.get("interval") != "percentile_95"
        or bootstrap.get("difference") != "qwen3_minus_qwen25"
        or not isinstance(rules, list)
        or [
            (item.get("metric"), item.get("bound"), item.get("operator"), item.get("value"))
            for item in rules
            if isinstance(item, dict)
        ]
        != expected_rule_ids
    ):
        raise EvaluationError("selection_gate_invalid", "冻结的基础模型选型门契约无效")


def _read_run_bundle(data_home: Path, pair: sqlite3.Row, run: sqlite3.Row) -> dict[str, Any]:
    path = _data_path(data_home, str(run["bundle_relpath"]))
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise EvaluationError("inference_bundle_missing", "本地推理 Run Bundle 缺失") from error
    if _sha256(raw) != run["bundle_sha256"]:
        raise EvaluationError("inference_bundle_hash_mismatch", "本地推理 Run Bundle 哈希不一致")
    archive, members = _declared_zip(
        raw, code="inference_bundle_invalid", message="本地推理 Run Bundle 无效"
    )
    try:
        manifest_raw = members.get("run-manifest.json", b"")
        manifest = _json(
            manifest_raw, code="inference_bundle_invalid", message="推理 Run manifest 无效"
        )
        without_root = {key: value for key, value in manifest.items() if key != "root_sha256"}
        if (
            manifest_raw != canonical_json(manifest) + b"\n"
            or manifest.get("root_sha256") != run["bundle_root_sha256"]
            or _sha256(canonical_json(without_root)) != run["bundle_root_sha256"]
            or manifest.get("pair_id") != pair["id"]
            or manifest.get("run_id") != run["id"]
            or manifest.get("candidate", {}).get("id") != run["candidate_id"]
        ):
            raise EvaluationError("inference_bundle_identity_mismatch", "推理 Run Bundle 身份无效")
        files = manifest.get("files")
        if not isinstance(files, list):
            raise EvaluationError("inference_bundle_invalid", "推理 Run Bundle 文件表无效")
        declared = {"run-manifest.json"}
        for entry in files:
            if not isinstance(entry, dict):
                raise EvaluationError("inference_bundle_invalid", "推理 Run Bundle 文件表无效")
            relpath = entry.get("relpath")
            content = members.get(relpath) if isinstance(relpath, str) else None
            if (
                not isinstance(relpath, str)
                or relpath in declared
                or content is None
                or entry.get("size") != len(content)
                or entry.get("sha256") != _sha256(content)
            ):
                raise EvaluationError(
                    "inference_bundle_member_mismatch", "推理 Run Bundle 成员无效"
                )
            declared.add(relpath)
        if set(members) != declared:
            raise EvaluationError(
                "inference_bundle_closed_world_mismatch", "推理 Run Bundle 不是闭世界"
            )

        model_lock_raw = members.get("contracts/model-lock.json", b"")
        model_lock = _json(
            model_lock_raw,
            code="model_lock_invalid",
            message="冻结基础模型候选锁无效",
        )
        lock_candidates = {
            item.get("id"): item
            for item in model_lock.get("candidates", [])
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        }
        locked_candidate = lock_candidates.get(str(run["candidate_id"]))
        manifest_candidate = manifest.get("candidate")
        if (
            _sha256(model_lock_raw) != pair["model_lock_sha256"]
            or manifest.get("contracts", {}).get("model_lock") != pair["model_lock_sha256"]
            or not isinstance(manifest_candidate, dict)
            or not isinstance(locked_candidate, dict)
            or any(
                manifest_candidate.get(key) != locked_candidate.get(key)
                for key in (
                    "id",
                    "repository",
                    "revision",
                    "thinking",
                    "chat_template_kwargs",
                )
            )
            or run["repository"] != locked_candidate.get("repository")
            or run["revision"] != locked_candidate.get("revision")
        ):
            raise EvaluationError(
                "model_lock_identity_mismatch", "推理 Run 与冻结基础模型候选锁不一致"
            )

        selection_raw = members.get("selection/manifest.json", b"")
        gate_raw = members.get("contracts/selection-gate.json", b"")
        schema_raw = members.get("contracts/response-schema.json", b"")
        selection = _json(
            selection_raw,
            code="selection_manifest_invalid",
            message="冻结选型 manifest 无效",
        )
        gate = _json(gate_raw, code="selection_gate_invalid", message="冻结选型门无效")
        _validate_gate(gate)
        if (
            _sha256(selection_raw) != pair["selection_manifest_sha256"]
            or selection.get("root_sha256") != pair["selection_root_sha256"]
            or selection.get("generation_id") != pair["selection_generation_id"]
            or selection.get("chunk_count") != pair["chunk_count"]
            or _sha256(gate_raw) != pair["selection_gate_sha256"]
            or _sha256(schema_raw) != pair["response_schema_sha256"]
            or manifest.get("contracts", {}).get("selection_gate") != pair["selection_gate_sha256"]
        ):
            raise EvaluationError("selection_contract_mismatch", "推理输出绑定的选型契约不一致")
        chunks = selection.get("chunks")
        if not isinstance(chunks, list) or len(chunks) != int(pair["chunk_count"]):
            raise EvaluationError("selection_coverage_invalid", "冻结选型 chunk 覆盖无效")
        inputs: dict[str, dict[str, Any]] = {}
        for chunk in chunks:
            if not isinstance(chunk, dict):
                raise EvaluationError("selection_chunk_invalid", "冻结选型 chunk 无效")
            chunk_id = chunk.get("chunk_id")
            relpath = chunk.get("input_relpath")
            input_raw = members.get(f"selection/{relpath}") if isinstance(relpath, str) else None
            if (
                not isinstance(chunk_id, str)
                or chunk_id in inputs
                or input_raw is None
                or _sha256(input_raw) != chunk.get("input_sha256")
            ):
                raise EvaluationError("selection_input_mismatch", "冻结选型输入身份无效")
            payload = _json(input_raw, code="selection_input_invalid", message="冻结选型输入无效")
            if (
                input_raw != canonical_json(payload) + b"\n"
                or payload.get("chunk_id") != chunk_id
                or payload.get("work_id") != chunk.get("work_id")
                or not isinstance(payload.get("paragraphs"), list)
            ):
                raise EvaluationError("selection_input_mismatch", "冻结选型输入与 manifest 不一致")
            inputs[chunk_id] = payload
        return {
            "manifest": manifest,
            "locked_candidate": locked_candidate,
            "selection": selection,
            "gate": gate,
            "gate_raw": gate_raw,
            "inputs": inputs,
        }
    finally:
        archive.close()


def _read_output_bundle(data_home: Path, pair: sqlite3.Row, run: sqlite3.Row) -> dict[str, str]:
    path = _data_path(data_home, str(run["output_bundle_relpath"]))
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise EvaluationError("inference_output_missing", "本地基础模型输出缺失") from error
    if _sha256(raw) != run["output_bundle_sha256"]:
        raise EvaluationError("inference_output_hash_mismatch", "本地基础模型输出哈希不一致")
    archive, members = _declared_zip(
        raw, code="inference_output_invalid", message="本地基础模型输出 Bundle 无效"
    )
    try:
        manifest_raw = members.get("output-manifest.json", b"")
        manifest = _json(
            manifest_raw,
            code="inference_output_invalid",
            message="本地基础模型输出 manifest 无效",
        )
        without_root = {key: value for key, value in manifest.items() if key != "root_sha256"}
        if (
            manifest_raw != canonical_json(manifest) + b"\n"
            or _sha256(manifest_raw) != run["output_manifest_sha256"]
            or manifest.get("root_sha256") != run["output_root_sha256"]
            or _sha256(canonical_json(without_root)) != run["output_root_sha256"]
            or manifest.get("pair_id") != pair["id"]
            or manifest.get("candidate_id") != run["candidate_id"]
            or manifest.get("selection_root_sha256") != pair["selection_root_sha256"]
            or manifest.get("runtime_manifest_sha256") != pair["runtime_manifest_sha256"]
        ):
            raise EvaluationError("inference_output_identity_mismatch", "本地基础模型输出身份无效")
        declared = {"output-manifest.json"}
        responses: dict[str, str] = {}
        entries = manifest.get("members")
        if not isinstance(entries, list) or len(entries) != int(pair["chunk_count"]):
            raise EvaluationError("inference_output_coverage_invalid", "基础模型输出覆盖无效")
        for entry in entries:
            if not isinstance(entry, dict):
                raise EvaluationError("inference_output_member_invalid", "基础模型输出成员无效")
            relpath = entry.get("relpath")
            chunk_id = entry.get("chunk_id")
            content = members.get(relpath) if isinstance(relpath, str) else None
            if (
                not isinstance(chunk_id, str)
                or chunk_id in responses
                or not isinstance(relpath, str)
                or relpath != f"chunks/{chunk_id}.json"
                or content is None
                or entry.get("size") != len(content)
                or entry.get("sha256") != _sha256(content)
            ):
                raise EvaluationError("inference_output_member_invalid", "基础模型输出成员无效")
            payload = _json(
                content,
                code="inference_output_member_invalid",
                message="基础模型输出成员无效",
            )
            response = payload.get("raw_response_utf8")
            if (
                content != canonical_json(payload) + b"\n"
                or payload.get("candidate_id") != run["candidate_id"]
                or payload.get("chunk_id") != chunk_id
                or payload.get("http_status") != 200
                or not isinstance(response, str)
                or payload.get("response_sha256") != _sha256(response.encode("utf-8"))
            ):
                raise EvaluationError(
                    "inference_output_member_identity_mismatch", "基础模型响应身份无效"
                )
            responses[chunk_id] = response
            declared.add(relpath)
        if set(members) != declared:
            raise EvaluationError(
                "inference_output_closed_world_mismatch", "基础模型输出不是闭世界"
            )
        return responses
    finally:
        archive.close()


def _read_gold(
    connection: sqlite3.Connection,
    *,
    pair: sqlite3.Row,
    selection_output_root: Path,
    gold_root: Path,
) -> dict[str, dict[str, Any]]:
    row = connection.execute(
        "SELECT * FROM mf0_selection_gold_generation WHERE id = ? AND state = 'frozen'",
        (pair["gold_generation_id"],),
    ).fetchone()
    if row is None:
        raise EvaluationError("gold_generation_missing", "冻结 Gold generation 不存在")
    manifest_path = _safe_child(gold_root, str(row["manifest_relpath"]))
    validation = validate_gold_generation(
        manifest_path,
        selection_output_root=selection_output_root,
        connection=connection,
    )
    try:
        manifest_raw = manifest_path.read_bytes()
    except OSError as error:
        raise EvaluationError("gold_manifest_missing", "冻结 Gold manifest 缺失") from error
    manifest = _json(manifest_raw, code="gold_manifest_invalid", message="冻结 Gold manifest 无效")
    if (
        validation.get("root_sha256") != pair["gold_root_sha256"]
        or _sha256(manifest_raw) != pair["gold_manifest_sha256"]
        or manifest.get("selection_generation", {}).get("generation_id")
        != pair["selection_generation_id"]
    ):
        raise EvaluationError("gold_identity_mismatch", "冻结 Gold 与推理 pair 不一致")
    generation_dir = manifest_path.parent
    records: dict[str, dict[str, Any]] = {}
    for entry in manifest.get("records", []):
        if not isinstance(entry, dict):
            raise EvaluationError("gold_manifest_invalid", "冻结 Gold record 表无效")
        relpath = entry.get("relpath")
        chunk_id = entry.get("chunk_id")
        if not isinstance(relpath, str) or not isinstance(chunk_id, str) or chunk_id in records:
            raise EvaluationError("gold_manifest_invalid", "冻结 Gold record 身份无效")
        path = _safe_child(generation_dir, relpath)
        try:
            raw = path.read_bytes()
        except OSError as error:
            raise EvaluationError("gold_record_missing", "冻结 Gold record 缺失") from error
        if _sha256(raw) != entry.get("sha256"):
            raise EvaluationError("gold_record_hash_mismatch", "冻结 Gold record 哈希不一致")
        payload = _json(raw, code="gold_record_invalid", message="冻结 Gold record 无效")
        if payload.get("chunk_id") != chunk_id or payload.get("work_id") != entry.get("work_id"):
            raise EvaluationError("gold_record_identity_mismatch", "冻结 Gold record 身份不一致")
        records[chunk_id] = payload
    if len(records) != int(pair["chunk_count"]):
        raise EvaluationError("gold_coverage_invalid", "冻结 Gold 未覆盖全部选型 chunk")
    return records


def _all_occurrences(text: str, quote: str) -> list[int]:
    positions: list[int] = []
    offset = 0
    while True:
        found = text.find(quote, offset)
        if found < 0:
            return positions
        positions.append(found)
        offset = found + 1


def _bind_quote(input_payload: dict[str, Any], quote: str) -> dict[str, Any]:
    matches: list[tuple[dict[str, Any], int]] = []
    for paragraph in input_payload["paragraphs"]:
        if not isinstance(paragraph, dict) or not isinstance(paragraph.get("text"), str):
            continue
        for local_start in _all_occurrences(paragraph["text"], quote):
            matches.append((paragraph, local_start))
    if not matches:
        return {"state": "not_found", "paragraph_id": None, "start_cp": None, "end_cp": None}
    if len(matches) != 1:
        return {"state": "ambiguous", "paragraph_id": None, "start_cp": None, "end_cp": None}
    paragraph, local_start = matches[0]
    start = int(paragraph["start_cp"]) + local_start
    return {
        "state": "resolved",
        "paragraph_id": paragraph["paragraph_id"],
        "start_cp": start,
        "end_cp": start + len(quote),
    }


def _valid_subjects(value: object) -> bool:
    return isinstance(value, list) and all(
        isinstance(item, dict)
        and set(item) == {"name", "role"}
        and isinstance(item.get("name"), str)
        and bool(item["name"])
        and item.get("role") in SUBJECT_ROLES
        for item in value
    )


def _strict_item(item: object) -> bool:
    return (
        isinstance(item, dict)
        and set(item) == ITEM_KEYS
        and item.get("atom_kind") in ATOM_KINDS
        and isinstance(item.get("title"), str)
        and bool(item["title"])
        and isinstance(item.get("observation"), str)
        and bool(item["observation"])
        and all(
            isinstance(item.get(name), str)
            for name in (
                "interpretation",
                "applicability",
                "limitations",
                "paragraph_id_hint",
            )
        )
        and isinstance(item.get("model_quote"), str)
        and bool(item["model_quote"])
        and _valid_subjects(item.get("subject_mentions"))
        and item.get("observation_confidence") in OBSERVATION_CONFIDENCE
        and item.get("interpretation_confidence") in INTERPRETATION_CONFIDENCE
    )


def parse_and_bind_response(raw_response: str, input_payload: dict[str, Any]) -> dict[str, Any]:
    content = ""
    error_code: str | None = None
    try:
        wrapper = json.loads(raw_response)
        content = wrapper["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            raise TypeError
    except (json.JSONDecodeError, KeyError, IndexError, TypeError):
        return {
            "schema_valid": False,
            "error_code": "openai_wrapper_invalid",
            "raw_content": "",
            "items": [],
            "raw_quote_bindings": [],
        }
    try:
        payload = json.loads(content)
    except json.JSONDecodeError:
        payload = None
        error_code = "candidate_json_invalid"
    raw_items = payload.get("items") if isinstance(payload, dict) else None
    raw_quote_bindings: list[dict[str, Any]] = []
    if isinstance(raw_items, list):
        for item in raw_items:
            if (
                isinstance(item, dict)
                and isinstance(item.get("model_quote"), str)
                and item["model_quote"]
            ):
                raw_quote_bindings.append(_bind_quote(input_payload, item["model_quote"]))
    schema_valid = (
        isinstance(payload, dict)
        and set(payload) == {"schema", "items"}
        and payload.get("schema") == "book-atom-candidate/v1"
        and isinstance(raw_items, list)
        and all(_strict_item(item) for item in raw_items)
    )
    if not schema_valid and error_code is None:
        error_code = "candidate_schema_invalid"
    items: list[dict[str, Any]] = []
    if schema_valid:
        for ordinal, item in enumerate(raw_items):
            binding = _bind_quote(input_payload, item["model_quote"])
            items.append({"ordinal": ordinal, **item, "binding": binding})
    return {
        "schema_valid": schema_valid,
        "error_code": error_code,
        "raw_content": content,
        "items": items,
        "raw_quote_bindings": raw_quote_bindings,
    }


def _blind_identity_patterns() -> tuple[re.Pattern[str], ...]:
    """Build the exact frozen model-identity markers forbidden before unblinding."""

    values = {BASELINE, CHALLENGER}
    for candidate in load_model_lock()["candidates"]:
        values.update(
            str(candidate[key])
            for key in ("id", "repository", "revision")
            if isinstance(candidate.get(key), str) and candidate[key]
        )
        candidate_id = candidate.get("id")
        if isinstance(candidate_id, str):
            values.add(candidate_id.removesuffix("-nonthinking"))
        repository = candidate.get("repository")
        if isinstance(repository, str) and "/" in repository:
            values.add(repository.rsplit("/", 1)[1])
    return tuple(
        re.compile(re.escape(value), re.IGNORECASE)
        for value in sorted(values, key=len, reverse=True)
    )


BLIND_IDENTITY_PATTERNS = _blind_identity_patterns()


def _blind_safe_value(value: Any) -> Any:
    if isinstance(value, str):
        for pattern in BLIND_IDENTITY_PATTERNS:
            value = pattern.sub("[候选身份已脱敏]", value)
        return value
    if isinstance(value, list):
        return [_blind_safe_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _blind_safe_value(item) for key, item in value.items()}
    return value


def _blind_view(value: dict[str, Any]) -> dict[str, Any]:
    """Return the candidate view permitted before unblinding.

    Raw model material remains available to local deterministic scoring, but no
    API response may disclose a frozen candidate ID, repository, or revision.
    Structured model fields are recursively scrubbed because a candidate can
    self-identify while otherwise satisfying the response schema.
    """

    if not value["schema_valid"]:
        return {
            "error_code": value["error_code"] or "candidate_schema_invalid",
            "items": [],
        }
    return {"items": _blind_safe_value(value["items"])}


def _normalized_subjects(items: Iterable[dict[str, Any]]) -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted(
            {
                (
                    unicodedata.normalize("NFC", str(item["name"])).strip(),
                    str(item["role"]),
                )
                for item in items
            }
        )
    )


def _gold_items(record: dict[str, Any]) -> list[dict[str, Any]]:
    targets = record["target"]["items"]
    bindings = record["bindings"]
    importance = record["importance"]
    return [
        {
            "ordinal": ordinal,
            **target,
            "binding": {
                "state": "resolved",
                "paragraph_id": binding["paragraph_id"],
                "start_cp": binding["char_start"],
                "end_cp": binding["char_end"],
            },
            "importance": importance_item["importance"],
        }
        for ordinal, (target, binding, importance_item) in enumerate(
            zip(targets, bindings, importance, strict=True)
        )
    ]


def _atom_key(work_id: str, item: dict[str, Any]) -> tuple[Any, ...] | None:
    binding = item.get("binding")
    if not isinstance(binding, dict) or binding.get("state") != "resolved":
        return None
    return (
        work_id,
        binding["paragraph_id"],
        binding["start_cp"],
        binding["end_cp"],
        item["atom_kind"],
    )


def _f1(tp: int, fp: int, fn: int) -> float:
    denominator = 2 * tp + fp + fn
    return 1.0 if denominator == 0 else (2.0 * tp) / denominator


def _mean(values: Iterable[float]) -> float | None:
    sequence = list(values)
    return None if not sequence else sum(sequence) / len(sequence)


def _compute_candidate_metrics(
    *,
    candidate_id: str,
    outputs: dict[str, str],
    inputs: dict[str, dict[str, Any]],
    gold: dict[str, dict[str, Any]],
    view: str = "raw_strict_json",
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    if view not in {"raw_strict_json", "post_validation"}:
        raise EvaluationError("evaluation_view_invalid", "评测视图无效")
    work_rows: dict[str, dict[str, Any]] = {}
    parsed: dict[str, dict[str, Any]] = {}
    for input_payload in inputs.values():
        work_id = str(input_payload["work_id"])
        work_rows.setdefault(
            work_id,
            {
                "work_id": work_id,
                "chunks": 0,
                "schema_valid_chunks": 0,
                "tp": 0,
                "fp": 0,
                "fn": 0,
                "not_found": 0,
                "raw_quote_items": 0,
                "subject_correct": 0,
                "subject_total": 0,
                "critical_matched": 0,
                "critical_total": 0,
                "pre_filter_items": 0,
                "post_filter_dropped": 0,
            },
        )["chunks"] += 1

    for chunk_id, input_payload in inputs.items():
        work_id = str(input_payload["work_id"])
        row = work_rows[work_id]
        result = parse_and_bind_response(outputs[chunk_id], input_payload)
        parsed[chunk_id] = result
        row["schema_valid_chunks"] += int(result["schema_valid"])
        raw_predictions = result["items"] if result["schema_valid"] else []
        row["pre_filter_items"] += len(raw_predictions)
        if view == "raw_strict_json":
            row["raw_quote_items"] += len(result["raw_quote_bindings"])
            row["not_found"] += sum(
                binding["state"] == "not_found" for binding in result["raw_quote_bindings"]
            )
            predictions = raw_predictions
        else:
            predictions = []
            seen_keys: set[tuple[Any, ...]] = set()
            for prediction in raw_predictions:
                key = _atom_key(work_id, prediction)
                if key is None or key in seen_keys:
                    continue
                seen_keys.add(key)
                predictions.append(prediction)
            row["post_filter_dropped"] += len(raw_predictions) - len(predictions)
            row["raw_quote_items"] += len(predictions)
        expected = _gold_items(gold[chunk_id])
        pred_groups: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
        gold_groups: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
        for item in predictions:
            key = _atom_key(work_id, item)
            if key is not None:
                pred_groups[key].append(item)
        for item in expected:
            key = _atom_key(work_id, item)
            if key is None:
                raise EvaluationError("gold_binding_invalid", "Gold 条目缺少已解析证据")
            gold_groups[key].append(item)
        matched = 0
        for key in sorted(set(pred_groups) | set(gold_groups), key=repr):
            pred_items = pred_groups[key]
            gold_items = gold_groups[key]
            count = min(len(pred_items), len(gold_items))
            matched += count
            for prediction, target in zip(pred_items[:count], gold_items[:count], strict=True):
                target_subjects = _normalized_subjects(target["subject_mentions"])
                if target_subjects:
                    row["subject_total"] += 1
                    row["subject_correct"] += int(
                        _normalized_subjects(prediction["subject_mentions"]) == target_subjects
                    )
                if target["importance"] == "critical":
                    row["critical_matched"] += 1
        row["tp"] += matched
        row["fp"] += len(predictions) - matched
        row["fn"] += len(expected) - matched
        row["critical_total"] += sum(item["importance"] == "critical" for item in expected)

    per_work: dict[str, dict[str, Any]] = {}
    for work_id, row in sorted(work_rows.items()):
        per_work[work_id] = {
            **row,
            "raw_work_macro_atom_f1": _f1(row["tp"], row["fp"], row["fn"]),
            "schema_valid_rate": row["schema_valid_chunks"] / row["chunks"],
            "subject_accuracy": (
                row["subject_correct"] / row["subject_total"] if row["subject_total"] else None
            ),
            "not_found_quote_rate": (
                row["not_found"] / row["raw_quote_items"] if row["raw_quote_items"] else 0.0
            ),
            "critical_atom_recall": (
                row["critical_matched"] / row["critical_total"] if row["critical_total"] else None
            ),
            "post_filter_drop_rate": (
                row["post_filter_dropped"] / row["pre_filter_items"]
                if row["pre_filter_items"]
                else 0.0
            ),
        }
    metric_ids = (
        "raw_work_macro_atom_f1",
        "schema_valid_rate",
        "subject_accuracy",
        "not_found_quote_rate",
        "critical_atom_recall",
    )
    points = {
        metric: _mean(float(work[metric]) for work in per_work.values() if work[metric] is not None)
        for metric in metric_ids
    }
    return (
        {
            "candidate_id": candidate_id,
            "view": view,
            "chunk_count": len(inputs),
            "work_count": len(per_work),
            "point": points,
            "per_work": per_work,
        },
        parsed,
    )


def _nearest_percentile(sorted_values: list[float], probability: float) -> float:
    index = max(0, min(len(sorted_values) - 1, math.ceil(probability * len(sorted_values)) - 1))
    return sorted_values[index]


def _bootstrap_comparison(
    baseline: dict[str, Any],
    challenger: dict[str, Any],
    metric: str,
    *,
    seed: int,
    replicates: int,
) -> dict[str, Any]:
    baseline_work = baseline["per_work"]
    challenger_work = challenger["per_work"]
    work_ids = sorted(
        work_id
        for work_id in set(baseline_work) & set(challenger_work)
        if baseline_work[work_id][metric] is not None
        and challenger_work[work_id][metric] is not None
    )
    if not work_ids:
        return {
            "metric": metric,
            "applicable": False,
            "applicable_work_count": 0,
            "baseline": None,
            "challenger": None,
            "difference": None,
            "ci_low": None,
            "ci_high": None,
        }
    differences = [
        float(challenger_work[work][metric]) - float(baseline_work[work][metric])
        for work in work_ids
    ]
    samples: list[float] = []
    for replicate in range(replicates):
        total = 0.0
        for position in range(len(work_ids)):
            digest = hashlib.sha256(
                f"mf0-work-bootstrap/v1\0{seed}\0{replicate}\0{position}".encode()
            ).digest()
            total += differences[int.from_bytes(digest[:8], "big") % len(work_ids)]
        samples.append(total / len(work_ids))
    samples.sort()
    return {
        "metric": metric,
        "applicable": True,
        "applicable_work_count": len(work_ids),
        "baseline": _mean(float(baseline_work[work][metric]) for work in work_ids),
        "challenger": _mean(float(challenger_work[work][metric]) for work in work_ids),
        "difference": _mean(differences),
        "ci_low": _nearest_percentile(samples, 0.025),
        "ci_high": _nearest_percentile(samples, 0.975),
    }


def _score(
    *,
    gate: dict[str, Any],
    metrics: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    bootstrap = gate["paired_bootstrap"]
    return {
        metric: _bootstrap_comparison(
            metrics[BASELINE],
            metrics[CHALLENGER],
            metric,
            seed=int(bootstrap["seed"]),
            replicates=int(bootstrap["replicates"]),
        )
        for metric in (
            "raw_work_macro_atom_f1",
            "schema_valid_rate",
            "subject_accuracy",
            "not_found_quote_rate",
            "critical_atom_recall",
        )
    }


def _seed_for(study_id: str, gate_seed: int) -> int:
    return (
        int.from_bytes(
            hashlib.sha256(f"mf0-blind-plan/v1\0{gate_seed}\0{study_id}".encode()).digest()[:8],
            "big",
        )
        & 0x7FFFFFFFFFFFFFFF
    )


def _deterministic_order(values: Iterable[str], seed: int, scope: str) -> list[str]:
    return sorted(
        values,
        key=lambda value: hashlib.sha256(f"{seed}\0{scope}\0{value}".encode()).digest(),
    )


def _blind_plan(
    selection: dict[str, Any], study_id: str, gate_seed: int
) -> tuple[int, list[dict[str, Any]]]:
    chunks = selection["chunks"]
    by_work: dict[str, list[str]] = defaultdict(list)
    for chunk in chunks:
        by_work[str(chunk["work_id"])].append(str(chunk["chunk_id"]))
    if len(by_work) < 5 or len(chunks) < PRIMARY_COUNT:
        raise EvaluationError("blind_plan_coverage_invalid", "匿名评测至少需要5部作品和100个 chunk")
    seed = _seed_for(study_id, gate_seed)
    work_ids = _deterministic_order(by_work, seed, "works")
    queues = {
        work_id: _deterministic_order(by_work[work_id], seed, f"chunks:{work_id}")
        for work_id in work_ids
    }
    selected: list[tuple[str, str]] = []
    position = 0
    while len(selected) < PRIMARY_COUNT:
        work_id = work_ids[position % len(work_ids)]
        if queues[work_id]:
            selected.append((work_id, queues[work_id].pop(0)))
        elif not any(queues.values()):
            break
        position += 1
    if len(selected) != PRIMARY_COUNT:
        raise EvaluationError("blind_plan_coverage_invalid", "匿名评测无法选择100个互异 chunk")

    selected_by_work: dict[str, list[str]] = defaultdict(list)
    for work_id, chunk_id in selected:
        selected_by_work[work_id].append(chunk_id)
    extra_baseline = True
    mapping_by_chunk: dict[str, str] = {}
    for work_id in work_ids:
        work_chunks = selected_by_work[work_id]
        count = len(work_chunks)
        baseline_count = count // 2
        if count % 2:
            baseline_count += int(extra_baseline)
            extra_baseline = not extra_baseline
        ordered = _deterministic_order(work_chunks, seed, f"mapping:{work_id}")
        for index, chunk_id in enumerate(ordered):
            mapping_by_chunk[chunk_id] = BASELINE if index < baseline_count else CHALLENGER
    if Counter(mapping_by_chunk.values()) != Counter({BASELINE: 50, CHALLENGER: 50}):
        raise EvaluationError("blind_randomization_invalid", "匿名评测 A/B 位置未达到平衡")

    primaries: list[dict[str, Any]] = []
    for ordinal, (work_id, chunk_id) in enumerate(selected):
        a_candidate = mapping_by_chunk[chunk_id]
        primaries.append(
            {
                "id": f"blind-{uuid.uuid4().hex}",
                "ordinal": ordinal,
                "work_id": work_id,
                "chunk_id": chunk_id,
                "is_control": 0,
                "control_of_item_id": None,
                "a_candidate_id": a_candidate,
                "b_candidate_id": CHALLENGER if a_candidate == BASELINE else BASELINE,
            }
        )
    baseline_a = [item for item in primaries if item["a_candidate_id"] == BASELINE][:5]
    challenger_a = [item for item in primaries if item["a_candidate_id"] == CHALLENGER][:5]
    controls: list[dict[str, Any]] = []
    control_sources = _deterministic_order(
        [item["id"] for item in baseline_a + challenger_a], seed, "controls"
    )
    primary_by_id = {item["id"]: item for item in primaries}
    for offset, source_id in enumerate(control_sources):
        source = primary_by_id[source_id]
        controls.append(
            {
                "id": f"blind-{uuid.uuid4().hex}",
                "ordinal": PRIMARY_COUNT + offset,
                "work_id": source["work_id"],
                "chunk_id": source["chunk_id"],
                "is_control": 1,
                "control_of_item_id": source["id"],
                "a_candidate_id": source["b_candidate_id"],
                "b_candidate_id": source["a_candidate_id"],
            }
        )
    if len(controls) != CONTROL_COUNT:
        raise EvaluationError("blind_control_invalid", "匿名评测重复控制样本数量无效")
    return seed, primaries + controls


def _score_receipt(
    *,
    study_id: str,
    pair: sqlite3.Row,
    runs: dict[str, sqlite3.Row],
    gate: dict[str, Any],
    metrics: dict[str, dict[str, Any]],
    post_validation_metrics: dict[str, dict[str, Any]],
    comparisons: dict[str, dict[str, Any]],
    created_at: str,
) -> dict[str, Any]:
    return _rooted(
        {
            "schema": SCORE_SCHEMA,
            "state": "frozen",
            "study_id": study_id,
            "pair_id": pair["id"],
            "language": "zh-CN",
            "capability": "book_atom_extraction",
            "selection_generation_id": pair["selection_generation_id"],
            "selection_root_sha256": pair["selection_root_sha256"],
            "gold_generation_id": pair["gold_generation_id"],
            "gold_root_sha256": pair["gold_root_sha256"],
            "runtime_manifest_sha256": pair["runtime_manifest_sha256"],
            "selection_gate_sha256": pair["selection_gate_sha256"],
            "gate": gate,
            "outputs": {
                candidate: {
                    "output_manifest_sha256": runs[candidate]["output_manifest_sha256"],
                    "output_root_sha256": runs[candidate]["output_root_sha256"],
                }
                for candidate in CANDIDATES
            },
            "metrics": metrics,
            "post_validation_metrics": post_validation_metrics,
            "comparisons": comparisons,
            "bootstrap_algorithm": "mf0-work-bootstrap/v1-sha256-modulo-nearest-rank",
            "created_at": created_at,
            "root_algorithm": "sha256(model-factory-evaluation-canonical-json/v1)",
        }
    )


def create_selection_study(
    connection: sqlite3.Connection,
    *,
    data_home: Path,
    selection_output_root: Path,
    gold_root: Path,
    pair_id: str,
    confirmation: str,
) -> dict[str, Any]:
    if confirmation != CREATE_CONFIRMATION:
        raise EvaluationError(
            "selection_study_confirmation_required",
            "必须明确确认创建匿名基础模型评测",
            status_code=409,
        )
    existing = connection.execute(
        "SELECT * FROM mf0_model_selection_study ORDER BY created_at, id LIMIT 1"
    ).fetchone()
    if existing is not None:
        if existing["pair_id"] != pair_id:
            raise EvaluationError(
                "base_model_challenge_already_consumed",
                "MF-0 基础模型挑战已由另一 paired run 消耗",
                status_code=409,
            )
        return get_selection_study(connection, data_home=data_home, study_id=str(existing["id"]))

    pair, runs = _pair_rows(connection, pair_id)
    contexts = {
        candidate: _read_run_bundle(data_home, pair, runs[candidate]) for candidate in CANDIDATES
    }
    baseline_context = contexts[BASELINE]
    challenger_context = contexts[CHALLENGER]
    if (
        baseline_context["selection"] != challenger_context["selection"]
        or baseline_context["gate_raw"] != challenger_context["gate_raw"]
    ):
        raise EvaluationError("selection_pair_contract_mismatch", "两候选冻结的选型契约不一致")
    inputs = baseline_context["inputs"]
    outputs = {
        candidate: _read_output_bundle(data_home, pair, runs[candidate]) for candidate in CANDIDATES
    }
    if any(set(output) != set(inputs) for output in outputs.values()):
        raise EvaluationError("selection_output_coverage_invalid", "两候选输出与选型输入集合不一致")
    gold = _read_gold(
        connection,
        pair=pair,
        selection_output_root=selection_output_root,
        gold_root=gold_root,
    )
    if set(gold) != set(inputs):
        raise EvaluationError("gold_coverage_invalid", "冻结 Gold 与选型输入集合不一致")

    metrics: dict[str, dict[str, Any]] = {}
    post_validation_metrics: dict[str, dict[str, Any]] = {}
    for candidate in CANDIDATES:
        metrics[candidate], _parsed = _compute_candidate_metrics(
            candidate_id=candidate,
            outputs=outputs[candidate],
            inputs=inputs,
            gold=gold,
        )
        post_validation_metrics[candidate], _post_parsed = _compute_candidate_metrics(
            candidate_id=candidate,
            outputs=outputs[candidate],
            inputs=inputs,
            gold=gold,
            view="post_validation",
        )
    gate = baseline_context["gate"]
    comparisons = _score(gate=gate, metrics=metrics)
    study_id = f"mf0-study-{uuid.uuid4().hex}"
    created_at = _utc_now()
    seed, plan = _blind_plan(
        baseline_context["selection"], study_id, int(gate["paired_bootstrap"]["seed"])
    )
    receipt = _score_receipt(
        study_id=study_id,
        pair=pair,
        runs=runs,
        gate=gate,
        metrics=metrics,
        post_validation_metrics=post_validation_metrics,
        comparisons=comparisons,
        created_at=created_at,
    )
    receipt_raw = _evaluation_json(receipt) + b"\n"
    receipt_path = (
        data_home
        / "workspace"
        / "mf0"
        / "model-selection"
        / "studies"
        / study_id
        / "score-receipt.json"
    )
    receipt_sha256 = _write_nonreplace(receipt_path, receipt_raw)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """
            INSERT INTO mf0_model_selection_study(
                id, challenge_slot, pair_id, state, gate_policy_sha256,
                randomization_seed, primary_count, control_count,
                score_receipt_relpath, score_receipt_sha256, score_root_sha256,
                created_at
            ) VALUES (?, 1, ?, 'reviewing', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                study_id,
                pair_id,
                pair["selection_gate_sha256"],
                seed,
                PRIMARY_COUNT,
                CONTROL_COUNT,
                receipt_path.relative_to(data_home).as_posix(),
                receipt_sha256,
                receipt["root_sha256"],
                created_at,
            ),
        )
        connection.executemany(
            """
            INSERT INTO mf0_model_selection_blind_item(
                id, study_id, ordinal, work_id, chunk_id, is_control,
                control_of_item_id, a_candidate_id, b_candidate_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    item["id"],
                    study_id,
                    item["ordinal"],
                    item["work_id"],
                    item["chunk_id"],
                    item["is_control"],
                    item["control_of_item_id"],
                    item["a_candidate_id"],
                    item["b_candidate_id"],
                    created_at,
                )
                for item in plan
            ],
        )
        connection.commit()
    except BaseException:
        connection.rollback()
        try:
            receipt_path.unlink(missing_ok=True)
            receipt_path.parent.rmdir()
        except OSError:
            pass
        raise
    return get_selection_study(connection, data_home=data_home, study_id=study_id)


def _latest_decisions(connection: sqlite3.Connection, study_id: str) -> dict[str, sqlite3.Row]:
    rows = connection.execute(
        """
        SELECT decision.*
        FROM mf0_model_selection_blind_decision AS decision
        JOIN (
            SELECT blind_item_id, MAX(revision) AS revision
            FROM mf0_model_selection_blind_decision
            WHERE study_id = ?
            GROUP BY blind_item_id
        ) AS latest
          ON latest.blind_item_id = decision.blind_item_id
         AND latest.revision = decision.revision
        ORDER BY decision.blind_item_id
        """,
        (study_id,),
    ).fetchall()
    return {str(row["blind_item_id"]): row for row in rows}


def _read_rooted_artifact(
    data_home: Path,
    *,
    relpath: str,
    expected_sha256: str,
    expected_root: str,
    expected_schema: str,
) -> dict[str, Any]:
    path = _safe_child(data_home, relpath)
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise EvaluationError("evaluation_artifact_missing", "评测冻结产物缺失") from error
    payload = _json(raw, code="evaluation_artifact_invalid", message="评测冻结产物无效")
    without_root = {key: value for key, value in payload.items() if key != "root_sha256"}
    if (
        _sha256(raw) != expected_sha256
        or raw != _evaluation_json(payload) + b"\n"
        or payload.get("schema") != expected_schema
        or payload.get("root_sha256") != expected_root
        or _sha256(_evaluation_json(without_root)) != expected_root
    ):
        raise EvaluationError("evaluation_artifact_identity_mismatch", "评测冻结产物身份无效")
    return payload


def _summary(connection: sqlite3.Connection, data_home: Path, row: sqlite3.Row) -> dict[str, Any]:
    decisions = _latest_decisions(connection, str(row["id"]))
    items = connection.execute(
        """
        SELECT id, ordinal, is_control, work_id
        FROM mf0_model_selection_blind_item
        WHERE study_id = ? ORDER BY ordinal
        """,
        (row["id"],),
    ).fetchall()
    primary_decided = sum(not item["is_control"] and item["id"] in decisions for item in items)
    control_decided = sum(bool(item["is_control"]) and item["id"] in decisions for item in items)
    next_pending = next(
        (int(item["ordinal"]) for item in items if item["id"] not in decisions), None
    )
    result: dict[str, Any] = {
        "schema": STUDY_SCHEMA,
        "id": row["id"],
        "pair_id": row["pair_id"],
        "state": row["state"],
        "score_ready": True,
        "score_receipt_sha256": row["score_receipt_sha256"],
        "primary_required": row["primary_count"],
        "primary_decided": primary_decided,
        "control_required": row["control_count"],
        "control_decided": control_decided,
        "total_items": len(items),
        "total_decided": len(decisions),
        "next_pending_ordinal": next_pending,
        "can_finalize": len(decisions) == len(items)
        and row["state"] in {"reviewing", "finalizing"},
        "created_at": row["created_at"],
        "finalized_at": row["finalized_at"],
        "report": None,
    }
    if row["state"] == "finalized":
        result["report"] = _read_rooted_artifact(
            data_home,
            relpath=str(row["report_relpath"]),
            expected_sha256=str(row["report_sha256"]),
            expected_root=str(row["report_root_sha256"]),
            expected_schema=REPORT_SCHEMA,
        )
    return result


def get_selection_study(
    connection: sqlite3.Connection, *, data_home: Path, study_id: str
) -> dict[str, Any]:
    return _summary(connection, data_home, _study_row(connection, study_id))


def get_finalized_selected_base(
    connection: sqlite3.Connection, *, data_home: Path
) -> dict[str, Any] | None:
    """Return the single verified MF-0 selection for downstream training preparation."""

    row = connection.execute(
        "SELECT * FROM mf0_model_selection_study WHERE challenge_slot = 1"
    ).fetchone()
    if row is None or row["state"] != "finalized":
        return None
    report = _read_rooted_artifact(
        data_home,
        relpath=str(row["report_relpath"]),
        expected_sha256=str(row["report_sha256"]),
        expected_root=str(row["report_root_sha256"]),
        expected_schema=REPORT_SCHEMA,
    )
    selected = str(row["selected_candidate_id"])
    if (
        report.get("selected_candidate_id") != selected
        or bool(report.get("qwen3_replaces_baseline"))
        != bool(row["qwen3_replaces_baseline"])
    ):
        raise EvaluationError(
            "base_model_selection_identity_mismatch",
            "基础模型选择报告与数据库锚点不一致",
        )
    pair, runs = _pair_rows(connection, str(row["pair_id"]))
    context = _read_run_bundle(data_home, pair, runs[selected])
    locked_candidate = context["locked_candidate"]
    return {
        "study_id": row["id"],
        "pair_id": pair["id"],
        "candidate_id": selected,
        "repository": locked_candidate["repository"],
        "revision": locked_candidate["revision"],
        "report_sha256": row["report_sha256"],
        "report_root_sha256": row["report_root_sha256"],
    }


def list_selection_studies(
    connection: sqlite3.Connection, *, data_home: Path
) -> list[dict[str, Any]]:
    return [
        _summary(connection, data_home, row)
        for row in connection.execute(
            "SELECT * FROM mf0_model_selection_study ORDER BY created_at DESC, id DESC"
        ).fetchall()
    ]


def get_blind_item(
    connection: sqlite3.Connection,
    *,
    data_home: Path,
    study_id: str,
    ordinal: int,
) -> dict[str, Any]:
    study = _study_row(connection, study_id)
    item = connection.execute(
        "SELECT * FROM mf0_model_selection_blind_item WHERE study_id = ? AND ordinal = ?",
        (study_id, ordinal),
    ).fetchone()
    if item is None:
        raise EvaluationError("blind_item_not_found", "匿名评测条目不存在", status_code=404)
    pair, runs = _pair_rows(connection, str(study["pair_id"]))
    contexts = {
        candidate: _read_run_bundle(data_home, pair, runs[candidate]) for candidate in CANDIDATES
    }
    inputs = contexts[BASELINE]["inputs"]
    outputs = {
        candidate: _read_output_bundle(data_home, pair, runs[candidate]) for candidate in CANDIDATES
    }
    chunk_id = str(item["chunk_id"])
    input_payload = inputs[chunk_id]
    views = {
        candidate: parse_and_bind_response(outputs[candidate][chunk_id], input_payload)
        for candidate in CANDIDATES
    }
    decisions = _latest_decisions(connection, study_id)
    decision = decisions.get(str(item["id"]))

    return {
        "schema": "model-factory-mf0-blind-item/v1",
        "study_id": study_id,
        "id": item["id"],
        "ordinal": item["ordinal"],
        "total_items": int(study["primary_count"]) + int(study["control_count"]),
        "source": {
            "work_id": input_payload["work_id"],
            "chunk_id": input_payload["chunk_id"],
            "paragraphs": input_payload["paragraphs"],
        },
        "a": _blind_view(views[str(item["a_candidate_id"])]),
        "b": _blind_view(views[str(item["b_candidate_id"])]),
        "decision": (
            {
                "revision": decision["revision"],
                "choices": json.loads(str(decision["choices_json"])),
                "reviewer_ref": decision["reviewer_ref"],
            }
            if decision is not None
            else None
        ),
        "blind": True,
    }


def save_blind_decision(
    connection: sqlite3.Connection,
    *,
    data_home: Path,
    study_id: str,
    item_id: str,
    choices: dict[str, str],
    reviewer_ref: str,
) -> dict[str, Any]:
    study = _study_row(connection, study_id)
    if study["state"] != "reviewing":
        raise EvaluationError("blind_review_frozen", "匿名评测已经冻结", status_code=409)
    reviewer_ref = reviewer_ref.strip()
    if not reviewer_ref:
        raise EvaluationError("blind_reviewer_required", "必须填写本地审核者标识")
    if set(choices) != set(DIMENSIONS) or any(value not in CHOICES for value in choices.values()):
        raise EvaluationError("blind_choices_invalid", "必须完成全部匿名评测维度")
    item = connection.execute(
        "SELECT id FROM mf0_model_selection_blind_item WHERE id = ? AND study_id = ?",
        (item_id, study_id),
    ).fetchone()
    if item is None:
        raise EvaluationError("blind_item_not_found", "匿名评测条目不存在", status_code=404)
    encoded = canonical_json(choices).decode("utf-8")
    current = connection.execute(
        """
        SELECT * FROM mf0_model_selection_blind_decision
        WHERE blind_item_id = ? ORDER BY revision DESC LIMIT 1
        """,
        (item_id,),
    ).fetchone()
    if (
        current is not None
        and current["choices_json"] == encoded
        and current["reviewer_ref"] == reviewer_ref
    ):
        return get_selection_study(connection, data_home=data_home, study_id=study_id)
    revision = 1 if current is None else int(current["revision"]) + 1
    connection.execute(
        """
        INSERT INTO mf0_model_selection_blind_decision(
            id, study_id, blind_item_id, revision, choices_json, reviewer_ref
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (f"blind-decision-{uuid.uuid4().hex}", study_id, item_id, revision, encoded, reviewer_ref),
    )
    connection.commit()
    return get_selection_study(connection, data_home=data_home, study_id=study_id)


def _choice_candidate(item: sqlite3.Row, choice: str) -> str | None:
    if choice == "tie":
        return None
    return str(item["a_candidate_id"] if choice == "a" else item["b_candidate_id"])


def _blind_metrics(
    *,
    items: list[sqlite3.Row],
    decisions: dict[str, sqlite3.Row],
    gate: dict[str, Any],
) -> dict[str, Any]:
    per_work_counts: dict[str, Counter[str]] = defaultdict(Counter)
    dimension_counts: dict[str, Counter[str]] = {dimension: Counter() for dimension in DIMENSIONS}
    item_by_id = {str(item["id"]): item for item in items}
    primary = [item for item in items if not item["is_control"]]
    controls = [item for item in items if item["is_control"]]
    for item in primary:
        choices = json.loads(str(decisions[str(item["id"])]["choices_json"]))
        for dimension in DIMENSIONS:
            candidate = _choice_candidate(item, choices[dimension])
            dimension_counts[dimension][candidate or "tie"] += 1
        winner = _choice_candidate(item, choices["overall"])
        per_work_counts[str(item["work_id"])][winner or "tie"] += 1
    per_work: dict[str, dict[str, Any]] = {}
    for work_id, counts in sorted(per_work_counts.items()):
        total = sum(counts.values())
        per_work[work_id] = {
            "qwen25_wins": counts[BASELINE],
            "qwen3_wins": counts[CHALLENGER],
            "ties": counts["tie"],
            "count": total,
            "blind_net_win_rate": (counts[CHALLENGER] - counts[BASELINE]) / total,
        }
    baseline_shape = {"per_work": {work: {"blind_net_win_rate": 0.0} for work in per_work}}
    challenger_shape = {
        "per_work": {
            work: {"blind_net_win_rate": values["blind_net_win_rate"]}
            for work, values in per_work.items()
        }
    }
    comparison = _bootstrap_comparison(
        baseline_shape,
        challenger_shape,
        "blind_net_win_rate",
        seed=int(gate["paired_bootstrap"]["seed"]),
        replicates=int(gate["paired_bootstrap"]["replicates"]),
    )
    consistent = 0
    for control in controls:
        source = item_by_id[str(control["control_of_item_id"])]
        control_choice = json.loads(str(decisions[str(control["id"])]["choices_json"]))["overall"]
        source_choice = json.loads(str(decisions[str(source["id"])]["choices_json"]))["overall"]
        consistent += int(
            _choice_candidate(control, control_choice) == _choice_candidate(source, source_choice)
        )
    return {
        "primary_count": len(primary),
        "control_count": len(controls),
        "work_count": len(per_work),
        "per_work": per_work,
        "comparison": comparison,
        "dimension_counts": {
            dimension: {
                "qwen25_wins": counts[BASELINE],
                "qwen3_wins": counts[CHALLENGER],
                "ties": counts["tie"],
            }
            for dimension, counts in dimension_counts.items()
        },
        "repeat_control_consistency": consistent / len(controls) if controls else None,
    }


def _compare(value: float | int | None, operator: str, threshold: float | int) -> bool:
    if value is None:
        return False
    if operator == ">":
        return value > threshold
    if operator == ">=":
        return value >= threshold
    if operator == "<=":
        return value <= threshold
    raise EvaluationError("selection_gate_invalid", "基础模型选型门比较符无效")


def _gate_results(
    *,
    gate: dict[str, Any],
    comparisons: dict[str, dict[str, Any]],
    blind: dict[str, Any],
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for ordinal, rule in enumerate(gate["replacement_gates"]):
        metric = rule["metric"]
        bound = rule["bound"]
        source = blind["comparison"] if metric == "blind_net_win_rate" else comparisons[metric]
        value = (
            blind["primary_count"]
            if bound == "count"
            else source.get("difference" if bound == "point" else bound)
        )
        applicable = bool(source.get("applicable")) and value is not None
        passed = applicable and _compare(value, rule["operator"], rule["value"])
        results.append(
            {
                "ordinal": ordinal,
                "metric": metric,
                "bound": bound,
                "operator": rule["operator"],
                "threshold": rule["value"],
                "value": value,
                "applicable": applicable,
                "passed": passed,
            }
        )
    return results


def finalize_selection_study(
    connection: sqlite3.Connection,
    *,
    data_home: Path,
    study_id: str,
    reviewer_ref: str,
    confirmation: str,
) -> dict[str, Any]:
    if confirmation != FINALIZE_CONFIRMATION:
        raise EvaluationError(
            "selection_finalize_confirmation_required",
            "必须明确确认冻结、揭盲并生成唯一基础模型选择",
            status_code=409,
        )
    reviewer_ref = reviewer_ref.strip()
    if not reviewer_ref:
        raise EvaluationError("blind_reviewer_required", "必须填写本地审核者标识")
    study = _study_row(connection, study_id)
    if study["state"] == "finalized":
        return get_selection_study(connection, data_home=data_home, study_id=study_id)
    items = connection.execute(
        "SELECT * FROM mf0_model_selection_blind_item WHERE study_id = ? ORDER BY ordinal",
        (study_id,),
    ).fetchall()
    decisions = _latest_decisions(connection, study_id)
    if len(decisions) != len(items):
        raise EvaluationError(
            "blind_review_incomplete",
            "必须完成全部匿名判断和重复控制样本后才能揭盲",
            status_code=409,
            details={"completed": len(decisions), "required": len(items)},
        )
    if any(str(decision["reviewer_ref"]) != reviewer_ref for decision in decisions.values()):
        raise EvaluationError(
            "blind_reviewer_mismatch", "冻结审核者必须与全部当前判断一致", status_code=409
        )
    primary_works = {str(item["work_id"]) for item in items if not item["is_control"]}
    if sum(not item["is_control"] for item in items) < PRIMARY_COUNT or len(primary_works) < 5:
        raise EvaluationError("blind_review_coverage_invalid", "匿名判断数量或作品覆盖不足")
    if study["state"] == "reviewing":
        freeze_started_at = _utc_now()
        cursor = connection.execute(
            """
            UPDATE mf0_model_selection_study
            SET state = 'finalizing', reviewer_ref = ?, freeze_started_at = ?
            WHERE id = ? AND state = 'reviewing'
            """,
            (reviewer_ref, freeze_started_at, study_id),
        )
        if cursor.rowcount != 1:
            raise EvaluationError("selection_study_state_conflict", "匿名评测冻结状态冲突")
        connection.commit()
        study = _study_row(connection, study_id)
    elif study["reviewer_ref"] != reviewer_ref:
        raise EvaluationError("blind_reviewer_mismatch", "冻结审核者标识不一致", status_code=409)

    score = _read_rooted_artifact(
        data_home,
        relpath=str(study["score_receipt_relpath"]),
        expected_sha256=str(study["score_receipt_sha256"]),
        expected_root=str(study["score_root_sha256"]),
        expected_schema=SCORE_SCHEMA,
    )
    gate = score["gate"]
    _validate_gate(gate)
    blind = _blind_metrics(items=items, decisions=decisions, gate=gate)
    gates = _gate_results(gate=gate, comparisons=score["comparisons"], blind=blind)
    qwen3_replaces = all(result["passed"] for result in gates)
    selected = CHALLENGER if qwen3_replaces else BASELINE
    freeze_started_at = str(study["freeze_started_at"])
    blind_without_root = {
        "schema": BLIND_SCHEMA,
        "state": "frozen",
        "study_id": study_id,
        "pair_id": study["pair_id"],
        "reviewer_ref": reviewer_ref,
        "randomization_seed": study["randomization_seed"],
        "items": [
            {
                "id": item["id"],
                "ordinal": item["ordinal"],
                "work_id": item["work_id"],
                "chunk_id": item["chunk_id"],
                "is_control": bool(item["is_control"]),
                "control_of_item_id": item["control_of_item_id"],
                "a_candidate_id": item["a_candidate_id"],
                "b_candidate_id": item["b_candidate_id"],
                "decision": {
                    "id": decisions[str(item["id"])]["id"],
                    "revision": decisions[str(item["id"])]["revision"],
                    "choices": json.loads(str(decisions[str(item["id"])]["choices_json"])),
                },
            }
            for item in items
        ],
        "metrics": blind,
        "frozen_at": freeze_started_at,
        "root_algorithm": "sha256(model-factory-evaluation-canonical-json/v1)",
    }
    blind_receipt = _rooted(blind_without_root)
    blind_raw = _evaluation_json(blind_receipt) + b"\n"
    study_dir = data_home / "workspace" / "mf0" / "model-selection" / "studies" / study_id
    blind_path = study_dir / "blind-receipt.json"
    blind_sha256 = _write_nonreplace(blind_path, blind_raw)
    report_without_root = {
        "schema": REPORT_SCHEMA,
        "state": "finalized",
        "study_id": study_id,
        "pair_id": study["pair_id"],
        "language": "zh-CN",
        "capability": "book_atom_extraction",
        "baseline_candidate_id": BASELINE,
        "challenger_candidate_id": CHALLENGER,
        "selected_candidate_id": selected,
        "qwen3_replaces_baseline": qwen3_replaces,
        "decision_reason": (
            "all_preregistered_replacement_gates_passed"
            if qwen3_replaces
            else "fallback_gate_failed_or_insufficient"
        ),
        "score_receipt_sha256": study["score_receipt_sha256"],
        "score_root_sha256": study["score_root_sha256"],
        "blind_receipt_sha256": blind_sha256,
        "blind_root_sha256": blind_receipt["root_sha256"],
        "candidate_metrics": score["metrics"],
        "post_validation_candidate_metrics": score["post_validation_metrics"],
        "comparisons": score["comparisons"],
        "blind_metrics": blind,
        "gate_results": gates,
        "caveat": (
            "该结论只完成 MF-0 基础模型一次性选型；尚未完成 QLoRA、resume、"
            "merge、GGUF 或最终 recommended 模型。"
        ),
        "finalized_at": freeze_started_at,
        "root_algorithm": "sha256(model-factory-evaluation-canonical-json/v1)",
    }
    report = _rooted(report_without_root)
    report_raw = _evaluation_json(report) + b"\n"
    report_path = study_dir / "selection-report.json"
    report_sha256 = _write_nonreplace(report_path, report_raw)
    finalized_at = _utc_now()
    cursor = connection.execute(
        """
        UPDATE mf0_model_selection_study
        SET state = 'finalized',
            blind_receipt_relpath = ?, blind_receipt_sha256 = ?,
            report_relpath = ?, report_sha256 = ?, report_root_sha256 = ?,
            selected_candidate_id = ?, qwen3_replaces_baseline = ?, finalized_at = ?
        WHERE id = ? AND state = 'finalizing'
        """,
        (
            blind_path.relative_to(data_home).as_posix(),
            blind_sha256,
            report_path.relative_to(data_home).as_posix(),
            report_sha256,
            report["root_sha256"],
            selected,
            int(qwen3_replaces),
            finalized_at,
            study_id,
        ),
    )
    if cursor.rowcount != 1:
        connection.rollback()
        raise EvaluationError("selection_study_state_conflict", "匿名评测终态写入冲突")
    connection.commit()
    return get_selection_study(connection, data_home=data_home, study_id=study_id)
