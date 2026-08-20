from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from model_factory.autodl.profiles import AutoDLError, get_profile
from model_factory.autodl.remote_tasks import current_toolchain_lock_sha256
from model_factory.mf0.contracts import (
    TRAINING_DATASET_SCHEMA,
    TRAINING_DATASET_SPLIT_ROOT_SCHEMA,
    load_toolchain_lock,
)
from model_factory.mf0.evaluation_service import EvaluationError, get_finalized_selected_base
from model_factory.mf0.selection import canonical_json, filesystem_path


TRAINING_EXPERIMENT_SCHEMA = "model-factory-mf0-training-experiment/v1"
AUTHORITATIVE_DATASET_IMPORT_CONFIRMATION = "import-authoritative-mf2-training-dataset"
EXPERIMENT_CREATE_CONFIRMATION = "create-training-experiment"
EXPERIMENT_FREEZE_CONFIRMATION = "freeze-training-experiment"
TRAIN_DATASET_NAME = "mf0_book_atom_train"
VALIDATION_DATASET_NAME = "mf0_book_atom_validation"
TRAINING_TEMPLATE_CATALOG_SCHEMA = "model-factory-mf5-training-template-catalog/v1"
TRAINING_ESTIMATE_SCHEMA = "model-factory-mf5-training-estimate/v1"


def _template_spec(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "engine": "llama_factory",
        "finetuning_type": "lora",
        "quantization_bit": 4,
        "template": "qwen",
        "cutoff_len": 2048,
        "learning_rate": "0.0001",
        "num_train_epochs": 2,
        "per_device_train_batch_size": 1,
        "gradient_accumulation_steps": 8,
        "seed": 20260813,
        "lora_rank": 16,
        "lora_alpha": 32,
        "lora_dropout": "0.05",
        "target_modules": ["q_proj", "v_proj"],
        "warmup_ratio": "0.03",
        "logging_steps": 5,
        "save_steps": 100,
        "save_total_limit": 3,
        "bf16": True,
        "fp16": False,
        "gradient_checkpointing": True,
        "world_size": 1,
        "deepspeed": "none",
    }
    value.update(overrides)
    return value


TRAINING_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "id": "quick_validation",
        "label": "快速验证",
        "description": "最短可用训练，用于先验证 Dataset、配置和 checkpoint 链。",
        "spec": _template_spec(
            cutoff_len=1024,
            num_train_epochs=1,
            gradient_accumulation_steps=4,
            lora_rank=8,
            lora_alpha=16,
            save_steps=25,
            save_total_limit=2,
        ),
    },
    {
        "id": "general",
        "label": "通用",
        "description": "中文小说原子提取的默认平衡配置。",
        "spec": _template_spec(),
    },
    {
        "id": "high_quality_slow",
        "label": "高质量慢速",
        "description": "增加 epoch、LoRA 容量和有效 batch，换取更长训练时间。",
        "spec": _template_spec(
            learning_rate="0.00005",
            num_train_epochs=4,
            gradient_accumulation_steps=16,
            lora_rank=32,
            lora_alpha=64,
            target_modules=["k_proj", "o_proj", "q_proj", "v_proj"],
            save_steps=50,
            save_total_limit=5,
        ),
    },
    {
        "id": "low_vram",
        "label": "低显存",
        "description": "缩短上下文与 LoRA 容量，保留 4-bit 和显式精度，不静默降级。",
        "spec": _template_spec(
            cutoff_len=1024,
            gradient_accumulation_steps=16,
            lora_rank=8,
            lora_alpha=16,
            save_steps=50,
        ),
    },
    {
        "id": "long_context",
        "label": "长上下文",
        "description": "显式 4096 上下文；需要更高显存与磁盘余量。",
        "spec": _template_spec(
            cutoff_len=4096,
            gradient_accumulation_steps=16,
            learning_rate="0.00005",
            save_steps=50,
        ),
    },
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in "0123456789abcdef" for char in value)
    )


def _object(value: object, code: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AutoDLError(code, "expected JSON object")
    return value


def _safe_rel(value: object, code: str) -> PurePosixPath:
    if not isinstance(value, str) or not value:
        raise AutoDLError(code, "path must be non-empty and relative")
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts):
        raise AutoDLError(code, "path must be a safe relative path")
    return path


def _safe_child(root: Path, value: object, code: str) -> Path:
    pure = _safe_rel(value, code)
    resolved_root = root.resolve()
    path = resolved_root.joinpath(*pure.parts).resolve()
    if path != resolved_root and resolved_root not in path.parents:
        raise AutoDLError(code, "path escapes its root")
    return path


def _relpath(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _line(value: dict[str, Any]) -> bytes:
    return canonical_json(value) + b"\n"


def _read_object(path: Path, code: str) -> tuple[dict[str, Any], bytes]:
    try:
        raw = filesystem_path(path).read_bytes()
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise AutoDLError(code, "invalid JSON asset") from error
    return _object(value, code), raw


def _write_nonreplace(path: Path, data: bytes) -> str:
    target = filesystem_path(path)
    parent = filesystem_path(path.parent)
    parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if target.read_bytes() != data:
            raise AutoDLError(
                "training_artifact_conflict", "immutable asset content conflict", status_code=409
            )
        return _sha256(data)
    with target.open("xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return _sha256(data)


def _parse_jsonl(raw: bytes, relpath: str) -> list[dict[str, Any]]:
    if not raw or not raw.endswith(b"\n") or b"\r" in raw:
        raise AutoDLError("training_dataset_jsonl_noncanonical", f"bad JSONL: {relpath}")
    records: list[dict[str, Any]] = []
    for line in raw.splitlines(keepends=True):
        if line == b"\n" or not line.endswith(b"\n"):
            raise AutoDLError("training_dataset_jsonl_noncanonical", f"bad JSONL: {relpath}")
        try:
            value = json.loads(line[:-1].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise AutoDLError("training_dataset_jsonl_invalid", f"bad JSONL: {relpath}") from error
        if not isinstance(value, dict) or canonical_json(value) != line[:-1]:
            raise AutoDLError("training_dataset_jsonl_noncanonical", f"bad JSONL: {relpath}")
        sample_id = value.get("sample_id")
        messages = value.get("messages")
        if not isinstance(sample_id, str) or not sample_id:
            raise AutoDLError("training_dataset_sample_invalid", f"missing sample_id: {relpath}")
        if not isinstance(messages, list) or not messages:
            raise AutoDLError("training_dataset_sample_invalid", f"missing messages: {relpath}")
        records.append(value)
    return records


def _manifest_without_root(manifest: dict[str, Any]) -> dict[str, Any]:
    value = {key: item for key, item in manifest.items() if key != "root_sha256"}
    members = value.get("members")
    files = value.get("files")
    if not isinstance(members, list) or not isinstance(files, list):
        raise AutoDLError("training_dataset_manifest_invalid", "members and files are required")
    value["members"] = sorted(members, key=lambda item: str(item.get("sample_id", "")))
    value["files"] = sorted(files, key=lambda item: str(item.get("path", "")))
    return value


def _split_root(members: list[dict[str, Any]]) -> str:
    payload = {
        "schema": TRAINING_DATASET_SPLIT_ROOT_SCHEMA,
        "members": [
            {
                "sample_id": member["sample_id"],
                "split": member["split"],
                "work_id": member["work_id"],
                "record_sha256": member["record_sha256"],
            }
            for member in sorted(members, key=lambda item: item["sample_id"])
        ],
    }
    return _sha256(canonical_json(payload))


def _validate_manifest(manifest_path: Path) -> dict[str, Any]:
    manifest, raw = _read_object(manifest_path, "training_dataset_manifest_invalid")
    if raw != _line(manifest):
        raise AutoDLError("training_dataset_manifest_noncanonical", "manifest is not canonical")
    if manifest.get("schema") != TRAINING_DATASET_SCHEMA or manifest.get("purpose") != "training":
        raise AutoDLError("training_dataset_scope_invalid", "only purpose=training is accepted")
    without_root = _manifest_without_root(manifest)
    root = manifest.get("root_sha256")
    if not _is_sha256(root) or _sha256(canonical_json(without_root)) != root:
        raise AutoDLError("training_dataset_root_mismatch", "manifest root mismatch")
    if (
        manifest.get("members") != without_root["members"]
        or manifest.get("files") != without_root["files"]
    ):
        raise AutoDLError(
            "training_dataset_order_invalid", "members/files are not canonically ordered"
        )
    candidates = manifest.get("members")
    if not isinstance(candidates, list) or not candidates:
        raise AutoDLError("training_dataset_members_invalid", "dataset has no members")
    sample_ids: set[str] = set()
    work_splits: dict[str, str] = {}
    file_entries = manifest.get("files")
    if not isinstance(file_entries, list) or not file_entries:
        raise AutoDLError("training_dataset_files_invalid", "dataset has no files")
    files: dict[str, dict[str, Any]] = {}
    records: dict[str, tuple[dict[str, Any], str]] = {}
    file_bodies: dict[str, bytes] = {}
    for candidate in file_entries:
        item = _object(candidate, "training_dataset_file_invalid")
        relpath = _safe_rel(item.get("path"), "training_dataset_file_path_invalid").as_posix()
        if relpath in files:
            raise AutoDLError("training_dataset_file_duplicate", "file path is duplicated")
        expected_hash, expected_size = item.get("sha256"), item.get("size")
        if (
            not _is_sha256(expected_hash)
            or not isinstance(expected_size, int)
            or expected_size <= 0
        ):
            raise AutoDLError("training_dataset_file_hash_invalid", "file hash or size is invalid")
        asset = _safe_child(manifest_path.parent, relpath, "training_dataset_file_path_invalid")
        try:
            body = asset.read_bytes()
        except OSError as error:
            raise AutoDLError(
                "training_dataset_file_missing", f"file missing: {relpath}"
            ) from error
        if len(body) != expected_size or _sha256(body) != expected_hash:
            raise AutoDLError("training_dataset_member_hash_mismatch", "member hash mismatch")
        role = item.get("role", "samples")
        if role not in {"samples", "provenance", "validation_report"}:
            raise AutoDLError("training_dataset_file_role_invalid", "file role is invalid")
        if role == "samples":
            for record in _parse_jsonl(body, relpath):
                sample_id = str(record["sample_id"])
                if sample_id in records:
                    raise AutoDLError(
                        "training_dataset_member_duplicate", "sample_id is duplicated"
                    )
                records[sample_id] = (record, relpath)
        files[relpath] = item
        file_bodies[relpath] = body
    members: list[dict[str, Any]] = []
    for ordinal, candidate in enumerate(candidates):
        member = _object(candidate, "training_dataset_member_invalid")
        sample_id = member.get("sample_id")
        split = member.get("split")
        work_id = member.get("work_id")
        if not isinstance(sample_id, str) or not sample_id or sample_id in sample_ids:
            raise AutoDLError(
                "training_dataset_member_duplicate", "sample_id is missing or duplicated"
            )
        if split not in {"train", "validation"}:
            raise AutoDLError("training_dataset_split_invalid", "member split is invalid")
        if not isinstance(work_id, str) or not work_id:
            raise AutoDLError("training_dataset_work_overlap", "work_id is invalid")
        if work_id in work_splits and work_splits[work_id] != split:
            raise AutoDLError("training_dataset_work_overlap", "work is duplicated across splits")
        relpath = _safe_rel(
            member.get("relpath", member.get("path")), "training_dataset_member_path_invalid"
        ).as_posix()
        record_entry = records.get(sample_id)
        if relpath not in files or record_entry is None or record_entry[1] != relpath:
            raise AutoDLError(
                "training_dataset_member_missing", "member does not bind a staged record"
            )
        record = record_entry[0]
        record_hash = _sha256(canonical_json(record))
        if member.get("record_sha256") != record_hash:
            raise AutoDLError("training_dataset_member_hash_mismatch", "record hash mismatch")
        if (
            member.get("partition") == "model_selection"
            or member.get("training_eligibility") == "never"
        ):  # noqa: E501
            raise AutoDLError("training_dataset_scope_invalid", "never-train data is forbidden")
        members.append(
            {
                "ordinal": ordinal,
                "sample_id": sample_id,
                "work_id": work_id,
                "split": split,
                "source_relpath": relpath,
                "record": record,
                "record_sha256": record_hash,
            }
        )
        sample_ids.add(sample_id)
        work_splits[work_id] = split
    if sample_ids != set(records):
        raise AutoDLError("training_dataset_members_invalid", "manifest and JSONL samples differ")
    return {
        "manifest_raw": raw,
        "manifest_sha256": _sha256(raw),
        "root_sha256": root,
        "members": members,
        "files": [
            {"source_relpath": path, "raw": file_bodies[path], **files[path]}
            for path in sorted(files)
        ],
        "split_root_sha256": _split_root(members),
    }


def _materialize_training_dataset_snapshot(
    connection: sqlite3.Connection,
    data_home: Path,
    manifest_path: Path,
    confirmation: str,
    *,
    authoritative_dataset_id: str,
) -> dict[str, Any]:
    if confirmation != AUTHORITATIVE_DATASET_IMPORT_CONFIRMATION:
        raise AutoDLError(
            "training_dataset_confirmation_required",
            "authoritative MF-2 dataset import confirmation required",
            status_code=409,
        )
    authority = connection.execute(
        "SELECT id,manifest_relpath,manifest_sha256,root_sha256,state "
        "FROM mf_training_dataset WHERE id=?",
        (authoritative_dataset_id,),
    ).fetchone()
    if authority is None or authority["state"] != "frozen":
        raise AutoDLError(
            "training_dataset_authority_required",
            "dataset must be published and frozen by MF-2",
            status_code=409,
        )
    authority_manifest = data_home / "workspace" / Path(
        *_safe_rel(authority["manifest_relpath"], "training_dataset_authority_invalid").parts
    )
    if filesystem_path(authority_manifest) != filesystem_path(manifest_path):
        raise AutoDLError(
            "training_dataset_authority_mismatch",
            "manifest path does not match MF-2 authority",
            status_code=409,
        )
    checked = _validate_manifest(filesystem_path(manifest_path))
    manifest, _raw = _read_object(manifest_path, "training_dataset_manifest_invalid")
    if (
        manifest.get("dataset_id") != authoritative_dataset_id
        or checked["manifest_sha256"] != authority["manifest_sha256"]
        or checked["root_sha256"] != authority["root_sha256"]
    ):
        raise AutoDLError(
            "training_dataset_authority_mismatch",
            "MF-2 dataset authority does not match its manifest",
            status_code=409,
        )
    dataset_id = authoritative_dataset_id
    root = data_home / "workspace" / "mf0" / "training-datasets" / checked["root_sha256"]
    manifest_path = root / "manifest.json"
    manifest_sha256 = _write_nonreplace(manifest_path, checked["manifest_raw"])
    staged_files: dict[str, dict[str, Any]] = {}
    for item in checked["files"]:
        suffix = PurePosixPath(str(item["source_relpath"])).suffix or ".bin"
        asset_relpath = f"files/{item['sha256']}{suffix}"
        asset_path = root / asset_relpath
        asset_path.parent.mkdir(parents=True, exist_ok=True)
        actual = _write_nonreplace(asset_path, item["raw"])
        if actual != item["sha256"]:
            raise AutoDLError("training_dataset_snapshot_invalid", "snapshot member hash mismatch")
        staged_files[item["source_relpath"]] = {**item, "asset_relpath": asset_relpath}
    members = [
        {**member, "asset_relpath": staged_files[member["source_relpath"]]["asset_relpath"]}
        for member in checked["members"]
    ]
    # LLaMA-Factory receives split-specific message projections.  Validation is
    # never concatenated into the training file; full records and sidecars stay
    # immutable in the snapshot for provenance.
    engine_assets: dict[str, dict[str, str]] = {}
    for split in ("train", "validation"):
        split_members = sorted(
            (member for member in members if member["split"] == split),
            key=lambda item: item["sample_id"],
        )
        if not split_members:
            raise AutoDLError(
                "training_dataset_split_invalid", f"dataset has no {split} members"
            )
        raw = b"".join(
            _line({"messages": member["record"]["messages"]}) for member in split_members
        )
        relpath = f"engine/{split}.jsonl"
        engine_assets[split] = {
            "relpath": relpath,
            "sha256": _write_nonreplace(root / relpath, raw),
        }
    dataset_info = {
        TRAIN_DATASET_NAME: {
            "file_name": "train.jsonl",
            "formatting": "sharegpt",
            "columns": {"messages": "messages"},
            "tags": {"role_tag": "role", "content_tag": "content"},
        },
        VALIDATION_DATASET_NAME: {
            "file_name": "validation.jsonl",
            "formatting": "sharegpt",
            "columns": {"messages": "messages"},
            "tags": {"role_tag": "role", "content_tag": "content"},
        }
    }
    dataset_info_relpath = "engine/dataset_info.json"
    dataset_info_sha256 = _write_nonreplace(root / dataset_info_relpath, _line(dataset_info))
    snapshot = {
        "schema": TRAINING_DATASET_SCHEMA,
        "id": dataset_id,
        "purpose": "training",
        "manifest_sha256": checked["manifest_sha256"],
        "root_sha256": checked["root_sha256"],
        "split_root_sha256": checked["split_root_sha256"],
        "engine_jsonl_relpath": engine_assets["train"]["relpath"],
        "engine_jsonl_sha256": engine_assets["train"]["sha256"],
        "validation_jsonl_relpath": engine_assets["validation"]["relpath"],
        "validation_jsonl_sha256": engine_assets["validation"]["sha256"],
        "dataset_info_relpath": dataset_info_relpath,
        "dataset_info_sha256": dataset_info_sha256,
        "files": [
            {
                "source_relpath": item["source_relpath"],
                "asset_relpath": staged_files[item["source_relpath"]]["asset_relpath"],
                "sha256": item["sha256"],
                "size": item["size"],
                "role": item.get("role", "samples"),
            }
            for item in checked["files"]
        ],
        "members": [
            {
                key: member[key]
                for key in (
                    "ordinal",
                    "sample_id",
                    "work_id",
                    "split",
                    "source_relpath",
                    "asset_relpath",
                    "record_sha256",  # noqa: E501
                )
            }
            for member in members
        ],
    }
    snapshot_path = root / "snapshot.json"
    snapshot_sha256 = _write_nonreplace(snapshot_path, _line(snapshot))
    return {
        "id": dataset_id,
        "manifest_relpath": _relpath(manifest_path, data_home),
        "manifest_sha256": manifest_sha256,
        "root_sha256": checked["root_sha256"],
        "split_root_sha256": checked["split_root_sha256"],
        "engine_jsonl_relpath": _relpath(root / engine_assets["train"]["relpath"], data_home),
        "engine_jsonl_sha256": engine_assets["train"]["sha256"],
        "validation_jsonl_relpath": _relpath(
            root / engine_assets["validation"]["relpath"], data_home
        ),
        "validation_jsonl_sha256": engine_assets["validation"]["sha256"],
        "dataset_info_relpath": _relpath(root / dataset_info_relpath, data_home),
        "dataset_info_sha256": dataset_info_sha256,
        "snapshot_relpath": _relpath(snapshot_path, data_home),
        "snapshot_sha256": snapshot_sha256,
        "members": members,
    }


def _dataset_row(connection: sqlite3.Connection, dataset_id: str) -> sqlite3.Row:
    row = connection.execute(
        "SELECT * FROM mf0_training_dataset WHERE id = ?", (dataset_id,)
    ).fetchone()
    if row is None:
        raise AutoDLError(
            "training_dataset_not_found", "training dataset not found", status_code=404
        )  # noqa: E501
    return row


def _register_dataset(
    connection: sqlite3.Connection, data_home: Path, dataset_id: str
) -> sqlite3.Row:  # noqa: E501
    existing = connection.execute(
        "SELECT * FROM mf0_training_dataset WHERE id = ?", (dataset_id,)
    ).fetchone()
    if existing is None:
        raise AutoDLError(
            "training_dataset_not_imported", "training dataset was not imported", status_code=409
        )  # noqa: E501
    _validate_registered_dataset_authority(connection, data_home, existing)
    return existing


def _validate_snapshot_assets(
    data_home: Path, row: Any, *, expected_authority: sqlite3.Row
) -> tuple[Path, dict[str, Any], bytes]:
    snapshot_path = _safe_child(
        data_home, row["snapshot_relpath"], "training_dataset_snapshot_invalid"
    )
    snapshot, snapshot_raw = _read_object(snapshot_path, "training_dataset_snapshot_invalid")
    if (
        _sha256(snapshot_raw) != row["snapshot_sha256"]
        or snapshot_raw != _line(snapshot)
        or snapshot.get("schema") != TRAINING_DATASET_SCHEMA
        or snapshot.get("purpose") != "training"
        or snapshot.get("id") != row["id"]
        or snapshot.get("manifest_sha256") != row["manifest_sha256"]
        or snapshot.get("root_sha256") != row["root_sha256"]
        or snapshot.get("manifest_sha256") != expected_authority["manifest_sha256"]
        or snapshot.get("root_sha256") != expected_authority["root_sha256"]
    ):
        raise AutoDLError("training_dataset_snapshot_invalid", "invalid training dataset snapshot")
    members = snapshot.get("members")
    if not isinstance(members, list) or not members:
        raise AutoDLError("training_dataset_snapshot_invalid", "invalid training dataset members")
    files = snapshot.get("files", [])
    if not isinstance(files, list):
        raise AutoDLError("training_dataset_snapshot_invalid", "invalid training dataset files")
    for candidate in files:
        item = _object(candidate, "training_dataset_snapshot_invalid")
        asset = _safe_child(
            snapshot_path.parent,
            item.get("asset_relpath"),
            "training_dataset_snapshot_invalid",
        )
        try:
            raw = filesystem_path(asset).read_bytes()
        except OSError as error:
            raise AutoDLError(
                "training_dataset_snapshot_invalid", "training sidecar is missing"
            ) from error
        if len(raw) != item.get("size") or _sha256(raw) != item.get("sha256"):
            raise AutoDLError(
                "training_dataset_snapshot_invalid", "training sidecar hash mismatch"
            )
    for relpath_key, sha_key in (
        ("engine_jsonl_relpath", "engine_jsonl_sha256"),
        ("validation_jsonl_relpath", "validation_jsonl_sha256"),
        ("dataset_info_relpath", "dataset_info_sha256"),
    ):
        asset = _safe_child(
            snapshot_path.parent,
            snapshot.get(relpath_key),
            "training_dataset_snapshot_invalid",
        )
        try:
            raw = asset.read_bytes()
        except OSError as error:
            raise AutoDLError(
                "training_dataset_snapshot_invalid", f"missing snapshot asset: {relpath_key}"
            ) from error
        if _sha256(raw) != snapshot.get(sha_key):
            raise AutoDLError(
                "training_dataset_snapshot_invalid", f"snapshot asset hash mismatch: {relpath_key}"
            )
    return snapshot_path, snapshot, snapshot_raw


def _validate_registered_dataset_authority(
    connection: sqlite3.Connection, data_home: Path, row: sqlite3.Row
) -> None:
    authority = connection.execute(
        "SELECT id,manifest_relpath,manifest_sha256,root_sha256,state "
        "FROM mf_training_dataset WHERE id=?",
        (row["id"],),
    ).fetchone()
    if (
        authority is None
        or authority["state"] != "frozen"
        or row["state"] != "frozen"
        or row["manifest_sha256"] != authority["manifest_sha256"]
        or row["root_sha256"] != authority["root_sha256"]
    ):
        raise AutoDLError(
            "training_dataset_authority_mismatch",
            "MF-0 registry row does not match frozen MF-2 authority",
            status_code=409,
        )
    manifest_path = _safe_child(
        data_home, row["manifest_relpath"], "training_dataset_snapshot_invalid"
    )
    try:
        manifest_raw = manifest_path.read_bytes()
    except OSError as error:
        raise AutoDLError(
            "training_dataset_snapshot_invalid", "training manifest is missing"
        ) from error
    if _sha256(manifest_raw) != authority["manifest_sha256"]:
        raise AutoDLError(
            "training_dataset_authority_mismatch",
            "MF-0 manifest does not match frozen MF-2 authority",
            status_code=409,
        )
    authority_manifest_path = data_home / "workspace" / Path(
        *_safe_rel(
            authority["manifest_relpath"], "training_dataset_authority_invalid"
        ).parts
    )
    checked = _validate_manifest(authority_manifest_path)
    if (
        checked["manifest_sha256"] != authority["manifest_sha256"]
        or checked["root_sha256"] != authority["root_sha256"]
        or manifest_raw != checked["manifest_raw"]
    ):
        raise AutoDLError(
            "training_dataset_authority_mismatch",
            "MF-0 materialization is not derived from the frozen MF-2 manifest",
            status_code=409,
        )
    snapshot_path, snapshot, _snapshot_raw = _validate_snapshot_assets(
        data_home, row, expected_authority=authority
    )
    staged_files = {
        item["source_relpath"]: {
            "source_relpath": item["source_relpath"],
            "asset_relpath": (
                f"files/{item['sha256']}"
                f"{PurePosixPath(str(item['source_relpath'])).suffix or '.bin'}"
            ),
            "sha256": item["sha256"],
            "size": item["size"],
            "role": item.get("role", "samples"),
        }
        for item in checked["files"]
    }
    expected_members = [
        {
            key: value
            for key, value in {
                "ordinal": member["ordinal"],
                "sample_id": member["sample_id"],
                "work_id": member["work_id"],
                "split": member["split"],
                "source_relpath": member["source_relpath"],
                "asset_relpath": staged_files[member["source_relpath"]]["asset_relpath"],
                "record_sha256": member["record_sha256"],
            }.items()
        }
        for member in checked["members"]
    ]
    expected_engine_hashes = {
        split: _sha256(
            b"".join(
                _line({"messages": member["record"]["messages"]})
                for member in sorted(
                    (item for item in checked["members"] if item["split"] == split),
                    key=lambda item: item["sample_id"],
                )
            )
        )
        for split in ("train", "validation")
    }
    expected_dataset_info = {
        TRAIN_DATASET_NAME: {
            "file_name": "train.jsonl",
            "formatting": "sharegpt",
            "columns": {"messages": "messages"},
            "tags": {"role_tag": "role", "content_tag": "content"},
        },
        VALIDATION_DATASET_NAME: {
            "file_name": "validation.jsonl",
            "formatting": "sharegpt",
            "columns": {"messages": "messages"},
            "tags": {"role_tag": "role", "content_tag": "content"},
        },
    }
    if (
        snapshot.get("split_root_sha256") != checked["split_root_sha256"]
        or snapshot.get("files") != list(staged_files.values())
        or snapshot.get("members") != expected_members
        or snapshot.get("engine_jsonl_relpath") != "engine/train.jsonl"
        or snapshot.get("engine_jsonl_sha256") != expected_engine_hashes["train"]
        or snapshot.get("validation_jsonl_relpath") != "engine/validation.jsonl"
        or snapshot.get("validation_jsonl_sha256") != expected_engine_hashes["validation"]
        or snapshot.get("dataset_info_relpath") != "engine/dataset_info.json"
        or snapshot.get("dataset_info_sha256") != _sha256(_line(expected_dataset_info))
        or row["split_root_sha256"] != snapshot.get("split_root_sha256")
        or row["engine_jsonl_sha256"] != snapshot.get("engine_jsonl_sha256")
        or row["dataset_info_sha256"] != snapshot.get("dataset_info_sha256")
        or row["member_count"] != len(expected_members)
    ):
        raise AutoDLError(
            "training_dataset_snapshot_invalid",
            "MF-0 snapshot is not the deterministic projection of frozen MF-2 authority",
        )
    expected_paths = {
        "manifest_relpath": _relpath(snapshot_path.parent / "manifest.json", data_home),
        "engine_jsonl_relpath": _relpath(
            snapshot_path.parent / "engine" / "train.jsonl", data_home
        ),
        "dataset_info_relpath": _relpath(
            snapshot_path.parent / "engine" / "dataset_info.json", data_home
        ),
    }
    if any(row[key] != value for key, value in expected_paths.items()):
        raise AutoDLError(
            "training_dataset_snapshot_invalid", "MF-0 registry paths do not match snapshot"
        )
    registry_members = [
        dict(item)
        for item in connection.execute(
            "SELECT dataset_id,ordinal,sample_id,work_id,split,source_relpath,"
            "asset_relpath,record_sha256 FROM mf0_training_dataset_member "
            "WHERE dataset_id=? ORDER BY ordinal",
            (row["id"],),
        ).fetchall()
    ]
    expected_registry_members = [
        {
            "dataset_id": row["id"],
            **member,
            "asset_relpath": _relpath(
                snapshot_path.parent / member["asset_relpath"], data_home
            ),
        }
        for member in expected_members
    ]
    if registry_members != expected_registry_members:
        raise AutoDLError(
            "training_dataset_snapshot_invalid",
            "MF-0 registry members do not match frozen MF-2 authority",
        )


def _register_materialized_dataset(
    connection: sqlite3.Connection,
    data_home: Path,
    materialized: dict[str, Any],
) -> sqlite3.Row:
    dataset_id = str(materialized["id"])
    if connection.execute(
        "SELECT 1 FROM mf0_training_dataset WHERE id=?", (dataset_id,)
    ).fetchone():
        return _register_dataset(connection, data_home, dataset_id)
    snapshot_path = _safe_child(
        data_home, materialized["snapshot_relpath"], "training_dataset_snapshot_invalid"
    )
    authority = connection.execute(
        "SELECT id,manifest_sha256,root_sha256,state FROM mf_training_dataset WHERE id=?",
        (dataset_id,),
    ).fetchone()
    if authority is None or authority["state"] != "frozen":
        raise AutoDLError("training_dataset_authority_required", "frozen MF-2 authority required")
    provisional = {
        "id": dataset_id,
        "snapshot_relpath": materialized["snapshot_relpath"],
        "snapshot_sha256": materialized["snapshot_sha256"],
        "manifest_relpath": materialized["manifest_relpath"],
        "manifest_sha256": materialized["manifest_sha256"],
        "root_sha256": materialized["root_sha256"],
    }
    _validate_snapshot_assets(data_home, provisional, expected_authority=authority)
    snapshot, snapshot_raw = _read_object(snapshot_path, "training_dataset_snapshot_invalid")
    members = snapshot["members"]
    try:
        if connection.in_transaction:
            connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """
            INSERT INTO mf0_training_dataset(
                id, manifest_relpath, manifest_sha256, root_sha256, split_root_sha256,
                snapshot_relpath, snapshot_sha256, engine_jsonl_relpath, engine_jsonl_sha256,
                dataset_info_relpath, dataset_info_sha256, member_count, state
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'frozen')
            """,
            (
                dataset_id,
                materialized["manifest_relpath"],
                materialized["manifest_sha256"],
                snapshot.get("root_sha256"),
                snapshot.get("split_root_sha256"),
                materialized["snapshot_relpath"],
                materialized["snapshot_sha256"],
                materialized["engine_jsonl_relpath"],
                snapshot.get("engine_jsonl_sha256"),
                materialized["dataset_info_relpath"],
                snapshot.get("dataset_info_sha256"),
                len(members),
            ),
        )
        for member in members:
            value = _object(member, "training_dataset_snapshot_invalid")
            asset = _safe_child(
                snapshot_path.parent,
                value.get("asset_relpath"),
                "training_dataset_snapshot_invalid",
            )
            parsed = _parse_jsonl(
                filesystem_path(asset).read_bytes(), str(value.get("asset_relpath"))
            )
            matching = [item for item in parsed if item.get("sample_id") == value.get("sample_id")]
            if len(matching) != 1 or _sha256(canonical_json(matching[0])) != value.get(
                "record_sha256"
            ):
                raise AutoDLError(
                    "training_dataset_snapshot_invalid", "invalid training member snapshot"
                )  # noqa: E501
            connection.execute(
                """
                INSERT INTO mf0_training_dataset_member(
                    dataset_id, ordinal, sample_id, work_id, split, source_relpath, asset_relpath,
                    record_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dataset_id,
                    value.get("ordinal"),
                    value.get("sample_id"),
                    value.get("work_id"),
                    value.get("split"),
                    value.get("source_relpath"),
                    _relpath(asset, data_home),
                    value.get("record_sha256"),
                ),
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return _register_dataset(connection, data_home, dataset_id)


def _dataset_summary(
    connection: sqlite3.Connection, data_home: Path, row: sqlite3.Row
) -> dict[str, Any]:  # noqa: E501
    _validate_registered_dataset_authority(connection, data_home, row)
    snapshot = _safe_child(data_home, row["snapshot_relpath"], "training_dataset_snapshot_invalid")
    raw = snapshot.read_bytes()
    value, _ = _read_object(snapshot, "training_dataset_snapshot_invalid")
    if (
        _sha256(raw) != row["snapshot_sha256"]
        or raw != _line(value)
        or value.get("id") != row["id"]
    ):  # noqa: E501
        raise AutoDLError(
            "training_dataset_snapshot_invalid", "training dataset snapshot is damaged"
        )  # noqa: E501
    members = connection.execute(
        "SELECT * FROM mf0_training_dataset_member WHERE dataset_id = ? ORDER BY ordinal",
        (row["id"],),
    ).fetchall()
    return {
        "id": row["id"],
        "state": row["state"],
        "manifest_relpath": row["manifest_relpath"],
        "manifest_sha256": row["manifest_sha256"],
        "root_sha256": row["root_sha256"],
        "snapshot_relpath": row["snapshot_relpath"],
        "snapshot_sha256": row["snapshot_sha256"],
        "member_count": row["member_count"],
        "members": [dict(member) for member in members],
        "files": value.get("files", []),
        "created_at": row["created_at"],
    }


def materialize_authoritative_mf2_dataset(
    connection: sqlite3.Connection,
    data_home: Path,
    dataset_id: str,
    expected_root_sha256: str | None = None,
) -> dict[str, Any]:
    """Materialize one frozen MF-2 publication into the MF-0 training registry."""

    authority = connection.execute(
        "SELECT id,manifest_relpath,root_sha256,state FROM mf_training_dataset WHERE id=?",
        (dataset_id,),
    ).fetchone()
    if authority is None or authority["state"] != "frozen":
        raise AutoDLError(
            "training_dataset_authority_required",
            "dataset must be published and frozen by MF-2",
            status_code=409,
        )
    if expected_root_sha256 is not None and authority["root_sha256"] != expected_root_sha256:
        raise AutoDLError(
            "training_dataset_authority_mismatch",
            "dataset root does not match MF-2 authority",
            status_code=409,
        )
    relpath = _safe_rel(
        authority["manifest_relpath"], "training_dataset_authority_invalid"
    )
    manifest_path = data_home / "workspace" / Path(*relpath.parts)
    materialized = _materialize_training_dataset_snapshot(
        connection,
        data_home,
        manifest_path,
        AUTHORITATIVE_DATASET_IMPORT_CONFIRMATION,
        authoritative_dataset_id=dataset_id,
    )
    row = _register_materialized_dataset(connection, data_home, materialized)
    return _dataset_summary(connection, data_home, row)


def list_training_datasets(connection: sqlite3.Connection, data_home: Path) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT * FROM mf0_training_dataset ORDER BY created_at DESC, id DESC"
    ).fetchall()
    return [_dataset_summary(connection, data_home, row) for row in rows]


def _preflight(connection: sqlite3.Connection, profile_id: str, lock: str) -> sqlite3.Row | None:
    return connection.execute(
        """
        SELECT * FROM autodl_preflight_attempt
        WHERE profile_id = ? AND phase = 'training' AND state = 'succeeded'
          AND toolchain_lock_sha256 = ?
        ORDER BY created_at DESC, id DESC LIMIT 1
        """,
        (profile_id, lock),
    ).fetchone()


def _bootstrap(connection: sqlite3.Connection, profile_id: str, lock: str) -> sqlite3.Row | None:
    return connection.execute(
        """
        SELECT * FROM autodl_remote_task
        WHERE profile_id = ? AND phase = 'bootstrap_toolchain' AND state = 'succeeded'
          AND toolchain_lock_sha256 = ?
        ORDER BY created_at DESC, id DESC LIMIT 1
        """,
        (profile_id, lock),
    ).fetchone()


def get_training_readiness(
    connection: sqlite3.Connection, data_home: Path, profile_id: str
) -> dict[str, Any]:
    try:
        selected = get_finalized_selected_base(connection, data_home=data_home)
    except EvaluationError as error:
        raise AutoDLError(
            error.code, str(error), status_code=error.status_code, details=error.details
        ) from error
    datasets = list_training_datasets(connection, data_home)
    dataset = datasets[0] if datasets else None
    profile = None
    if profile_id:
        try:
            profile = get_profile(connection, profile_id)
        except AutoDLError as error:
            if error.code != "profile_not_found":
                raise
    lock = current_toolchain_lock_sha256()
    preflight = _preflight(connection, profile.id, lock) if profile else None
    bootstrap = _bootstrap(connection, profile.id, lock) if profile else None
    gates = {
        "selected_base": {"ready": selected is not None, "value": selected},
        "dataset": {"ready": dataset is not None, "value": dataset},
        "profile": {
            "ready": bool(
                profile
                and profile.enabled
                and profile.hostkey_confirmed_at
                and profile.instance_marker  # noqa: E501
            ),
            "value": profile.public_dict() if profile else None,
        },
        "preflight": {
            "ready": preflight is not None,
            "value": dict(preflight) if preflight else None,
        },  # noqa: E501
        "bootstrap": {
            "ready": bootstrap is not None,
            "value": dict(bootstrap) if bootstrap else None,
        },  # noqa: E501
    }
    return {**gates, "ready": all(gate["ready"] for gate in gates.values())}


def _normalize_spec(spec: object) -> dict[str, Any]:
    value = _object(spec, "training_spec_invalid")
    forbidden = {
        "repository",
        "revision",
        "command",
        "engine_commit",
        "model_name_or_path",
        "resume_from_checkpoint",  # noqa: E501
    }
    if forbidden & set(value):
        raise AutoDLError("training_spec_untrusted_field", "untrusted model or command field")
    allowed = {
        "engine",
        "finetuning_type",
        "quantization_bit",
        "template",
        "cutoff_len",
        "learning_rate",
        "num_train_epochs",
        "per_device_train_batch_size",
        "gradient_accumulation_steps",
        "seed",
        "lora_rank",
        "lora_alpha",
        "lora_dropout",
        "target_modules",
        "warmup_ratio",
        "logging_steps",  # noqa: E501
        "save_steps",
        "save_total_limit",
        "bf16",
        "fp16",
        "gradient_checkpointing",
        "world_size",
        "deepspeed",  # noqa: E501
    }
    if set(value) - allowed:
        raise AutoDLError("training_spec_unknown_field", "unknown training spec field")
    if (
        value.get("engine") != "llama_factory"
        or value.get("finetuning_type") != "lora"
        or value.get("quantization_bit") != 4
    ):
        raise AutoDLError(
            "training_spec_contract_invalid", "only LLaMA-Factory 4-bit QLoRA is valid"
        )  # noqa: E501
    int_fields = {
        "cutoff_len",
        "num_train_epochs",
        "per_device_train_batch_size",
        "gradient_accumulation_steps",  # noqa: E501
        "seed",
        "lora_rank",
        "lora_alpha",
        "logging_steps",
        "save_steps",
        "save_total_limit",
        "world_size",  # noqa: E501
    }
    normalized: dict[str, Any] = {}
    for key in sorted(value):
        item = value[key]
        if key in int_fields:
            if not isinstance(item, int) or isinstance(item, bool) or item <= 0:
                raise AutoDLError("training_spec_invalid", f"invalid integer: {key}")
        elif key in {"learning_rate", "lora_dropout", "warmup_ratio"}:
            if (
                not isinstance(item, str)
                or not item
                or any(char not in "0123456789.-" for char in item)
            ):  # noqa: E501
                raise AutoDLError("training_spec_invalid", f"invalid decimal string: {key}")
        elif key == "target_modules":
            if (
                not isinstance(item, list)
                or not item
                or not all(isinstance(x, str) and x for x in item)
            ):  # noqa: E501
                raise AutoDLError("training_spec_invalid", "invalid target_modules")
            normalized[key] = sorted(set(item))
            continue
        elif key in {"bf16", "fp16", "gradient_checkpointing"}:
            if not isinstance(item, bool):
                raise AutoDLError("training_spec_invalid", f"invalid bool: {key}")
        elif key in {"engine", "finetuning_type", "template", "deepspeed"}:
            if not isinstance(item, str) or not item:
                raise AutoDLError("training_spec_invalid", f"invalid string: {key}")
        normalized[key] = item
    if normalized.get("bf16") == normalized.get("fp16"):
        raise AutoDLError(
            "training_spec_precision_invalid", "exactly one precision mode is required"
        )  # noqa: E501
    if normalized.get("world_size") != 1:
        raise AutoDLError(
            "training_world_size_unsupported",
            "V1 remote runner only supports a verified single-GPU launcher",
        )
    if normalized.get("deepspeed") != "none":
        raise AutoDLError(
            "training_deepspeed_unsupported",
            "V1 remote runner has no frozen content-addressed DeepSpeed configuration",
        )
    return normalized


def training_template_catalog() -> dict[str, Any]:
    templates = [
        {
            "id": item["id"],
            "label": item["label"],
            "description": item["description"],
            "spec": _normalize_spec(item["spec"]),
        }
        for item in TRAINING_TEMPLATES
    ]
    without_hash = {"schema": TRAINING_TEMPLATE_CATALOG_SCHEMA, "templates": templates}
    return {**without_hash, "catalog_sha256": _sha256(canonical_json(without_hash))}


def _template_by_id(template_id: str) -> dict[str, Any]:
    for item in training_template_catalog()["templates"]:
        if item["id"] == template_id:
            return item
    raise AutoDLError("training_template_not_found", "training template not found", status_code=404)


def _receipt_object(data_home: Path, row: sqlite3.Row) -> dict[str, Any]:
    relpath = row["receipt_relpath"]
    if not relpath:
        raise AutoDLError(
            "training_estimate_preflight_missing", "training preflight receipt missing"
        )
    path = _safe_child(data_home, relpath, "training_estimate_preflight_invalid")
    raw = path.read_bytes()
    if _sha256(raw) != row["receipt_sha256"]:
        raise AutoDLError(
            "training_estimate_preflight_invalid", "training preflight receipt hash mismatch"
        )
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        raise AutoDLError(
            "training_estimate_preflight_invalid", "training preflight receipt is invalid"
        ) from error
    return _object(value, "training_estimate_preflight_invalid")


def _training_estimate(
    *,
    dataset: dict[str, Any],
    normalized_spec: dict[str, Any],
    preflight: sqlite3.Row,
    preflight_receipt: dict[str, Any],
    template_id: str | None,
    catalog_sha256: str,
) -> dict[str, Any]:
    workspace = _object(preflight_receipt.get("workspace"), "training_estimate_preflight_invalid")
    torch_runtime = _object(
        preflight_receipt.get("torch_runtime"), "training_estimate_preflight_invalid"
    )
    devices = torch_runtime.get("devices")
    if not isinstance(devices, list) or not devices:
        raise AutoDLError("training_estimate_preflight_invalid", "training GPU evidence missing")
    free_disk = workspace.get("free_bytes")
    if not isinstance(free_disk, int) or free_disk <= 0:
        raise AutoDLError("training_estimate_preflight_invalid", "training disk evidence invalid")
    members = dataset.get("members")
    if not isinstance(members, list):
        raise AutoDLError("training_estimate_dataset_invalid", "training members missing")
    train_member_count = sum(
        1
        for member in members
        if isinstance(member, dict) and member.get("split") == "train"
    )
    if train_member_count <= 0:
        raise AutoDLError("training_estimate_dataset_invalid", "training split is empty")
    member_count = int(dataset["member_count"])
    if len(members) != member_count:
        raise AutoDLError("training_estimate_dataset_invalid", "training member count mismatch")
    cutoff_len = int(normalized_spec["cutoff_len"])
    rank = int(normalized_spec["lora_rank"])
    epochs = int(normalized_spec["num_train_epochs"])
    world_size = int(normalized_spec["world_size"])
    selected_devices = [
        _object(device, "training_estimate_preflight_invalid")
        for device in devices[:world_size]
    ]
    device_memories = [device.get("total_memory_bytes") for device in selected_devices]
    if any(
        not isinstance(memory, int) or isinstance(memory, bool) or memory <= 0
        for memory in device_memories
    ):
        raise AutoDLError("training_estimate_preflight_invalid", "training VRAM evidence invalid")
    available_vram = min(device_memories) if device_memories else 0
    per_device_batch = int(normalized_spec["per_device_train_batch_size"])
    effective_batch = (
        per_device_batch * int(normalized_spec["gradient_accumulation_steps"]) * world_size
    )
    steps_per_epoch = (train_member_count + effective_batch - 1) // effective_batch
    estimated_steps = max(1, steps_per_epoch * epochs)
    estimated_vram = int(
        (5.5 + cutoff_len / 2048 * 2.5 * per_device_batch + rank / 16 * 0.6) * 1024**3
    )
    estimated_disk = int((45 + int(normalized_spec["save_total_limit"]) * 8) * 1024**3)
    token_work = train_member_count * epochs * cutoff_len
    estimated_minutes = max(10, (token_work + 32_768 * world_size - 1) // (32_768 * world_size))
    warnings: list[str] = []
    if len(devices) < world_size:
        warnings.append("world_size_exceeds_preflight_device_count")
    if estimated_vram > available_vram:
        warnings.append("estimated_vram_exceeds_preflight_device")
    if estimated_disk > free_disk:
        warnings.append("estimated_disk_exceeds_preflight_workspace")
    without_hash = {
        "schema": TRAINING_ESTIMATE_SCHEMA,
        "method": "deterministic-conservative-v1",
        "template_id": template_id,
        "template_catalog_sha256": catalog_sha256,
        "dataset": {
            "id": dataset["id"],
            "root_sha256": dataset["root_sha256"],
            "member_count": member_count,
            "train_member_count": train_member_count,
        },
        "spec_sha256": _sha256(canonical_json(normalized_spec)),
        "preflight": {"id": preflight["id"], "receipt_sha256": preflight["receipt_sha256"]},
        "available": {
            "gpu_name": " + ".join(
                str(device.get("name") or "unknown") for device in selected_devices
            ),
            "vram_bytes": available_vram,
            "workspace_free_bytes": free_disk,
        },
        "estimated": {
            "optimizer_steps": estimated_steps,
            "token_work_upper_bound": token_work,
            "training_minutes": estimated_minutes,
            "peak_vram_bytes": estimated_vram,
            "peak_disk_bytes": estimated_disk,
            "cost": {"status": "unknown", "reason": "no_verified_hourly_rate"},
        },
        "warnings": warnings,
        "ready": not warnings,
        "disclaimer": "资源与时间为冻结输入驱动的保守估算，不是 AutoDL 账单或真实训练结果。",
    }
    return {**without_hash, "estimate_sha256": _sha256(canonical_json(without_hash))}


def estimate_training(
    connection: sqlite3.Connection,
    data_home: Path,
    dataset_id: str,
    profile_id: str,
    spec: object,
    template_id: str | None = None,
) -> dict[str, Any]:
    _register_dataset(connection, data_home, dataset_id)
    readiness = get_training_readiness(connection, data_home, profile_id)
    normalized = _normalize_spec(spec)
    return _estimate_from_readiness(
        connection=connection,
        data_home=data_home,
        dataset_id=dataset_id,
        normalized=normalized,
        template_id=template_id,
        readiness=readiness,
    )


def _estimate_from_readiness(
    *,
    connection: sqlite3.Connection,
    data_home: Path,
    dataset_id: str,
    normalized: dict[str, Any],
    template_id: str | None,
    readiness: dict[str, Any],
) -> dict[str, Any]:
    failed = [
        key
        for key in ("selected_base", "dataset", "profile", "preflight", "bootstrap")
        if not readiness[key]["ready"]
    ]
    if failed:
        raise AutoDLError(
            "training_not_ready", "QLoRA training is not ready", status_code=409,
            details={"failed_gates": failed},
        )
    dataset = readiness["dataset"]["value"]
    if dataset["id"] != dataset_id:
        raise AutoDLError("training_dataset_not_current", "training dataset is not current")
    catalog = training_template_catalog()
    if template_id is not None:
        template = _template_by_id(template_id)
        if normalized != template["spec"]:
            raise AutoDLError(
                "training_template_spec_mismatch", "training spec differs from selected template"
            )
    preflight = readiness["preflight"]["value"]
    if not isinstance(preflight, dict):
        raise AutoDLError("training_estimate_preflight_missing", "training preflight is not ready")
    return _training_estimate(
        dataset=dataset,
        normalized_spec=normalized,
        preflight=preflight,
        preflight_receipt=_receipt_object(data_home, preflight),
        template_id=template_id,
        catalog_sha256=catalog["catalog_sha256"],
    )


def _yaml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(json.dumps(item, ensure_ascii=False) for item in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def _render_yaml(
    normalized: dict[str, Any],
    dataset_id: str,
    selected: dict[str, Any],
    resume_from_checkpoint: str | None = None,
) -> bytes:
    toolchain = load_toolchain_lock()
    payload: dict[str, Any] = {
        "model_name_or_path": selected["repository"],
        "model_revision": selected["revision"],
        "stage": "sft",
        "do_train": True,
        "finetuning_type": "lora",
        "quantization_bit": 4,
        "quantization_method": "bitsandbytes",
        "dataset": TRAIN_DATASET_NAME,
        "eval_dataset": VALIDATION_DATASET_NAME,
        "dataset_dir": "./dataset",
        "output_dir": "./outputs/adapter",
        "use_v1": False,
        "llamafactory_commit": toolchain["components"]["llama_factory"]["revision"],
        **normalized,
    }
    payload.pop("engine", None)
    # The authority ID remains part of the experiment/manifest; LLaMA-Factory
    # resolves these two fixed entries from the frozen dataset_info.json.
    _ = dataset_id
    if resume_from_checkpoint is not None:
        payload["resume_from_checkpoint"] = resume_from_checkpoint
    return (
        "\n".join(f"{key}: {_yaml_value(payload[key])}" for key in sorted(payload)) + "\n"
    ).encode("utf-8")  # noqa: E501


def _experiment_row(connection: sqlite3.Connection, experiment_id: str) -> sqlite3.Row:
    row = connection.execute(
        "SELECT * FROM mf0_training_experiment WHERE id = ?", (experiment_id,)
    ).fetchone()
    if row is None:
        raise AutoDLError(
            "training_experiment_not_found", "training experiment not found", status_code=404
        )  # noqa: E501
    return row


def _summary(connection: sqlite3.Connection, data_home: Path, row: sqlite3.Row) -> dict[str, Any]:
    spec = connection.execute(
        "SELECT * FROM mf0_training_spec WHERE id = ?", (row["spec_id"],)
    ).fetchone()
    if spec is None:
        raise AutoDLError("training_spec_not_found", "training spec is missing")
    result = {
        "id": row["id"],
        "state": row["state"],
        "dataset": _dataset_summary(
            connection, data_home, _dataset_row(connection, str(row["dataset_id"]))
        ),  # noqa: E501
        "profile_id": row["profile_id"],
        "selected_base": {
            "study_id": row["selection_study_id"],
            "pair_id": row["selection_pair_id"],
            "candidate_id": row["selected_candidate_id"],
            "repository": row["base_repository"],
            "revision": row["base_revision"],
            "report_sha256": row["selection_report_sha256"],
            "report_root_sha256": row["selection_report_root_sha256"],
        },
        "spec": json.loads(str(spec["normalized_json"])),
        "spec_sha256": spec["spec_sha256"],
        "toolchain_lock_sha256": row["toolchain_lock_sha256"],
        "created_at": row["created_at"],
        "frozen_at": row["frozen_at"],
    }
    if "template_id" in row.keys():
        result["template_id"] = row["template_id"]
        result["template_catalog_sha256"] = row["template_catalog_sha256"]
        estimate = json.loads(str(row["estimate_json"])) if row["estimate_json"] else None
        if estimate is not None:
            dataset_value = result["dataset"]
            preflight = connection.execute(
                "SELECT receipt_sha256 FROM autodl_preflight_attempt WHERE id = ?",
                (row["preflight_attempt_id"],),
            ).fetchone()
            estimate_hash = estimate.get("estimate_sha256")
            calculated = _sha256(
                canonical_json(
                    {key: value for key, value in estimate.items() if key != "estimate_sha256"}
                )
            )
            if (
                estimate_hash != calculated
                or row["estimate_sha256"] != calculated
                or estimate.get("template_id") != row["template_id"]
                or estimate.get("template_catalog_sha256") != row["template_catalog_sha256"]
                or estimate.get("spec_sha256") != spec["spec_sha256"]
                or estimate.get("dataset", {}).get("id") != row["dataset_id"]
                or estimate.get("dataset", {}).get("root_sha256")
                != dataset_value["root_sha256"]
                or estimate.get("dataset", {}).get("member_count")
                != dataset_value["member_count"]
                or estimate.get("preflight", {}).get("id") != row["preflight_attempt_id"]
                or preflight is None
                or estimate.get("preflight", {}).get("receipt_sha256")
                != preflight["receipt_sha256"]
            ):
                raise AutoDLError(
                    "training_estimate_snapshot_invalid", "estimate snapshot mismatch"
                )
        result["estimate"] = estimate
    if row["state"] == "frozen":
        manifest = _safe_child(
            data_home, row["manifest_relpath"], "training_experiment_manifest_invalid"
        )  # noqa: E501
        raw = manifest.read_bytes()
        if _sha256(raw) != row["manifest_sha256"]:
            raise AutoDLError(
                "training_experiment_manifest_invalid", "experiment manifest hash mismatch"
            )  # noqa: E501
        result["artifacts"] = {
            key: {"relpath": row[f"{key}_relpath"], "sha256": row[f"{key}_sha256"]}
            for key in ("normalized_spec", "llamafactory_yaml", "command", "manifest")
        }
    return result


def create_training_experiment(
    connection: sqlite3.Connection,
    data_home: Path,
    dataset_id: str,
    profile_id: str,
    spec: object,
    confirmation: str,
    template_id: str | None = None,
) -> dict[str, Any]:
    if confirmation != EXPERIMENT_CREATE_CONFIRMATION:
        raise AutoDLError(
            "training_experiment_confirmation_required",
            "experiment confirmation required",
            status_code=409,  # noqa: E501
        )
    _register_dataset(connection, data_home, dataset_id)
    readiness = get_training_readiness(connection, data_home, profile_id)
    if not readiness["ready"]:
        failed = [
            key
            for key in ("selected_base", "dataset", "profile", "preflight", "bootstrap")
            if not readiness[key]["ready"]
        ]
        raise AutoDLError(
            "training_not_ready",
            "QLoRA training is not ready",
            status_code=409,
            details={"failed_gates": failed},
        )
    if readiness["dataset"]["value"]["id"] != dataset_id:
        raise AutoDLError("training_dataset_not_current", "training dataset is not current")
    normalized = _normalize_spec(spec)
    catalog = training_template_catalog()
    if template_id is not None and normalized != _template_by_id(template_id)["spec"]:
        raise AutoDLError(
            "training_template_spec_mismatch", "training spec differs from selected template"
        )
    normalized_json = canonical_json(normalized).decode("utf-8")
    spec_sha256 = _sha256(normalized_json.encode("utf-8"))
    spec_row = connection.execute(
        "SELECT * FROM mf0_training_spec WHERE spec_sha256 = ?", (spec_sha256,)
    ).fetchone()
    spec_id = str(spec_row["id"]) if spec_row is not None else f"training-spec-{spec_sha256[:24]}"
    duplicate = connection.execute(
        """
        SELECT * FROM mf0_training_experiment
        WHERE dataset_id = ? AND profile_id = ? AND spec_id = ?
        """,
        (dataset_id, profile_id, spec_id),
    ).fetchone()
    if duplicate is not None:
        if duplicate["template_id"] != template_id:
            raise AutoDLError(
                "training_experiment_binding_conflict",
                "existing Dataset/profile/spec experiment uses another template binding",
                status_code=409,
            )
        return _summary(connection, data_home, duplicate)
    estimate = _estimate_from_readiness(
        connection=connection,
        data_home=data_home,
        dataset_id=dataset_id,
        normalized=normalized,
        template_id=template_id,
        readiness=readiness,
    )
    if not estimate["ready"]:
        raise AutoDLError(
            "training_estimate_not_ready",
            "training resource estimate exceeds the verified instance",
            status_code=409,
            details={"warnings": estimate["warnings"]},
        )
    selected = readiness["selected_base"]["value"]
    preflight = readiness["preflight"]["value"]
    bootstrap = readiness["bootstrap"]["value"]
    experiment_id = f"training-experiment-{uuid.uuid4().hex}"
    try:
        if connection.in_transaction:
            connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        if spec_row is None:
            connection.execute(
                """
                INSERT INTO mf0_training_spec(id, spec_sha256, normalized_json, state)
                VALUES (?, ?, ?, 'frozen')
                """,
                (spec_id, spec_sha256, normalized_json),
            )
        connection.execute(
            """
            INSERT INTO mf0_training_experiment(
                id, dataset_id, profile_id, spec_id, selected_candidate_id, base_repository,
                base_revision, selection_study_id, selection_pair_id, selection_report_sha256,
                selection_report_root_sha256, toolchain_lock_sha256,
                preflight_attempt_id, bootstrap_task_id, template_id, template_catalog_sha256,
                estimate_json, estimate_sha256, state
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft')
            """,
            (
                experiment_id,
                dataset_id,
                profile_id,
                spec_id,
                selected["candidate_id"],
                selected["repository"],
                selected["revision"],
                selected["study_id"],
                selected["pair_id"],
                selected["report_sha256"],
                selected["report_root_sha256"],
                current_toolchain_lock_sha256(),
                preflight["id"],
                bootstrap["id"],
                template_id,
                catalog["catalog_sha256"],
                canonical_json(estimate).decode("utf-8"),
                estimate["estimate_sha256"],
            ),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return _summary(connection, data_home, _experiment_row(connection, experiment_id))


def get_experiment(
    connection: sqlite3.Connection, data_home: Path, experiment_id: str
) -> dict[str, Any]:
    return _summary(connection, data_home, _experiment_row(connection, experiment_id))


def list_experiments(connection: sqlite3.Connection, data_home: Path) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT * FROM mf0_training_experiment ORDER BY created_at DESC, id DESC"
    ).fetchall()
    return [_summary(connection, data_home, row) for row in rows]


def freeze_experiment(
    connection: sqlite3.Connection,
    data_home: Path,
    experiment_id: str,
    confirmation: str,
) -> dict[str, Any]:
    if confirmation != EXPERIMENT_FREEZE_CONFIRMATION:
        raise AutoDLError(
            "training_freeze_confirmation_required", "freeze confirmation required", status_code=409
        )
    row = _experiment_row(connection, experiment_id)
    if row["state"] == "frozen":
        return _summary(connection, data_home, row)
    if row["state"] != "draft":
        raise AutoDLError(
            "training_experiment_state_invalid", "invalid experiment state", status_code=409
        )  # noqa: E501
    spec = connection.execute(
        "SELECT * FROM mf0_training_spec WHERE id = ?", (row["spec_id"],)
    ).fetchone()
    if spec is None:
        raise AutoDLError("training_spec_not_found", "training spec is missing")
    normalized = json.loads(str(spec["normalized_json"]))
    if row["estimate_json"] is None:
        dataset = _dataset_summary(
            connection, data_home, _dataset_row(connection, str(row["dataset_id"]))
        )
        preflight = connection.execute(
            "SELECT * FROM autodl_preflight_attempt WHERE id = ? AND state = 'succeeded'",
            (row["preflight_attempt_id"],),
        ).fetchone()
        if preflight is None:
            raise AutoDLError(
                "training_legacy_estimate_backfill_invalid",
                "legacy draft preflight is not available",
                status_code=409,
            )
        catalog = training_template_catalog()
        estimate = _training_estimate(
            dataset=dataset,
            normalized_spec=normalized,
            preflight=preflight,
            preflight_receipt=_receipt_object(data_home, preflight),
            template_id=None,
            catalog_sha256=catalog["catalog_sha256"],
        )
        if not estimate["ready"]:
            raise AutoDLError(
                "training_estimate_not_ready",
                "legacy draft estimate exceeds the verified instance",
                status_code=409,
                details={"warnings": estimate["warnings"]},
            )
        connection.execute(
            """
            UPDATE mf0_training_experiment
            SET template_catalog_sha256 = ?, estimate_json = ?, estimate_sha256 = ?
            WHERE id = ? AND state = 'draft' AND estimate_json IS NULL
            """,
            (
                catalog["catalog_sha256"],
                canonical_json(estimate).decode("utf-8"),
                estimate["estimate_sha256"],
                experiment_id,
            ),
        )
        connection.commit()
        row = _experiment_row(connection, experiment_id)
    selected = {"repository": row["base_repository"], "revision": row["base_revision"]}
    yaml_raw = _render_yaml(normalized, str(row["dataset_id"]), selected)
    command_raw = b"USE_V1=0 llamafactory-cli train llamafactory.yaml\n"
    normalized_raw = canonical_json(normalized) + b"\n"
    root = data_home / "workspace" / "mf0" / "training-experiments" / experiment_id
    normalized_hash = _write_nonreplace(root / "normalized-spec.json", normalized_raw)
    yaml_hash = _write_nonreplace(root / "llamafactory.yaml", yaml_raw)
    command_hash = _write_nonreplace(root / "command.txt", command_raw)
    manifest_without_root = {
        "schema": TRAINING_EXPERIMENT_SCHEMA,
        "id": experiment_id,
        "state": "frozen",
        "dataset_id": row["dataset_id"],
        "selected_base": {
            "study_id": row["selection_study_id"],
            "pair_id": row["selection_pair_id"],
            "candidate_id": row["selected_candidate_id"],
            "repository": row["base_repository"],
            "revision": row["base_revision"],
            "report_sha256": row["selection_report_sha256"],
            "report_root_sha256": row["selection_report_root_sha256"],
        },
        "engine": {
            "name": "llama_factory",
            "commit": load_toolchain_lock()["components"]["llama_factory"]["revision"],
        },
        "toolchain_lock_sha256": row["toolchain_lock_sha256"],
        "spec_sha256": spec["spec_sha256"],
        "template": {
            "id": row["template_id"],
            "catalog_sha256": row["template_catalog_sha256"],
        },
        "estimate": json.loads(str(row["estimate_json"])),
        "artifacts": {
            "normalized_spec": {"relpath": "normalized-spec.json", "sha256": normalized_hash},
            "llamafactory_yaml": {"relpath": "llamafactory.yaml", "sha256": yaml_hash},
            "command": {"relpath": "command.txt", "sha256": command_hash},
        },
        "command": command_raw.decode("utf-8").strip(),
    }
    root_hash = _sha256(canonical_json(manifest_without_root))
    manifest_raw = _line({**manifest_without_root, "root_sha256": root_hash})
    manifest_hash = _write_nonreplace(root / "experiment-manifest.json", manifest_raw)
    cursor = connection.execute(
        """
        UPDATE mf0_training_experiment
        SET state = 'frozen', confirmation = ?, normalized_spec_relpath = ?,
            normalized_spec_sha256 = ?, llamafactory_yaml_relpath = ?,
            llamafactory_yaml_sha256 = ?, command_relpath = ?, command_sha256 = ?,
            manifest_relpath = ?, manifest_sha256 = ?, manifest_root_sha256 = ?, frozen_at = ?
        WHERE id = ? AND state = 'draft'
        """,
        (
            confirmation,
            _relpath(root / "normalized-spec.json", data_home),
            normalized_hash,
            _relpath(root / "llamafactory.yaml", data_home),
            yaml_hash,
            _relpath(root / "command.txt", data_home),
            command_hash,
            _relpath(root / "experiment-manifest.json", data_home),
            manifest_hash,
            root_hash,
            _utc_now(),
            experiment_id,
        ),
    )
    if cursor.rowcount != 1:
        connection.rollback()
        raise AutoDLError(
            "training_experiment_state_conflict", "experiment freeze conflict", status_code=409
        )  # noqa: E501
    connection.commit()
    return get_experiment(connection, data_home, experiment_id)
