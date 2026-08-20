from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import sqlite3
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from model_factory.autodl.profiles import AutoDLError, RemoteProfile
from model_factory.autodl.transfers import DownloadResult, download_verified_file
from model_factory.autodl.remote_tasks import (
    REMOTE_TASK_STATES,
    RemoteTask,
    find_remote_task_by_request,
    get_remote_task,
    next_remote_task_queue_seq,
    remote_task_queue_status,
    remote_runtime_paths,
    transition_remote_task,
)
from model_factory.autodl.ssh import REMOTE_ROOT, SshBackend, ensure_instance_marker
from model_factory.mf0.contracts import (
    load_toolchain_lock,
    qlora_runtime_runner_path,
    sha256_file,
    toolchain_lock_path,
)
from model_factory.mf0.selection import canonical_json


PHASES = (
    "acquire_base_model",
    "prepare_base_gguf",
    "train_qlora",
    "merge_lora",
    "convert_gguf",
    "quantize_gguf",
    "gguf_smoke",
)
EXECUTION_MODES = {"stepwise", "automatic"}
PLAN_SCHEMA = "model-factory-mf0-qlora-phase-plan/v1"
SUBMISSION_SCHEMA = "model-factory-autodl-submission/v1"
RECONCILE_SCHEMA = "model-factory-mf0-qlora-reconcile/v1"
PHASE_RECEIPT_SCHEMA = "nmf-phase-receipt/v1"
DATASET_SCHEMA = "training-dataset-manifest/v1"
CHECKPOINT_MANIFEST_SCHEMA = "model-factory-mf0-checkpoint-manifest/v1"
LOCAL_GGUF_SMOKE_SCHEMA = "model-factory-mf0-local-gguf-smoke/v1"
TRAINING_EVENT_SCHEMA = "nmf-training-event/v1"
TRAINING_EVENT_PROJECTION_SCHEMA = "model-factory-mf5-training-event-projection/v1"
TRAINING_EVENT_READ_LIMIT = 256 * 1024
TRAINING_EVENT_LINE_LIMIT = 16 * 1024
LOCAL_GGUF_SMOKE_PROMPT = "请从下面中文小说片段中提取一条可逐字回查的原子信息。"
LOCAL_GGUF_SMOKE_TOKENS = 64


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _line(value: dict[str, Any]) -> bytes:
    return canonical_json(value) + b"\n"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _redact_log_text(value: str) -> str:
    redacted = re.sub(
        r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer [REDACTED]", value
    )
    redacted = re.sub(
        r"(?i)(?<![A-Za-z0-9_.-])"
        r"((?:[A-Za-z0-9]+[_\.-])*(?:authorization|api[_-]?key|access[_-]?token|token|password|secret)"
        r"(?:[_\.-][A-Za-z0-9]+)*)"
        r"\s*[:=]\s*([^\s,;]+)",
        r"\1=[REDACTED]",
        redacted,
    )
    redacted = re.sub(r"\bhf_[A-Za-z0-9]{12,}\b", "hf_[REDACTED]", redacted)
    redacted = re.sub(r"\bsk-[A-Za-z0-9_-]{12,}\b", "sk-[REDACTED]", redacted)
    return redacted[:2000]


def _training_event(value: object, *, phase: str, expected_sequence: int) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {
        "schema",
        "sequence",
        "emitted_at",
        "kind",
        "phase",
        "stream",
        "level",
        "message",
        "step",
        "epoch",
        "loss",
        "peak_vram_bytes",
        "checkpoint_step",
    }:
        raise AutoDLError("training_events_invalid", "structured training event fields are invalid")
    if (
        value.get("schema") != TRAINING_EVENT_SCHEMA
        or value.get("sequence") != expected_sequence
        or not isinstance(value.get("emitted_at"), str)
        or not value["emitted_at"]
        or value.get("kind") not in {"lifecycle", "log", "checkpoint"}
        or value.get("phase") != phase
        or value.get("stream") not in {None, "stdout", "stderr"}
        or value.get("level") not in {"info", "warning", "error"}
        or not isinstance(value.get("message"), str)
    ):
        raise AutoDLError(
            "training_events_invalid", "structured training event identity is invalid"
        )
    for key in ("step", "peak_vram_bytes", "checkpoint_step"):
        item = value.get(key)
        if item is not None and (
            not isinstance(item, int) or isinstance(item, bool) or item < 0
        ):
            raise AutoDLError(
                "training_events_invalid", f"structured training event {key} is invalid"
            )
    for key in ("epoch", "loss"):
        item = value.get(key)
        if item is not None and (
            not isinstance(item, (int, float)) or isinstance(item, bool)
            or not math.isfinite(item)
        ):
            raise AutoDLError(
                "training_events_invalid", f"structured training event {key} is invalid"
            )
    event = dict(value)
    event["message"] = _redact_log_text(event["message"])
    return event


def _safe_local_child(root: Path, relpath: object) -> Path:
    if not isinstance(relpath, str) or not relpath:
        raise AutoDLError("training_runtime_path_invalid", "训练运行资产路径无效")
    pure = PurePosixPath(relpath)
    if pure.is_absolute() or any(part in {"", ".", ".."} for part in pure.parts):
        raise AutoDLError("training_runtime_path_invalid", "训练运行资产路径越界")
    resolved_root = root.resolve()
    path = resolved_root.joinpath(*pure.parts).resolve()
    if path != resolved_root and resolved_root not in path.parents:
        raise AutoDLError("training_runtime_path_invalid", "训练运行资产路径越界")
    return path


def _safe_remote_relpath(value: object, *, code: str) -> str:
    if not isinstance(value, str) or not value:
        raise AutoDLError(code, "远端训练资产路径无效")
    pure = PurePosixPath(value)
    if pure.is_absolute() or any(part in {"", ".", ".."} for part in pure.parts):
        raise AutoDLError(code, "远端训练资产路径越界")
    return pure.as_posix()


def _safe_artifact_remote_relpath(
    value: object, *, experiment_id: str, code: str
) -> str:
    relpath = _safe_remote_relpath(value, code=code)
    root = PurePosixPath("experiments") / experiment_id / "outputs"
    path = PurePosixPath(relpath)
    try:
        path.relative_to(root)
    except ValueError as error:
        raise AutoDLError(code, "远端训练产物必须位于当前实验outputs目录") from error
    return relpath


def _write_nonreplace(path: Path, raw: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != raw:
            raise AutoDLError(
                "training_runtime_asset_conflict", "不可变训练运行资产冲突", status_code=409
            )
        return _sha256(raw)
    try:
        with path.open("xb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError:
        if path.read_bytes() != raw:
            raise AutoDLError(
                "training_runtime_asset_conflict", "不可变训练运行资产冲突", status_code=409
            )
    return _sha256(raw)


def _json_object(raw: bytes, code: str) -> dict[str, Any]:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise AutoDLError(code, "远端训练收据不是有效JSON") from error
    if not isinstance(value, dict) or raw != _line(value):
        raise AutoDLError(code, "远端训练收据不是规范JSON")
    return value


def _receipt_identity(
    *,
    task: RemoteTask,
    attempt: sqlite3.Row,
    plan: dict[str, Any],
    plan_sha256: str,
    paths: dict[str, str],
) -> dict[str, Any]:
    tmux_digest = _sha256(
        f"{attempt['experiment_id']}:{task.phase}:{attempt['attempt_no']}".encode("utf-8")
    )[:20]
    return {
        "request_id": task.request_id,
        "run_id": task.run_id,
        "experiment_id": attempt["experiment_id"],
        "phase": task.phase,
        "attempt_no": attempt["attempt_no"],
        "execution_mode": attempt["execution_mode"],
        "task_dir": f"{REMOTE_ROOT}/{paths['task_root']}",
        "plan_sha256": plan_sha256,
        "plan_root_sha256": plan["root_sha256"],
        "runner_sha256": task.runner_sha256,
        "toolchain_lock_sha256": task.toolchain_lock_sha256,
        "dataset_manifest_sha256": plan["dataset"]["manifest_sha256"],
        "dataset_root_sha256": plan["dataset"]["root_sha256"],
        "split_root_sha256": plan["dataset"]["split_root_sha256"],
        "training_config_sha256": plan["training_spec"]["config_sha256"],
        "training_yaml_sha256": plan["training_spec"]["yaml_sha256"],
        "resume_fingerprint_sha256": plan["resume_fingerprint_sha256"],
        "tmux_session": f"nmf-qlora-{tmux_digest}",
    }


def _validate_submission_receipt(
    raw: bytes,
    *,
    task: RemoteTask,
    attempt: sqlite3.Row,
    plan: dict[str, Any],
    plan_sha256: str,
    paths: dict[str, str],
    exit_code: int,
) -> dict[str, Any]:
    receipt = _json_object(raw, "training_submission_invalid")
    identity = _receipt_identity(
        task=task,
        attempt=attempt,
        plan=plan,
        plan_sha256=plan_sha256,
        paths=paths,
    )
    expected_keys = {"schema", *identity, "state", "created_at"}
    if set(receipt) != expected_keys:
        raise AutoDLError("training_submission_invalid", "训练提交收据字段不完整或含未知字段")
    expected = {"schema": SUBMISSION_SCHEMA, **identity, "state": "submitted"}
    for key, value in expected.items():
        if receipt.get(key) != value:
            raise AutoDLError("training_submission_invalid", f"训练提交收据字段不匹配：{key}")
    if exit_code != 0:
        raise AutoDLError("training_submission_invalid", "训练提交命令退出码与 submitted 收据矛盾")
    if not isinstance(receipt.get("created_at"), str) or not receipt["created_at"]:
        raise AutoDLError("training_submission_invalid", "训练提交收据缺少创建时间")
    return receipt


def _validate_phase_receipt(
    receipt: object,
    *,
    identity: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(receipt, dict):
        raise AutoDLError("training_phase_receipt_invalid", "训练阶段收据无效")
    expected_keys = {
        "schema",
        *identity,
        "state",
        "exit_code",
        "started_at",
        "finished_at",
        "command_records",
        "checkpoint",
        "output_manifest",
        "error",
    }
    if set(receipt) != expected_keys or receipt.get("schema") != PHASE_RECEIPT_SCHEMA:
        raise AutoDLError("training_phase_receipt_invalid", "训练阶段收据字段无效")
    for key, value in identity.items():
        if receipt.get(key) != value:
            raise AutoDLError("training_phase_receipt_invalid", f"训练阶段收据不匹配：{key}")
    for key in ("started_at", "finished_at"):
        if not isinstance(receipt.get(key), str) or not receipt[key]:
            raise AutoDLError("training_phase_receipt_invalid", f"训练阶段收据缺少{key}")
    if not isinstance(receipt.get("command_records"), list):
        raise AutoDLError("training_phase_receipt_invalid", "训练阶段命令记录无效")
    state = receipt.get("state")
    exit_code = receipt.get("exit_code")
    error = receipt.get("error")
    output_manifest = receipt.get("output_manifest")
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        raise AutoDLError("training_phase_receipt_invalid", "训练阶段退出码无效")
    if state == "succeeded":
        if exit_code != 0 or error is not None or output_manifest is None:
            raise AutoDLError(
                "training_phase_receipt_invalid", "成功阶段收据的退出码、错误或产物矛盾"
            )
    elif state == "failed":
        if exit_code == 0 or not isinstance(error, str) or not error.strip():
            raise AutoDLError("training_phase_receipt_invalid", "失败阶段收据的退出码或错误矛盾")
        if output_manifest is not None:
            raise AutoDLError("training_phase_receipt_invalid", "失败阶段收据不应包含产物")
    else:
        raise AutoDLError("training_phase_receipt_invalid", "训练阶段收据状态无效")
    return receipt


def _stage(session: Any, path: str, raw: bytes, expected_sha256: str) -> None:
    if _sha256(raw) != expected_sha256:
        raise AutoDLError("training_runtime_asset_hash_mismatch", "本地训练资产哈希不匹配")
    if session.exists(path):
        if _sha256(session.read_bytes(path)) != expected_sha256:
            raise AutoDLError("remote_upload_hash_mismatch", "远端训练资产已存在但哈希不匹配")
        return
    try:
        session.write_exclusive(path, raw)
    except AutoDLError as error:
        if (
            error.code != "remote_write_conflict"
            or _sha256(session.read_bytes(path)) != expected_sha256
        ):
            raise
    if _sha256(session.read_bytes(path)) != expected_sha256:
        raise AutoDLError("remote_upload_hash_mismatch", "远端训练资产上传后哈希不匹配")


def _experiment(connection: sqlite3.Connection, experiment_id: str) -> sqlite3.Row:
    row = connection.execute(
        "SELECT * FROM mf0_training_experiment WHERE id = ?", (experiment_id,)
    ).fetchone()
    if row is None:
        raise AutoDLError("training_experiment_not_found", "训练实验不存在", status_code=404)
    return row


def _dataset(connection: sqlite3.Connection, dataset_id: str) -> sqlite3.Row:
    row = connection.execute(
        "SELECT * FROM mf0_training_dataset WHERE id = ?", (dataset_id,)
    ).fetchone()
    if row is None:
        raise AutoDLError("training_dataset_not_found", "训练Dataset不存在", status_code=404)
    return row


def _spec(connection: sqlite3.Connection, spec_id: str) -> sqlite3.Row:
    row = connection.execute("SELECT * FROM mf0_training_spec WHERE id = ?", (spec_id,)).fetchone()
    if row is None:
        raise AutoDLError("training_spec_not_found", "训练配置不存在")
    return row


def _phase_attempt_by_task(connection: sqlite3.Connection, task_id: str) -> sqlite3.Row:
    row = connection.execute(
        "SELECT * FROM mf0_training_phase_attempt WHERE remote_task_id = ?", (task_id,)
    ).fetchone()
    if row is None:
        raise AutoDLError(
            "training_phase_attempt_not_found", "训练阶段attempt不存在", status_code=404
        )
    return row


def _replayed_phase_attempt(
    connection: sqlite3.Connection,
    data_home: Path,
    *,
    existing: RemoteTask,
    experiment_id: str,
    phase: str,
    execution_mode: str,
    resume_of_attempt_id: str | None,
) -> tuple[RemoteTask, sqlite3.Row, dict[str, Any], bool]:
    linked = connection.execute(
        "SELECT * FROM mf0_training_phase_attempt WHERE remote_task_id = ?", (existing.id,)
    ).fetchone()
    if (
        linked is None
        or existing.phase != phase
        or existing.attempt_no != linked["attempt_no"]
        or linked["experiment_id"] != experiment_id
        or linked["phase"] != phase
        or linked["execution_mode"] != execution_mode
        or linked["resume_of_attempt_id"] != resume_of_attempt_id
    ):
        raise AutoDLError(
            "request_id_conflict", "request_id已用于其他训练阶段", status_code=409
        )
    plan_raw = _safe_local_child(data_home, linked["plan_relpath"]).read_bytes()
    if _sha256(plan_raw) != linked["plan_sha256"]:
        raise AutoDLError("training_phase_plan_mismatch", "训练阶段plan与冻结记录不一致")
    plan = _json_object(plan_raw, "training_phase_plan_invalid")
    if (
        plan.get("request_id") != existing.request_id
        or plan.get("run_id") != existing.run_id
        or plan.get("experiment_id") != experiment_id
        or plan.get("phase") != phase
        or plan.get("attempt_no") != linked["attempt_no"]
        or plan.get("execution_mode") != execution_mode
        or plan.get("root_sha256") != linked["plan_root_sha256"]
        or plan.get("root_sha256")
        != _sha256(
            canonical_json({key: value for key, value in plan.items() if key != "root_sha256"})
        )
    ):
        raise AutoDLError("training_phase_plan_mismatch", "训练阶段plan与冻结记录不一致")
    return existing, linked, plan, False


def _latest_phase_attempt(
    connection: sqlite3.Connection, experiment_id: str, phase: str
) -> sqlite3.Row | None:
    return connection.execute(
        """
        SELECT * FROM mf0_training_phase_attempt
        WHERE experiment_id = ? AND phase = ? ORDER BY attempt_no DESC LIMIT 1
        """,
        (experiment_id, phase),
    ).fetchone()


def _require_phase_predecessor(
    connection: sqlite3.Connection,
    *,
    experiment_id: str,
    phase: str,
    resume_of_attempt_id: str | None,
) -> None:
    if resume_of_attempt_id is not None:
        return
    index = PHASES.index(phase)
    if index == 0:
        prior = connection.execute(
            "SELECT 1 FROM mf0_training_phase_attempt WHERE experiment_id = ? LIMIT 1",
            (experiment_id,),
        ).fetchone()
        if prior is not None:
            raise AutoDLError(
                "training_phase_order_invalid",
                "基础模型获取只能作为流水线第一阶段",
                status_code=409,
            )
        return
    predecessor = _latest_phase_attempt(connection, experiment_id, PHASES[index - 1])
    if predecessor is None:
        raise AutoDLError(
            "training_phase_predecessor_required",
            f"必须先完成阶段：{PHASES[index - 1]}",
            status_code=409,
        )
    predecessor_task = get_remote_task(connection, str(predecessor["remote_task_id"]))
    if predecessor_task.state != "succeeded":
        raise AutoDLError(
            "training_phase_predecessor_incomplete",
            f"前置阶段尚未成功：{PHASES[index - 1]}",
            status_code=409,
        )


def recover_stale_training_experiments(connection: sqlite3.Connection) -> int:
    """Reproject aggregate state after a local controller restart.

    Remote phases keep running independently under tmux.  The local database can
    therefore legitimately retain ``running_phase``; this function only repairs
    an impossible aggregate where no active remote task remains.
    """

    rows = connection.execute(
        """
        SELECT experiment.id
        FROM mf0_training_experiment AS experiment
        WHERE experiment.state = 'running_phase'
          AND NOT EXISTS (
              SELECT 1
              FROM mf0_training_phase_attempt AS attempt
              JOIN autodl_remote_task AS task ON task.id = attempt.remote_task_id
              WHERE attempt.experiment_id = experiment.id
                AND task.state IN (
                    'queued', 'submitting', 'running', 'remote_unknown', 'cancelling'
                )
          )
        """
    ).fetchall()
    if not rows:
        return 0
    connection.execute("BEGIN IMMEDIATE")
    try:
        for row in rows:
            connection.execute(
                """
                UPDATE mf0_training_experiment SET state = 'pipeline_failed'
                WHERE id = ? AND state = 'running_phase'
                """,
                (row["id"],),
            )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return len(rows)


def _resume_fingerprint(
    *,
    dataset: sqlite3.Row,
    experiment: sqlite3.Row,
    spec: sqlite3.Row,
    resume_checkpoint_manifest_root_sha256: str | None,
) -> str:
    toolchain = load_toolchain_lock()
    normalized = json.loads(str(spec["normalized_json"]))
    distributed = str(normalized.get("deepspeed", "none"))
    distributed_mode = "none" if distributed == "none" else "deepspeed"
    return _sha256(
        canonical_json(
            {
                "schema": "model-factory-mf0-resume-fingerprint/v1",
                "dataset_schema": DATASET_SCHEMA,
                "dataset_root_sha256": dataset["root_sha256"],
                "split_root_sha256": dataset["split_root_sha256"],
                "training_config_sha256": spec["spec_sha256"],
                "base_revision": experiment["base_revision"],
                "llamafactory_revision": toolchain["components"]["llama_factory"]["revision"],
                "toolchain_lock_sha256": experiment["toolchain_lock_sha256"],
                "seed": normalized["seed"],
                "world_size": normalized["world_size"],
                "distributed_mode": distributed_mode,
                "distributed_config_sha256": None,
                "resume_checkpoint_manifest_root_sha256": (
                    resume_checkpoint_manifest_root_sha256
                ),
            }
        )
    )


def _remote_paths(experiment_id: str, phase: str, attempt_no: int) -> dict[str, str]:
    experiment_root = f"experiments/{experiment_id}"
    # The Linux runner intentionally accepts task directories only below jobs/;
    # durable experiment inputs/outputs remain in their own immutable generation.
    attempt_root = f"jobs/{experiment_id}-{phase}-{attempt_no}"
    return {
        "experiment_root": experiment_root,
        "task_root": attempt_root,
        "plan": f"{attempt_root}/spec/phase-plan.json",
        "runner": f"{attempt_root}/mf0_qlora_runtime.py",
        "dataset_manifest": f"{experiment_root}/inputs/dataset/manifest.json",
        "engine_jsonl": f"{experiment_root}/inputs/dataset/train.jsonl",
        "validation_jsonl": f"{experiment_root}/inputs/dataset/validation.jsonl",
        "dataset_info": f"{experiment_root}/inputs/dataset/dataset_info.json",
        "yaml": f"{attempt_root}/spec/llamafactory.yaml",
        "base_model": f"{experiment_root}/work/base-model",
        "checkpoint_root": f"{experiment_root}/work/checkpoints",
        "adapter_output": f"{experiment_root}/outputs/adapter",
        "merged_output": f"{experiment_root}/outputs/merged-model",
        "base_gguf": f"{experiment_root}/outputs/gguf/base-f16.gguf",
        "base_quantized_gguf": f"{experiment_root}/outputs/gguf/base-q4-k-m.gguf",
        "merged_gguf": f"{experiment_root}/outputs/gguf/merged-f16.gguf",
        "quantized_gguf": f"{experiment_root}/outputs/gguf/merged-q4-k-m.gguf",
        "smoke_output": f"{experiment_root}/outputs/reports/gguf-smoke.json",
    }


def _render_runtime_yaml(
    *,
    normalized: dict[str, Any],
    experiment: sqlite3.Row,
    paths: dict[str, str],
    resume_checkpoint_relpath: str | None,
) -> bytes:
    def value(item: Any) -> str:
        if isinstance(item, bool):
            return "true" if item else "false"
        if isinstance(item, int):
            return str(item)
        if isinstance(item, list):
            return "[" + ", ".join(json.dumps(entry, ensure_ascii=False) for entry in item) + "]"
        return json.dumps(item, ensure_ascii=False)

    payload = {
        **normalized,
        "model_name_or_path": f"{REMOTE_ROOT}/{paths['base_model']}",
        "stage": "sft",
        "do_train": True,
        "finetuning_type": "lora",
        "quantization_bit": 4,
        "quantization_method": "bitsandbytes",
        "dataset": "mf0_book_atom_train",
        "eval_dataset": "mf0_book_atom_validation",
        "dataset_dir": f"{REMOTE_ROOT}/{PurePosixPath(paths['engine_jsonl']).parent}",
        "output_dir": f"{REMOTE_ROOT}/{paths['adapter_output']}",
        "use_v1": False,
    }
    payload.pop("engine", None)
    payload.pop("deepspeed", None) if normalized.get("deepspeed") == "none" else None
    if resume_checkpoint_relpath is not None:
        payload["resume_from_checkpoint"] = f"{REMOTE_ROOT}/{resume_checkpoint_relpath}"
    return ("\n".join(f"{key}: {value(payload[key])}" for key in sorted(payload)) + "\n").encode()


def _render_merge_yaml(
    *, normalized: dict[str, Any], experiment: sqlite3.Row, paths: dict[str, str]
) -> bytes:
    def value(item: Any) -> str:
        if isinstance(item, bool):
            return "true" if item else "false"
        return json.dumps(item, ensure_ascii=False) if isinstance(item, str) else str(item)

    payload = {
        "model_name_or_path": f"{REMOTE_ROOT}/{paths['base_model']}",
        "adapter_name_or_path": f"{REMOTE_ROOT}/{paths['adapter_output']}",
        "template": normalized["template"],
        "finetuning_type": "lora",
        "export_dir": f"{REMOTE_ROOT}/{paths['merged_output']}",
        "export_size": 2,
        "export_device": "cpu",
        "export_legacy_format": False,
        "use_v1": False,
    }
    return ("\n".join(f"{key}: {value(payload[key])}" for key in sorted(payload)) + "\n").encode()


def _plan_assets(
    connection: sqlite3.Connection,
    data_home: Path,
    *,
    experiment: sqlite3.Row,
    phase: str,
    attempt_no: int,
    request_id: str,
    run_id: str,
    resume_checkpoint_relpath: str | None,
    resume_checkpoint_manifest_root_sha256: str | None,
    execution_mode: str,
) -> tuple[dict[str, Any], dict[str, bytes], str]:
    dataset = _dataset(connection, str(experiment["dataset_id"]))
    spec = _spec(connection, str(experiment["spec_id"]))
    normalized = json.loads(str(spec["normalized_json"]))
    paths = _remote_paths(str(experiment["id"]), phase, attempt_no)
    manifest = _safe_local_child(data_home, dataset["manifest_relpath"]).read_bytes()
    if _sha256(manifest) != dataset["manifest_sha256"]:
        raise AutoDLError("training_dataset_snapshot_invalid", "冻结manifest哈希不匹配")
    engine_jsonl = _safe_local_child(data_home, dataset["engine_jsonl_relpath"]).read_bytes()
    if _sha256(engine_jsonl) != dataset["engine_jsonl_sha256"]:
        raise AutoDLError("training_dataset_snapshot_invalid", "冻结train JSONL哈希不匹配")
    snapshot_path = _safe_local_child(data_home, dataset["snapshot_relpath"])
    snapshot_raw = snapshot_path.read_bytes()
    if _sha256(snapshot_raw) != dataset["snapshot_sha256"]:
        raise AutoDLError("training_dataset_snapshot_invalid", "冻结snapshot哈希不匹配")
    try:
        snapshot = json.loads(snapshot_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise AutoDLError(
            "training_dataset_snapshot_invalid", "冻结snapshot不是有效JSON"
        ) from error
    validation_path = _safe_local_child(
        snapshot_path.parent, snapshot.get("validation_jsonl_relpath")
    )
    validation_jsonl = validation_path.read_bytes()
    if _sha256(validation_jsonl) != snapshot["validation_jsonl_sha256"]:
        raise AutoDLError("training_dataset_snapshot_invalid", "冻结validation JSONL哈希不匹配")
    dataset_info = _safe_local_child(data_home, dataset["dataset_info_relpath"]).read_bytes()
    if _sha256(dataset_info) != dataset["dataset_info_sha256"]:
        raise AutoDLError("training_dataset_snapshot_invalid", "冻结dataset_info哈希不匹配")
    yaml = (
        _render_merge_yaml(normalized=normalized, experiment=experiment, paths=paths)
        if phase == "merge_lora"
        else _render_runtime_yaml(
            normalized=normalized,
            experiment=experiment,
            paths=paths,
            resume_checkpoint_relpath=resume_checkpoint_relpath,
        )
    )
    yaml_hash = _sha256(yaml)
    toolchain = load_toolchain_lock()
    fingerprint = _resume_fingerprint(
        dataset=dataset,
        experiment=experiment,
        spec=spec,
        resume_checkpoint_manifest_root_sha256=resume_checkpoint_manifest_root_sha256,
    )
    plan_without_root: dict[str, Any] = {
        "schema": PLAN_SCHEMA,
        "request_id": request_id,
        "run_id": run_id,
        "experiment_id": experiment["id"],
        "phase": phase,
        "attempt_no": attempt_no,
        "execution_mode": execution_mode,
        "resume_fingerprint_sha256": fingerprint,
        "dataset": {
            "schema": DATASET_SCHEMA,
            "id": dataset["id"],
            "root_sha256": dataset["root_sha256"],
            "manifest_sha256": dataset["manifest_sha256"],
            "split_root_sha256": dataset["split_root_sha256"],
            "manifest_relpath": paths["dataset_manifest"],
            "engine_jsonl_relpath": paths["engine_jsonl"],
            "engine_jsonl_sha256": dataset["engine_jsonl_sha256"],
            "validation_jsonl_relpath": paths["validation_jsonl"],
            "validation_jsonl_sha256": snapshot["validation_jsonl_sha256"],
            "dataset_info_relpath": paths["dataset_info"],
            "dataset_info_sha256": dataset["dataset_info_sha256"],
        },
        "training_spec": {
            "id": spec["id"],
            "config_sha256": spec["spec_sha256"],
            "yaml_sha256": yaml_hash,
            "yaml_relpath": paths["yaml"],
        },
        "base_model": {
            "repository": experiment["base_repository"],
            "revision": experiment["base_revision"],
            "local_relpath": paths["base_model"],
        },
        "toolchain": {
            "toolchain_lock_sha256": experiment["toolchain_lock_sha256"],
            "llamafactory_revision": toolchain["components"]["llama_factory"]["revision"],
            "llama_cpp_revision": toolchain["components"]["llama_cpp"]["revision"],
        },
        "paths": {
            key: paths[key]
            for key in (
                "checkpoint_root",
                "adapter_output",
                "merged_output",
                "base_gguf",
                "base_quantized_gguf",
                "merged_gguf",
                "quantized_gguf",
                "smoke_output",
            )
        },
        "runtime": {
            "seed": normalized["seed"],
            "world_size": normalized["world_size"],
            "distributed_mode": "none"
            if normalized.get("deepspeed") == "none"
            else "deepspeed",
            "distributed_config_sha256": None,
            "gguf_outtype": "bf16" if normalized.get("bf16") else "f16",
            "quantization": "Q4_K_M",
            "smoke_prompt": "请从下面中文小说片段中提取一条可逐字回查的原子信息。",
            "smoke_tokens": 64,
            "resume_checkpoint_relpath": resume_checkpoint_relpath,
            "resume_checkpoint_manifest_root_sha256": (
                resume_checkpoint_manifest_root_sha256
            ),
        },
    }
    plan = {
        **plan_without_root,
        "root_sha256": _sha256(canonical_json(plan_without_root)),
    }
    plan_raw = _line(plan)
    return (
        plan,
        {
            paths["plan"]: plan_raw,
            paths["runner"]: qlora_runtime_runner_path().read_bytes(),
            paths["dataset_manifest"]: manifest,
            paths["engine_jsonl"]: engine_jsonl,
            paths["validation_jsonl"]: validation_jsonl,
            paths["dataset_info"]: dataset_info,
            paths["yaml"]: yaml,
        },
        _sha256(plan_raw),
    )


def create_phase_attempt(
    connection: sqlite3.Connection,
    data_home: Path,
    *,
    experiment_id: str,
    phase: str,
    execution_mode: Literal["stepwise", "automatic"],
    request_id: str,
    resume_of_attempt_id: str | None = None,
) -> tuple[RemoteTask, sqlite3.Row, dict[str, Any], bool]:
    if phase not in PHASES or execution_mode not in EXECUTION_MODES:
        raise AutoDLError("training_phase_invalid", "训练阶段或执行模式无效")
    plan_path: Path | None = None
    published_plan = False
    try:
        connection.execute("BEGIN IMMEDIATE")
        experiment = _experiment(connection, experiment_id)
        existing = find_remote_task_by_request(connection, request_id)
        if existing is not None:
            replayed = _replayed_phase_attempt(
                connection,
                data_home,
                existing=existing,
                experiment_id=experiment_id,
                phase=phase,
                execution_mode=execution_mode,
                resume_of_attempt_id=resume_of_attempt_id,
            )
            connection.commit()
            return replayed
        if experiment["state"] not in {"frozen", "awaiting_user", "pipeline_failed"}:
            raise AutoDLError(
                "training_experiment_state_invalid", "训练实验当前不可提交阶段", status_code=409
            )
        _require_phase_predecessor(
            connection,
            experiment_id=experiment_id,
            phase=phase,
            resume_of_attempt_id=resume_of_attempt_id,
        )
        latest = _latest_phase_attempt(connection, experiment_id, phase)
        if latest is not None and resume_of_attempt_id is None:
            raise AutoDLError("training_phase_attempt_exists", "该阶段已有attempt", status_code=409)
        if resume_of_attempt_id is not None:
            if phase != "train_qlora" or latest is None or latest["id"] != resume_of_attempt_id:
                raise AutoDLError(
                    "training_resume_invalid", "续训只能绑定最新训练attempt", status_code=409
                )
            prior_task = get_remote_task(connection, str(latest["remote_task_id"]))
            if prior_task.state != "resume_available":
                raise AutoDLError(
                    "training_resume_unavailable",
                    "最新训练attempt没有可用checkpoint",
                    status_code=409,
                )
            checkpoint = connection.execute(
                """
                SELECT * FROM mf0_training_checkpoint
                WHERE phase_attempt_id = ? AND state = 'complete'
                ORDER BY step DESC LIMIT 1
                """,
                (latest["id"],),
            ).fetchone()
            if checkpoint is None:
                raise AutoDLError(
                    "training_checkpoint_missing", "可续训checkpoint未登记", status_code=409
                )
            resume_relpath = str(checkpoint["checkpoint_relpath"])
            resume_checkpoint_manifest_root_sha256 = str(checkpoint["checkpoint_sha256"])
            if checkpoint["resume_fingerprint_sha256"] != latest["input_fingerprint"]:
                raise AutoDLError(
                    "training_checkpoint_fingerprint_mismatch",
                    "checkpoint与原训练身份不匹配",
                    status_code=409,
                )
            attempt_no = int(latest["attempt_no"]) + 1
        else:
            resume_relpath = None
            resume_checkpoint_manifest_root_sha256 = None
            attempt_no = 1
        task_id = f"remote-task-{uuid.uuid4().hex}"
        run_id = f"mf0-{phase}-{uuid.uuid4().hex}"
        plan, assets, plan_sha256 = _plan_assets(
            connection,
            data_home,
            experiment=experiment,
            phase=phase,
            attempt_no=attempt_no,
            request_id=request_id,
            run_id=run_id,
            resume_checkpoint_relpath=resume_relpath,
            resume_checkpoint_manifest_root_sha256=resume_checkpoint_manifest_root_sha256,
            execution_mode=execution_mode,
        )
        # The database fingerprint remains the checkpoint-independent compatibility
        # identity so the immutable resume lineage can prove the same Dataset/config/base.
        # The phase plan's resume_fingerprint additionally binds the selected checkpoint.
        fingerprint = _resume_fingerprint(
            dataset=_dataset(connection, str(experiment["dataset_id"])),
            experiment=experiment,
            spec=_spec(connection, str(experiment["spec_id"])),
            resume_checkpoint_manifest_root_sha256=None,
        )
        runner_hash = sha256_file(qlora_runtime_runner_path())
        local_dir = data_home / "workspace" / "autodl" / "remote-tasks" / task_id
        plan_path = local_dir / "phase-plan.json"
        attempt_id = f"training-phase-attempt-{uuid.uuid4().hex}"
        queue_seq = next_remote_task_queue_seq(connection, str(experiment["profile_id"]))
        connection.execute(
            """
            INSERT INTO autodl_remote_task(
                id, profile_id, phase, attempt_no, request_id, run_id, input_fingerprint,
                state, queue_seq, runner_sha256, toolchain_lock_sha256, remote_relpath
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)
            """,
            (
                task_id,
                experiment["profile_id"],
                phase,
                attempt_no,
                request_id,
                run_id,
                fingerprint,
                queue_seq,
                runner_hash,
                experiment["toolchain_lock_sha256"],
                _remote_paths(experiment_id, phase, attempt_no)["task_root"],
            ),
        )
        connection.execute(
            """
            INSERT INTO mf0_training_phase_attempt(
                id, experiment_id, remote_task_id, phase, attempt_no, resume_of_attempt_id,
                input_fingerprint, execution_mode, plan_relpath, plan_sha256, plan_root_sha256
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                attempt_id,
                experiment_id,
                task_id,
                phase,
                attempt_no,
                resume_of_attempt_id,
                fingerprint,
                execution_mode,
                plan_path.relative_to(data_home).as_posix(),
                plan_sha256,
                plan["root_sha256"],
            ),
        )
        connection.execute(
            "UPDATE mf0_training_experiment SET state = 'running_phase' WHERE id = ?",
            (experiment_id,),
        )
        # The request ticket and its attempt now belong to this transaction. Publish only
        # after that ownership is fixed; a rollback removes the just-published private plan.
        plan_existed = plan_path.exists()
        _write_nonreplace(
            plan_path, assets[_remote_paths(experiment_id, phase, attempt_no)["plan"]]
        )
        published_plan = not plan_existed
        connection.commit()
    except BaseException:
        connection.rollback()
        if published_plan and plan_path is not None:
            plan_path.unlink(missing_ok=True)
            try:
                plan_path.parent.rmdir()
            except OSError:
                pass
        raise
    return (
        get_remote_task(connection, task_id),
        _phase_attempt_by_task(connection, task_id),
        plan,
        True,
    )


def _attempt_assets(
    connection: sqlite3.Connection, data_home: Path, task: RemoteTask
) -> tuple[sqlite3.Row, sqlite3.Row, dict[str, Any], dict[str, bytes], str]:
    attempt = _phase_attempt_by_task(connection, task.id)
    experiment = _experiment(connection, str(attempt["experiment_id"]))
    resume_checkpoint = (
        connection.execute(
            """
            SELECT checkpoint_relpath, checkpoint_sha256 FROM mf0_training_checkpoint
            WHERE phase_attempt_id = ? AND state = 'complete' ORDER BY step DESC LIMIT 1
            """,
            (attempt["resume_of_attempt_id"],),
        ).fetchone()
        if attempt["resume_of_attempt_id"] is not None
        else None
    )
    if attempt["resume_of_attempt_id"] is not None and resume_checkpoint is None:
        raise AutoDLError("training_checkpoint_missing", "可续训checkpoint未登记", status_code=409)
    plan, assets, plan_sha256 = _plan_assets(
        connection,
        data_home,
        experiment=experiment,
        phase=str(attempt["phase"]),
        attempt_no=int(attempt["attempt_no"]),
        request_id=task.request_id,
        run_id=task.run_id,
        resume_checkpoint_relpath=(
            str(resume_checkpoint["checkpoint_relpath"])
            if resume_checkpoint is not None
            else None
        ),
        resume_checkpoint_manifest_root_sha256=(
            str(resume_checkpoint["checkpoint_sha256"])
            if resume_checkpoint is not None
            else None
        ),
        execution_mode=str(attempt["execution_mode"]),
    )
    if plan_sha256 != attempt["plan_sha256"] or plan["root_sha256"] != attempt["plan_root_sha256"]:
        raise AutoDLError("training_phase_plan_mismatch", "训练阶段plan与冻结记录不一致")
    return attempt, experiment, plan, assets, plan_sha256


def project_remote_training_events(
    *,
    connection: sqlite3.Connection,
    data_home: Path,
    backend: SshBackend,
    profile: RemoteProfile,
    secret: str | None,
    known_hosts_path: Path,
    task: RemoteTask,
) -> dict[str, Any]:
    attempt, experiment, plan, _assets, _plan_sha256 = _attempt_assets(connection, data_home, task)
    del experiment, plan
    paths = _remote_paths(str(attempt["experiment_id"]), task.phase, int(attempt["attempt_no"]))
    remote_relpath = f"{paths['task_root']}/logs/events.jsonl"
    remote_path = f"{REMOTE_ROOT}/{remote_relpath}"
    cursor = connection.execute(
        "SELECT * FROM mf0_training_log_cursor WHERE phase_attempt_id = ?",
        (attempt["id"],),
    ).fetchone()
    if cursor is None:
        connection.execute(
            """
            INSERT INTO mf0_training_log_cursor(
                phase_attempt_id, remote_task_id, remote_relpath
            ) VALUES (?, ?, ?)
            """,
            (attempt["id"], task.id, remote_relpath),
        )
        connection.commit()
        cursor = connection.execute(
            "SELECT * FROM mf0_training_log_cursor WHERE phase_attempt_id = ?",
            (attempt["id"],),
        ).fetchone()
    assert cursor is not None
    session = None
    try:
        session = backend.connect(profile, secret=secret, known_hosts_path=known_hosts_path)
        if ensure_instance_marker(session, profile.instance_marker) != profile.instance_marker:
            raise AutoDLError(
                "instance_marker_changed", "AutoDL instance marker changed", status_code=409
            )
        if not session.exists(remote_path, after_launch=True):
            return {
                "schema": TRAINING_EVENT_PROJECTION_SCHEMA,
                "task_id": task.id,
                "attempt_id": attempt["id"],
                "available": False,
                "generation": cursor["generation"],
                "offset": cursor["offset"],
                "observed_size": cursor["observed_size"],
                "eof": True,
                "last_chunk_sha256": cursor["last_chunk_sha256"],
                "projection": {
                    "latest_step": cursor["latest_step"],
                    "latest_loss": cursor["latest_loss"],
                    "peak_vram_bytes": cursor["peak_vram_bytes"],
                },
                "events": [],
            }
        size = session.stat_size(remote_path)
        generation = int(cursor["generation"])
        offset = int(cursor["offset"])
        last_sequence = int(cursor["last_sequence"])
        latest_step = cursor["latest_step"]
        latest_loss = cursor["latest_loss"]
        peak_vram = cursor["peak_vram_bytes"]
        prefix_size = int(cursor["prefix_size"])
        prefix_sha256 = cursor["prefix_sha256"]
        replaced = size < int(cursor["observed_size"])
        if not replaced and prefix_size:
            if size < prefix_size:
                replaced = True
            else:
                replaced = _sha256(session.read_range(remote_path, 0, prefix_size)) != prefix_sha256
        if replaced:
            generation += 1
            offset = 0
            last_sequence = 0
            latest_step = latest_loss = peak_vram = None
            prefix_size = 0
            prefix_sha256 = None
        if prefix_size == 0 and size:
            prefix_size = min(size, 4096)
            prefix_sha256 = _sha256(session.read_range(remote_path, 0, prefix_size))
        read_length = min(max(0, size - offset), TRAINING_EVENT_READ_LIMIT)
        raw = session.read_range(remote_path, offset, read_length) if read_length else b""
        newline = raw.rfind(b"\n")
        if newline < 0 and len(raw) > TRAINING_EVENT_LINE_LIMIT:
            raise AutoDLError(
                "training_events_invalid", "structured training event line exceeds the bound"
            )
        if read_length == TRAINING_EVENT_READ_LIMIT and newline < 0:
            raise AutoDLError(
                "training_events_invalid", "structured training event exceeds the read bound"
            )
        accepted = raw[: newline + 1] if newline >= 0 else b""
        events: list[dict[str, Any]] = []
        sequence = last_sequence
        if accepted:
            for line in accepted.splitlines():
                if not line or len(line) > TRAINING_EVENT_LINE_LIMIT:
                    raise AutoDLError(
                        "training_events_invalid", "structured training event line is invalid"
                    )
                try:
                    value = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError) as error:
                    raise AutoDLError(
                        "training_events_invalid", "structured training event JSON is invalid"
                    ) from error
                sequence += 1
                event = _training_event(value, phase=task.phase, expected_sequence=sequence)
                events.append(event)
                if event["step"] is not None:
                    latest_step = event["step"]
                if event["loss"] is not None:
                    latest_loss = event["loss"]
                if event["peak_vram_bytes"] is not None:
                    peak_vram = max(int(peak_vram or 0), int(event["peak_vram_bytes"]))
        next_offset = offset + len(accepted)
        chunk_sha256 = _sha256(accepted) if accepted else cursor["last_chunk_sha256"]
        connection.execute(
            """
            UPDATE mf0_training_log_cursor
            SET generation=?, offset=?, observed_size=?, last_sequence=?, prefix_size=?,
                prefix_sha256=?, last_chunk_sha256=?, latest_step=?, latest_loss=?,
                peak_vram_bytes=?, updated_at=?
            WHERE phase_attempt_id=?
            """,
            (
                generation,
                next_offset,
                size,
                sequence,
                prefix_size,
                prefix_sha256,
                chunk_sha256,
                latest_step,
                latest_loss,
                peak_vram,
                _now(),
                attempt["id"],
            ),
        )
        connection.commit()
        return {
            "schema": TRAINING_EVENT_PROJECTION_SCHEMA,
            "task_id": task.id,
            "attempt_id": attempt["id"],
            "available": True,
            "generation": generation,
            "offset": next_offset,
            "observed_size": size,
            "eof": next_offset >= size,
            "last_chunk_sha256": chunk_sha256,
            "projection": {
                "latest_step": latest_step,
                "latest_loss": latest_loss,
                "peak_vram_bytes": peak_vram,
            },
            "events": events,
        }
    finally:
        if session is not None:
            session.close()


def submit_phase_task(
    *,
    connection: sqlite3.Connection,
    data_home: Path,
    backend: SshBackend,
    profile: RemoteProfile,
    secret: str | None,
    known_hosts_path: Path,
    task: RemoteTask,
) -> RemoteTask:
    if task.phase not in PHASES:
        raise AutoDLError("remote_task_phase_mismatch", "远程任务不是训练阶段")
    if task.state in {"running", "succeeded", "failed"}:
        return task
    if task.state == "queued" and not remote_task_queue_status(connection, task.id)["claimable"]:
        return task
    attempt, _experiment_row, plan, assets, plan_sha256 = _attempt_assets(
        connection, data_home, task
    )
    previous = task.state
    task = transition_remote_task(
        connection,
        task.id,
        expected_state=previous,
        state="submitting",
        increment_attempt=previous in {"submitting", "remote_unknown"},
    )
    paths = _remote_paths(str(attempt["experiment_id"]), task.phase, int(attempt["attempt_no"]))
    session = None
    try:
        session = backend.connect(profile, secret=secret, known_hosts_path=known_hosts_path)
        if ensure_instance_marker(session, profile.instance_marker) != profile.instance_marker:
            raise AutoDLError("instance_marker_changed", "AutoDL实例marker变化", status_code=409)
        session.mkdir_p(f"{REMOTE_ROOT}/{paths['task_root']}")
        for relpath, raw in assets.items():
            _stage(session, f"{REMOTE_ROOT}/{relpath}", raw, _sha256(raw))
        runtime = remote_runtime_paths(task.toolchain_lock_sha256)
        command = " ".join(
            map(
                shlex.quote,
                [
                    runtime["python"],
                    f"{REMOTE_ROOT}/{paths['runner']}",
                    "submit",
                    "--workspace",
                    REMOTE_ROOT,
                    "--task-dir",
                    f"{REMOTE_ROOT}/{paths['task_root']}",
                    "--plan",
                    f"{REMOTE_ROOT}/{paths['plan']}",
                    "--expected-plan-sha256",
                    plan_sha256,
                    "--expected-runner-sha256",
                    task.runner_sha256,
                ],
            )
        )
        result = session.run(command, timeout=120.0)
        receipt_path = f"{REMOTE_ROOT}/{paths['task_root']}/receipts/submission.json"
        if not session.exists(receipt_path):
            raise AutoDLError(
                "training_submission_invalid", "远端缺少正式提交收据"
            )
        raw = session.read_bytes(receipt_path)
        if raw != result.stdout:
            raise AutoDLError(
                "training_submission_invalid", "正式提交收据与命令输出不一致"
            )
        _validate_submission_receipt(
            raw,
            task=task,
            attempt=attempt,
            plan=plan,
            plan_sha256=plan_sha256,
            paths=paths,
            exit_code=result.exit_code,
        )
        local_dir = data_home / "workspace" / "autodl" / "remote-tasks" / task.id
        receipt_hash = _write_nonreplace(local_dir / "submission-receipt.json", raw)
        return transition_remote_task(
            connection,
            task.id,
            expected_state="submitting",
            state="running",
            submission_receipt_relpath=(local_dir / "submission-receipt.json")
            .relative_to(data_home)
            .as_posix(),
            submission_receipt_sha256=receipt_hash,
        )
    except (OSError, AutoDLError) as error:
        code = error.code if isinstance(error, AutoDLError) else "remote_unknown"
        target = "remote_unknown" if code == "remote_unknown" else "failed"
        try:
            result = transition_remote_task(
                connection,
                task.id,
                expected_state="submitting",
                state=target,
                error_code=code,
            )
            if target == "failed":
                connection.execute(
                    "UPDATE mf0_training_experiment SET state = 'pipeline_failed' WHERE id = ?",
                    (attempt["experiment_id"],),
                )
                connection.commit()
            return result
        except AutoDLError as conflict:
            if conflict.code == "remote_task_state_conflict":
                return get_remote_task(connection, task.id)
            raise
    finally:
        if session is not None:
            session.close()


def _checkpoint_from_payload(
    connection: sqlite3.Connection,
    *,
    attempt: sqlite3.Row,
    plan: dict[str, Any],
    payload: object,
) -> None:
    if payload is None:
        return
    if not isinstance(payload, dict):
        raise AutoDLError("training_checkpoint_receipt_invalid", "checkpoint收据无效")
    step, relpath, manifest = payload.get("step"), payload.get("relpath"), payload.get("manifest")
    if (
        not isinstance(step, int)
        or step < 0
        or not isinstance(relpath, str)
        or not isinstance(manifest, dict)
    ):
        raise AutoDLError("training_checkpoint_receipt_invalid", "checkpoint收据无效")
    checkpoint_relpath = _safe_remote_relpath(
        relpath, code="training_checkpoint_receipt_invalid"
    )
    expected_checkpoint = (
        PurePosixPath(plan["paths"]["checkpoint_root"]) / f"checkpoint-{step}"
    ).as_posix()
    if checkpoint_relpath != expected_checkpoint:
        raise AutoDLError(
            "training_checkpoint_receipt_invalid", "checkpoint路径不属于当前训练attempt"
        )
    manifest_root = _validated_checkpoint_manifest_root(manifest)
    checkpoint_id = f"training-checkpoint-{manifest_root[:24]}"
    connection.execute(
        """
        INSERT OR IGNORE INTO mf0_training_checkpoint(
            id, phase_attempt_id, step, checkpoint_relpath, checkpoint_sha256,
            resume_fingerprint_sha256, state
        ) VALUES (?, ?, ?, ?, ?, ?, 'complete')
        """,
        (
            checkpoint_id,
            attempt["id"],
            step,
            checkpoint_relpath,
            manifest_root,
            attempt["input_fingerprint"],
        ),
    )


def _validated_checkpoint_manifest_root(manifest: dict[str, Any]) -> str:
    if set(manifest) != {"schema", "files", "root_sha256"}:
        raise AutoDLError("training_checkpoint_receipt_invalid", "checkpoint manifest字段无效")
    if manifest.get("schema") != CHECKPOINT_MANIFEST_SCHEMA:
        raise AutoDLError("training_checkpoint_receipt_invalid", "checkpoint manifest版本无效")
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise AutoDLError("training_checkpoint_receipt_invalid", "checkpoint manifest成员无效")
    names: list[str] = []
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "size", "sha256"}:
            raise AutoDLError("training_checkpoint_receipt_invalid", "checkpoint manifest成员无效")
        name, size, sha256 = item["path"], item["size"], item["sha256"]
        if (
            not isinstance(name, str)
            or not name
            or "/" in name
            or "\\" in name
            or not isinstance(size, int)
            or isinstance(size, bool)
            or size < 0
            or not _is_sha256(sha256)
        ):
            raise AutoDLError("training_checkpoint_receipt_invalid", "checkpoint manifest成员无效")
        names.append(name)
    if names != sorted(names) or len(names) != len(set(names)):
        raise AutoDLError("training_checkpoint_receipt_invalid", "checkpoint manifest顺序无效")
    required = {
        "trainer_state.json",
        "optimizer.pt",
        "scheduler.pt",
        "adapter_config.json",
        "adapter_model.safetensors",
    }
    rng = {name for name in names if name.startswith("rng_state") and name.endswith(".pth")}
    if set(names) != required | rng or not rng:
        raise AutoDLError("training_checkpoint_receipt_invalid", "checkpoint manifest不完整")
    root = manifest.get("root_sha256")
    expected = _sha256(canonical_json({"schema": CHECKPOINT_MANIFEST_SCHEMA, "files": files}))
    if root != expected:
        raise AutoDLError("training_checkpoint_receipt_invalid", "checkpoint manifest root不匹配")
    return expected


def _register_remote_artifacts(
    connection: sqlite3.Connection,
    *,
    experiment_id: str,
    attempt: sqlite3.Row,
    manifest: object,
) -> None:
    if not isinstance(manifest, dict) or set(manifest) != {
        "schema",
        "experiment_id",
        "phase",
        "plan_root_sha256",
        "artifacts",
        "root_sha256",
    }:
        raise AutoDLError("training_artifact_manifest_invalid", "训练产物manifest无效")
    if (
        manifest.get("schema") != "model-factory-mf0-runtime-artifact-manifest/v1"
        or manifest.get("experiment_id") != experiment_id
        or manifest.get("phase") != attempt["phase"]
        or manifest.get("plan_root_sha256") != attempt["plan_root_sha256"]
        or not _is_sha256(manifest.get("root_sha256"))
    ):
        raise AutoDLError("training_artifact_manifest_invalid", "训练产物manifest身份无效")
    without_root = {key: value for key, value in manifest.items() if key != "root_sha256"}
    if _sha256(canonical_json(without_root)) != manifest["root_sha256"]:
        raise AutoDLError("training_artifact_manifest_invalid", "训练产物manifest根哈希无效")
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        raise AutoDLError("training_artifact_manifest_invalid", "训练产物manifest为空")
    # The downloaded HF base is an immutable input/cache generation, not a Model Factory
    # output artifact.  The runner still emits it so the acquire phase has a closed-world
    # success receipt, but it must not enter the deliverable artifact/download tables.
    ignored_roles = {"base_hf"}
    kind_map = {
        "adapter": ("adapter", "safetensors", None, "merged"),
        "merged_hf": ("merged_model", "huggingface", None, "merged"),
        "base_gguf_f16_bf16": ("gguf_f16", "gguf", "F16_BF16", "base"),
        "merged_gguf_f16_bf16": ("gguf_f16", "gguf", "F16_BF16", "merged"),
        "base_gguf_q4_k_m": ("gguf_q4_k_m", "gguf", "Q4_K_M", "base"),
        "merged_gguf_q4_k_m": ("gguf_q4_k_m", "gguf", "Q4_K_M", "merged"),
        "smoke_output": ("report", "json", None, "merged"),
    }
    seen_roles: set[str] = set()
    seen_paths: set[str] = set()
    for item in artifacts:
        if not isinstance(item, dict) or set(item) != {
            "role",
            "relpath",
            "kind",
            "size",
            "sha256",
            "files",
        }:
            raise AutoDLError("training_artifact_manifest_invalid", "训练产物kind无效")
        role = item.get("role")
        relpath = _safe_artifact_remote_relpath(
            item.get("relpath"),
            experiment_id=experiment_id,
            code="training_artifact_manifest_invalid",
        )
        if role in seen_roles or relpath in seen_paths:
            raise AutoDLError("training_artifact_manifest_invalid", "训练产物身份重复")
        seen_roles.add(str(role))
        seen_paths.add(relpath)
        if (
            not isinstance(item.get("size"), int)
            or isinstance(item.get("size"), bool)
            or item["size"] <= 0
            or not _is_sha256(item.get("sha256"))
        ):
            raise AutoDLError("training_artifact_manifest_invalid", "训练产物身份无效")
        if item.get("kind") == "file":
            if item.get("files") is not None:
                raise AutoDLError("training_artifact_manifest_invalid", "文件产物成员无效")
        elif item.get("kind") == "directory":
            files = item.get("files")
            if not isinstance(files, list) or not files:
                raise AutoDLError("training_artifact_manifest_invalid", "目录产物成员为空")
            normalized_files: list[dict[str, Any]] = []
            member_paths: set[str] = set()
            for member in files:
                if not isinstance(member, dict) or set(member) != {"path", "size", "sha256"}:
                    raise AutoDLError("training_artifact_manifest_invalid", "目录产物成员无效")
                member_path = _safe_remote_relpath(
                    member.get("path"), code="training_artifact_manifest_invalid"
                )
                if (
                    member_path in member_paths
                    or not isinstance(member.get("size"), int)
                    or isinstance(member.get("size"), bool)
                    or member["size"] <= 0
                    or not _is_sha256(member.get("sha256"))
                ):
                    raise AutoDLError("training_artifact_manifest_invalid", "目录产物成员无效")
                member_paths.add(member_path)
                normalized_files.append(
                    {"path": member_path, "size": member["size"], "sha256": member["sha256"]}
                )
            if normalized_files != sorted(normalized_files, key=lambda value: value["path"]):
                raise AutoDLError("training_artifact_manifest_invalid", "目录产物成员未规范排序")
            if sum(member["size"] for member in normalized_files) != item["size"]:
                raise AutoDLError("training_artifact_manifest_invalid", "目录产物大小无效")
            if _sha256(canonical_json({"files": normalized_files})) != item["sha256"]:
                raise AutoDLError("training_artifact_manifest_invalid", "目录产物根哈希无效")
        else:
            raise AutoDLError("training_artifact_manifest_invalid", "训练产物kind无效")
        if item.get("role") in ignored_roles:
            continue
        if item.get("role") not in kind_map:
            raise AutoDLError("training_artifact_manifest_invalid", "训练产物kind无效")
        kind, format_name, quantization, role = kind_map[item["role"]]
        connection.execute(
            """
            INSERT OR IGNORE INTO mf0_training_artifact(
                id, experiment_id, phase_attempt_id, kind, format, quantization, role,
                remote_relpath, artifact_sha256, size, generation_no, state
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'remote_frozen')
            """,
            (
                f"training-artifact-{item['sha256'][:24]}-{role}",
                experiment_id,
                attempt["id"],
                kind,
                format_name,
                quantization,
                role,
                relpath,
                item["sha256"],
                item.get("size"),
            ),
        )


def reconcile_phase_task(
    *,
    connection: sqlite3.Connection,
    data_home: Path,
    backend: SshBackend,
    profile: RemoteProfile,
    secret: str | None,
    known_hosts_path: Path,
    task: RemoteTask,
) -> RemoteTask:
    if task.phase not in PHASES or task.state not in {"running", "remote_unknown"}:
        return task
    attempt, experiment, plan, _assets, plan_sha256 = _attempt_assets(connection, data_home, task)
    paths = _remote_paths(str(experiment["id"]), task.phase, int(attempt["attempt_no"]))
    runtime = remote_runtime_paths(task.toolchain_lock_sha256)
    command = " ".join(
        map(
            shlex.quote,
            [
                runtime["python"],
                f"{REMOTE_ROOT}/{paths['runner']}",
                "reconcile",
                "--workspace",
                REMOTE_ROOT,
                "--task-dir",
                f"{REMOTE_ROOT}/{paths['task_root']}",
                "--plan",
                f"{REMOTE_ROOT}/{paths['plan']}",
                "--expected-plan-sha256",
                plan_sha256,
                "--expected-runner-sha256",
                task.runner_sha256,
            ],
        )
    )
    session = None
    try:
        session = backend.connect(profile, secret=secret, known_hosts_path=known_hosts_path)
        if ensure_instance_marker(session, profile.instance_marker) != profile.instance_marker:
            raise AutoDLError("instance_marker_changed", "AutoDL实例marker变化", status_code=409)
        result = session.run(command, timeout=60.0)
        if result.exit_code != 0:
            raise AutoDLError("training_reconcile_invalid", "训练对账命令退出码非零")
        payload = _json_object(result.stdout, "training_reconcile_invalid")
        expected = {
            "schema": RECONCILE_SCHEMA,
            "request_id": task.request_id,
            "run_id": task.run_id,
            "experiment_id": experiment["id"],
            "phase": task.phase,
            "attempt_no": attempt["attempt_no"],
            "plan_sha256": plan_sha256,
            "plan_root_sha256": plan["root_sha256"],
            "runner_sha256": task.runner_sha256,
            "toolchain_lock_sha256": task.toolchain_lock_sha256,
        }
        receipt_identity = _receipt_identity(
            task=task,
            attempt=attempt,
            plan=plan,
            plan_sha256=plan_sha256,
            paths=paths,
        )
        state = payload.get("state")
        minimal_remote_lost = {
            "schema": RECONCILE_SCHEMA,
            "state": "remote_lost",
            "phase_receipt": None,
            "checkpoint": None,
        }
        if payload != minimal_remote_lost:
            required_keys = {
                "schema",
                *receipt_identity,
                "state",
                "phase_receipt",
                "checkpoint",
            }
            if set(payload) != required_keys:
                raise AutoDLError("training_reconcile_invalid", "训练对账字段集合无效")
            for key, value in expected.items():
                if payload.get(key) != value:
                    raise AutoDLError(
                        "training_reconcile_invalid", f"训练对账字段不匹配：{key}"
                    )
        if state not in REMOTE_TASK_STATES - {"queued", "submitting", "cancelling", "cancelled"}:
            raise AutoDLError("training_reconcile_invalid", "训练对账状态无效")
        if state in {"running", "remote_unknown"}:
            if payload.get("phase_receipt") is not None or payload.get("checkpoint") is not None:
                raise AutoDLError("training_reconcile_invalid", "非终态训练对账携带了终态资产")
            if state == task.state:
                return task
            return transition_remote_task(
                connection, task.id, expected_state=task.state, state=state
            )
        phase_receipt = payload.get("phase_receipt")
        checkpoint = payload.get("checkpoint")
        if state == "resume_available" and checkpoint is None:
            raise AutoDLError("training_reconcile_invalid", "可续训状态缺少 checkpoint")
        if state in {"interrupted", "remote_lost"} and checkpoint is not None:
            raise AutoDLError("training_reconcile_invalid", "不可续训状态不应携带 checkpoint")
        local_dir = data_home / "workspace" / "autodl" / "remote-tasks" / task.id
        receipt_relpath = receipt_sha256 = None
        if phase_receipt is not None:
            phase_receipt = _validate_phase_receipt(
                phase_receipt, identity=receipt_identity
            )
            if phase_receipt["state"] != state:
                raise AutoDLError("training_reconcile_invalid", "顶层状态与正式阶段收据矛盾")
            if payload.get("checkpoint") != phase_receipt.get("checkpoint"):
                raise AutoDLError("training_reconcile_invalid", "顶层 checkpoint 与阶段收据矛盾")
            receipt_raw = _line(phase_receipt)
            remote_receipt = f"{REMOTE_ROOT}/{paths['task_root']}/receipts/phase.json"
            if (
                not session.exists(remote_receipt)
                or session.read_bytes(remote_receipt) != receipt_raw
            ):
                raise AutoDLError(
                    "training_phase_receipt_invalid", "正式阶段收据与对账输出不一致"
                )
            receipt_path = local_dir / "phase-receipt.json"
            receipt_sha256 = _write_nonreplace(receipt_path, receipt_raw)
            receipt_relpath = receipt_path.relative_to(data_home).as_posix()
        elif state in {"succeeded", "failed"}:
            raise AutoDLError("training_phase_receipt_invalid", "终态缺少正式阶段收据")
        if state == "succeeded":
            next_state = (
                "remote_succeeded"
                if task.phase == PHASES[-1]
                else "awaiting_user"
            )
        elif state in {"failed", "resume_available", "interrupted", "remote_lost"}:
            next_state = "pipeline_failed"
        else:
            next_state = "pipeline_failed"
        try:
            connection.execute("BEGIN IMMEDIATE")
            _checkpoint_from_payload(
                connection, attempt=attempt, plan=plan, payload=payload.get("checkpoint")
            )
            if state == "succeeded":
                _register_remote_artifacts(
                    connection,
                    experiment_id=str(experiment["id"]),
                    attempt=attempt,
                    manifest=phase_receipt.get("output_manifest") if phase_receipt else None,
                )
            cursor = connection.execute(
                """
                UPDATE autodl_remote_task
                SET state = ?, finished_at = COALESCE(finished_at, ?), phase_receipt_relpath = ?,
                    phase_receipt_sha256 = ?, error_code = ?
                WHERE id = ? AND state = ?
                """,
                (
                    state,
                    _now(),
                    receipt_relpath,
                    receipt_sha256,
                    None
                    if state == "succeeded"
                    else str(phase_receipt.get("error") if phase_receipt else state),
                    task.id,
                    task.state,
                ),
            )
            if cursor.rowcount != 1:
                raise AutoDLError(
                    "remote_task_state_conflict", "训练任务状态已变化", status_code=409
                )
            connection.execute(
                "UPDATE mf0_training_experiment SET state = ? WHERE id = ?",
                (next_state, experiment["id"]),
            )
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        completed = get_remote_task(connection, task.id)
        if state == "succeeded" and attempt["execution_mode"] == "automatic":
            _continue_automatic_pipeline(
                connection=connection,
                data_home=data_home,
                backend=backend,
                profile=profile,
                secret=secret,
                known_hosts_path=known_hosts_path,
                completed=completed,
            )
        return completed
    except AutoDLError as error:
        if error.code == "remote_unknown" and task.state != "remote_unknown":
            return transition_remote_task(
                connection,
                task.id,
                expected_state=task.state,
                state="remote_unknown",
                error_code=error.code,
            )
        raise
    finally:
        if session is not None:
            session.close()


def _automatic_request_id(experiment_id: str, phase: str) -> str:
    digest = _sha256(f"{experiment_id}:{phase}:automatic".encode("utf-8"))[:40]
    return f"mf0-auto-{digest}"


def automatic_continuation_pending(
    connection: sqlite3.Connection, task: RemoteTask
) -> bool:
    """Project a persisted automatic frontier that is ready to advance.

    Startup has no remote credentials, so an ``awaiting_user`` experiment is kept as
    recoverable state.  A later API reconciliation with remote context may continue it,
    but only when the automatic attempt is still the pipeline frontier.  A next-phase
    attempt that previously waited behind another FIFO item becomes recoverable here
    once it is the claimable queue head; the persisted attempt is reused rather than
    creating a duplicate.
    """

    task = get_remote_task(connection, task.id)
    if task.phase not in PHASES:
        return False
    attempt = _phase_attempt_by_task(connection, task.id)
    if attempt["execution_mode"] != "automatic":
        return False
    experiment_id = str(attempt["experiment_id"])
    experiment = _experiment(connection, experiment_id)
    latest = _latest_phase_attempt(connection, experiment_id, task.phase)
    if latest is None or latest["id"] != attempt["id"]:
        return False

    phase_index = PHASES.index(task.phase)
    if task.state == "queued":
        if phase_index == 0 or experiment["state"] != "running_phase":
            return False
        predecessor = _latest_phase_attempt(connection, experiment_id, PHASES[phase_index - 1])
        if predecessor is None or predecessor["execution_mode"] != "automatic":
            return False
        predecessor_task = get_remote_task(connection, str(predecessor["remote_task_id"]))
        return (
            predecessor_task.state == "succeeded"
            and remote_task_queue_status(connection, task.id)["claimable"]
        )

    if task.state != "succeeded" or phase_index == len(PHASES) - 1:
        return False
    next_attempt = _latest_phase_attempt(
        connection, experiment_id, PHASES[phase_index + 1]
    )
    if next_attempt is not None:
        if next_attempt["execution_mode"] != "automatic":
            return False
        next_task = get_remote_task(connection, str(next_attempt["remote_task_id"]))
        return automatic_continuation_pending(connection, next_task)
    return experiment["state"] == "awaiting_user"


def pending_automatic_continuation(
    connection: sqlite3.Connection, experiment_id: str
) -> RemoteTask | None:
    """Find the unique persisted automatic frontier that opening the workbench must resume."""

    _experiment(connection, experiment_id)
    for phase in reversed(PHASES):
        attempt = _latest_phase_attempt(connection, experiment_id, phase)
        if attempt is None:
            continue
        if attempt["execution_mode"] != "automatic":
            return None
        task = get_remote_task(connection, str(attempt["remote_task_id"]))
        return task if automatic_continuation_pending(connection, task) else None
    return None


def continue_automatic_pipeline_if_pending(
    *,
    connection: sqlite3.Connection,
    data_home: Path,
    backend: SshBackend,
    profile: RemoteProfile,
    secret: str | None,
    known_hosts_path: Path,
    completed: RemoteTask,
) -> RemoteTask | None:
    """Idempotently recover one persisted automatic-continuation crash window."""

    current = get_remote_task(connection, completed.id)
    if not automatic_continuation_pending(connection, current):
        return None
    if current.state == "queued":
        return submit_phase_task(
            connection=connection,
            data_home=data_home,
            backend=backend,
            profile=profile,
            secret=secret,
            known_hosts_path=known_hosts_path,
            task=current,
        )
    return _continue_automatic_pipeline(
        connection=connection,
        data_home=data_home,
        backend=backend,
        profile=profile,
        secret=secret,
        known_hosts_path=known_hosts_path,
        completed=current,
    )


def _continue_automatic_pipeline(
    *,
    connection: sqlite3.Connection,
    data_home: Path,
    backend: SshBackend,
    profile: RemoteProfile,
    secret: str | None,
    known_hosts_path: Path,
    completed: RemoteTask,
) -> RemoteTask:
    """Create and submit the next frozen phase without collapsing phase receipts.

    The loop also repairs an exact controller replay where a later automatic phase was
    already created before the response was lost.  It never auto-resumes training: a
    resume_available attempt remains an explicit user decision.
    """

    current = completed
    for _ in PHASES:
        if current.state != "succeeded":
            return current
        attempt = _phase_attempt_by_task(connection, current.id)
        if attempt["execution_mode"] != "automatic":
            return current
        phase_index = PHASES.index(current.phase)
        if phase_index == len(PHASES) - 1:
            return current
        next_phase = PHASES[phase_index + 1]
        existing_attempt = _latest_phase_attempt(
            connection, str(attempt["experiment_id"]), next_phase
        )
        if existing_attempt is None:
            next_task, _next_attempt, _plan, _created = create_phase_attempt(
                connection,
                data_home,
                experiment_id=str(attempt["experiment_id"]),
                phase=next_phase,
                execution_mode="automatic",
                request_id=_automatic_request_id(str(attempt["experiment_id"]), next_phase),
            )
        else:
            if existing_attempt["execution_mode"] != "automatic":
                raise AutoDLError(
                    "training_automatic_phase_conflict",
                    "自动流水线的下一阶段已被其他执行模式占用",
                    status_code=409,
                )
            next_task = get_remote_task(connection, str(existing_attempt["remote_task_id"]))
        queue = remote_task_queue_status(connection, next_task.id)
        if next_task.state == "queued" and not queue["claimable"]:
            return next_task
        if next_task.state in {"queued", "submitting", "remote_unknown"}:
            next_task = submit_phase_task(
                connection=connection,
                data_home=data_home,
                backend=backend,
                profile=profile,
                secret=secret,
                known_hosts_path=known_hosts_path,
                task=next_task,
            )
        current = next_task
    return current


def phase_attempt_summary(
    connection: sqlite3.Connection, experiment_id: str
) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT attempt.*, task.state AS task_state, task.error_code, task.request_id,
               task.started_at, task.finished_at
        FROM mf0_training_phase_attempt AS attempt
        JOIN autodl_remote_task AS task ON task.id = attempt.remote_task_id
        WHERE attempt.experiment_id = ? ORDER BY attempt.created_at, attempt.id
        """,
        (experiment_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def artifact_summary(connection: sqlite3.Connection, experiment_id: str) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT * FROM mf0_training_artifact WHERE experiment_id = ? ORDER BY created_at, id",
        (experiment_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def transfer_summary(connection: sqlite3.Connection, experiment_id: str) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT transfer.*
        FROM mf0_artifact_transfer AS transfer
        JOIN mf0_training_artifact AS artifact ON artifact.id = transfer.artifact_id
        WHERE artifact.experiment_id = ?
        ORDER BY transfer.created_at, transfer.id
        """,
        (experiment_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def local_gguf_smoke_summary(
    connection: sqlite3.Connection, experiment_id: str
) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT * FROM mf0_local_gguf_smoke
        WHERE experiment_id = ? ORDER BY attempt_no, id
        """,
        (experiment_id,),
    ).fetchall()
    return [_local_gguf_smoke_receipt(row) for row in rows]


def _local_gguf_smoke_receipt(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "schema": LOCAL_GGUF_SMOKE_SCHEMA,
        "id": row["id"],
        "experiment_id": row["experiment_id"],
        "artifact_id": row["artifact_id"],
        "artifact_role": "merged_q4_k_m",
        "attempt_no": row["attempt_no"],
        "state": row["state"],
        "llama_cli_path": row["llama_cli_path"],
        "llama_cli_sha256": row["llama_cli_sha256"],
        "llama_cpp_revision": row["llama_cpp_revision"],
        "prompt": row["prompt"],
        "prompt_sha256": row["prompt_sha256"],
        "seed": row["seed"],
        "token_count": row["token_count"],
        "command": json.loads(str(row["command_json"])),
        "exit_code": row["exit_code"],
        "stdout_relpath": row["stdout_relpath"],
        "stdout_sha256": row["stdout_sha256"],
        "stderr_relpath": row["stderr_relpath"],
        "stderr_sha256": row["stderr_sha256"],
        "model_sha256": row["model_sha256"],
        "receipt_relpath": row["receipt_relpath"],
        "receipt_sha256": row["receipt_sha256"],
        "created_at": row["created_at"],
    }


def _local_smoke_artifact(
    connection: sqlite3.Connection, experiment_id: str, artifact_id: str
) -> sqlite3.Row:
    row = connection.execute(
        """
        SELECT * FROM mf0_training_artifact
        WHERE id = ? AND experiment_id = ?
        """,
        (artifact_id, experiment_id),
    ).fetchone()
    if row is None:
        raise AutoDLError("training_artifact_not_found", "训练产物不存在", status_code=404)
    if not (
        row["state"] == "local_verified"
        and row["kind"] == "gguf_q4_k_m"
        and row["format"] == "gguf"
        and row["quantization"] == "Q4_K_M"
        and row["role"] == "merged"
        and row["local_relpath"]
    ):
        raise AutoDLError(
            "local_gguf_smoke_artifact_ineligible",
            "本机smoke只接受已下载校验的merged Q4_K_M GGUF",
            status_code=409,
        )
    return row


def _resolved_local_file(path: str | Path, *, code: str, message: str) -> Path:
    try:
        resolved = Path(path).expanduser().resolve(strict=True)
    except OSError as error:
        raise AutoDLError(code, message, status_code=409) from error
    if not resolved.is_file():
        raise AutoDLError(code, message, status_code=409)
    return resolved


def _next_local_smoke_attempt(connection: sqlite3.Connection, experiment_id: str) -> int:
    row = connection.execute(
        "SELECT COALESCE(MAX(attempt_no), 0) + 1 FROM mf0_local_gguf_smoke WHERE experiment_id = ?",
        (experiment_id,),
    ).fetchone()
    return int(row[0])


def _verify_local_llama_revision(executable: Path, revision: str) -> None:
    try:
        result = subprocess.run(
            [str(executable), "--version"],
            capture_output=True,
            check=False,
            shell=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise AutoDLError(
            "local_llama_cli_unavailable", "无法执行本机llama-cli", status_code=409
        ) from error
    version_text = (result.stdout + b"\n" + result.stderr).decode("utf-8", errors="replace").lower()
    tokens = set(re.findall(r"(?<![0-9a-f])[0-9a-f]{7,40}(?![0-9a-f])", version_text))
    if result.returncode != 0 or not any(revision.startswith(token) for token in tokens):
        raise AutoDLError(
            "local_llama_cli_revision_mismatch",
            "本机llama-cli与实验冻结的llama.cpp revision不一致",
            status_code=409,
        )


def run_local_gguf_smoke(
    connection: sqlite3.Connection,
    data_home: Path,
    *,
    experiment_id: str,
    artifact_id: str,
    llama_cli_path: str | Path,
) -> dict[str, Any]:
    """Run the independently downloaded runtime GGUF with a locked local CLI contract.

    Tests may provide a fake executable to validate orchestration; such tests are not evidence
    that a real model loads.  A production receipt is only created from the executable and GGUF
    files selected by the caller and re-hashed immediately before execution.
    """

    experiment = _experiment(connection, experiment_id)
    prior = connection.execute(
        """
        SELECT * FROM mf0_local_gguf_smoke
        WHERE experiment_id = ? AND state = 'succeeded'
        ORDER BY attempt_no DESC LIMIT 1
        """,
        (experiment_id,),
    ).fetchone()
    if experiment["state"] == "local_verified" and prior is not None:
        if prior["artifact_id"] != artifact_id:
            raise AutoDLError(
                "local_gguf_smoke_already_verified",
                "实验已由另一个GGUF完成本机验证",
                status_code=409,
            )
        artifact = _local_smoke_artifact(connection, experiment_id, artifact_id)
        model = _safe_local_child(data_home, artifact["local_relpath"])
        if (
            not model.is_file()
            or model.stat().st_size != int(artifact["size"])
            or sha256_file(model) != artifact["artifact_sha256"]
        ):
            raise AutoDLError(
                "local_gguf_smoke_model_invalid",
                "已验证的本地GGUF缺失或内容变化，请先重新下载校验",
                status_code=409,
            )
        return _local_gguf_smoke_receipt(prior)
    if experiment["state"] != "downloading":
        raise AutoDLError(
            "local_gguf_smoke_experiment_state_invalid",
            "实验必须完成远端流水线并处于本地下载阶段",
            status_code=409,
        )
    artifact = _local_smoke_artifact(connection, experiment_id, artifact_id)
    model = _safe_local_child(data_home, artifact["local_relpath"])
    if not model.is_file() or model.stat().st_size != int(artifact["size"]):
        raise AutoDLError(
            "local_gguf_smoke_model_invalid", "本地GGUF缺失或大小变化", status_code=409
        )
    model_sha256 = sha256_file(model)
    if model_sha256 != artifact["artifact_sha256"]:
        raise AutoDLError("local_gguf_smoke_model_invalid", "本地GGUF哈希变化", status_code=409)

    executable = _resolved_local_file(
        llama_cli_path,
        code="local_llama_cli_missing",
        message="llama-cli必须是本机存在的文件",
    )
    executable_sha256 = sha256_file(executable)
    toolchain = load_toolchain_lock()
    if experiment["toolchain_lock_sha256"] != sha256_file(toolchain_lock_path()):
        raise AutoDLError(
            "local_gguf_smoke_toolchain_mismatch", "实验冻结工具链已不匹配", status_code=409
        )
    revision = str(toolchain["components"]["llama_cpp"]["revision"])
    _verify_local_llama_revision(executable, revision)
    spec = _spec(connection, str(experiment["spec_id"]))
    normalized = json.loads(str(spec["normalized_json"]))
    seed = int(normalized["seed"])
    prompt = LOCAL_GGUF_SMOKE_PROMPT
    token_count = LOCAL_GGUF_SMOKE_TOKENS
    command = [
        str(executable),
        "-m",
        str(model),
        "-p",
        prompt,
        "-n",
        str(token_count),
        "--seed",
        str(seed),
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            check=False,
            shell=False,
            timeout=600,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise AutoDLError("local_gguf_smoke_execution_error", "本机GGUF smoke无法执行") from error

    smoke_id = f"local-gguf-smoke-{uuid.uuid4().hex}"
    attempt_no = _next_local_smoke_attempt(connection, experiment_id)
    root = data_home / "workspace" / "mf0" / "local-gguf-smoke" / experiment_id / smoke_id
    stdout_path = root / "stdout.bin"
    stderr_path = root / "stderr.bin"
    stdout_sha256 = _write_nonreplace(stdout_path, result.stdout)
    stderr_sha256 = _write_nonreplace(stderr_path, result.stderr)
    stdout_relpath = stdout_path.relative_to(data_home).as_posix()
    stderr_relpath = stderr_path.relative_to(data_home).as_posix()
    receipt_relpath = (root / "receipt.json").relative_to(data_home).as_posix()
    state = "succeeded" if result.returncode == 0 else "failed"
    receipt = {
        "schema": LOCAL_GGUF_SMOKE_SCHEMA,
        "id": smoke_id,
        "experiment_id": experiment_id,
        "artifact_id": artifact_id,
        "artifact_role": "merged_q4_k_m",
        "attempt_no": attempt_no,
        "state": state,
        "llama_cli_path": str(executable),
        "llama_cli_sha256": executable_sha256,
        "llama_cpp_revision": revision,
        "prompt": prompt,
        "prompt_sha256": _sha256(prompt.encode("utf-8")),
        "seed": seed,
        "token_count": token_count,
        "command": command,
        "exit_code": result.returncode,
        "stdout_relpath": stdout_relpath,
        "stdout_sha256": stdout_sha256,
        "stderr_relpath": stderr_relpath,
        "stderr_sha256": stderr_sha256,
        "model_sha256": model_sha256,
        "receipt_relpath": receipt_relpath,
    }
    receipt_sha256 = _write_nonreplace(root / "receipt.json", _line(receipt))
    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.execute(
            """
            INSERT INTO mf0_local_gguf_smoke(
                id, experiment_id, artifact_id, attempt_no, state, llama_cli_path,
                llama_cli_sha256, llama_cpp_revision, prompt, prompt_sha256, seed,
                token_count, command_json, exit_code, stdout_relpath, stdout_sha256,
                stderr_relpath, stderr_sha256, model_sha256, receipt_relpath, receipt_sha256
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                smoke_id, experiment_id, artifact_id, attempt_no, state, str(executable),
                executable_sha256, revision, prompt, receipt["prompt_sha256"], seed,
                token_count, canonical_json(command).decode("utf-8"), result.returncode,
                stdout_relpath, stdout_sha256, stderr_relpath, stderr_sha256, model_sha256,
                receipt_relpath, receipt_sha256,
            ),
        )
        if state == "succeeded":
            cursor = connection.execute(
                """
                UPDATE mf0_training_experiment SET state = 'local_verified'
                WHERE id = ? AND state = 'downloading'
                """,
                (experiment_id,),
            )
            if cursor.rowcount != 1:
                raise AutoDLError(
                    "local_gguf_smoke_state_conflict", "实验本地验证状态已变化", status_code=409
                )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    row = connection.execute(
        "SELECT * FROM mf0_local_gguf_smoke WHERE id = ?", (smoke_id,)
    ).fetchone()
    assert row is not None
    return _local_gguf_smoke_receipt(row)


def _downloadable_artifact(
    connection: sqlite3.Connection, experiment_id: str, artifact_id: str
) -> sqlite3.Row:
    row = connection.execute(
        """
        SELECT * FROM mf0_training_artifact
        WHERE id = ? AND experiment_id = ?
        """,
        (artifact_id, experiment_id),
    ).fetchone()
    if row is None:
        raise AutoDLError("training_artifact_not_found", "训练产物不存在", status_code=404)
    if row["state"] not in {"remote_frozen", "local_verified"}:
        raise AutoDLError(
            "training_artifact_state_invalid", "训练产物状态不可下载", status_code=409
        )
    if row["format"] not in {"gguf", "json"}:
        raise AutoDLError(
            "training_artifact_directory_download_not_ready",
            "该目录产物将在模型包阶段按成员manifest下载；当前阶段只下载GGUF和报告文件",
            status_code=409,
        )
    return row


def _transfer_destination(data_home: Path, artifact: sqlite3.Row) -> Path:
    suffix = {
        "adapter": ".safetensors",
        "merged_model": ".safetensors",
        "gguf_f16": ".gguf",
        "gguf_q4_k_m": ".gguf",
        "report": ".json",
    }[str(artifact["kind"])]
    return (
        data_home
        / "workspace"
        / "mf0"
        / "training-artifacts"
        / str(artifact["experiment_id"])
        / f"{artifact['id']}{suffix}"
    )


def _latest_transfer(
    connection: sqlite3.Connection, artifact_id: str
) -> sqlite3.Row | None:
    return connection.execute(
        """
        SELECT * FROM mf0_artifact_transfer
        WHERE artifact_id = ? AND direction = 'download'
        ORDER BY attempt_no DESC LIMIT 1
        """,
        (artifact_id,),
    ).fetchone()


def recover_stale_artifact_transfers(connection: sqlite3.Connection, data_home: Path) -> int:
    """Project interrupted in-process downloads into resumable failed attempts.

    A transfer has no background worker: if it is still ``running`` while the
    application is starting, the owning process disappeared before publishing a
    terminal receipt.  Preserve the partial file and its exact byte offset so a
    new immutable attempt can resume it.
    """

    rows = connection.execute(
        "SELECT id, partial_relpath FROM mf0_artifact_transfer WHERE state = 'running'"
    ).fetchall()
    if not rows:
        return 0
    now = _now()
    connection.execute("BEGIN IMMEDIATE")
    try:
        for row in rows:
            partial = _safe_local_child(data_home, row["partial_relpath"])
            offset = partial.stat().st_size if partial.is_file() else 0
            connection.execute(
                """
                UPDATE mf0_artifact_transfer
                SET state = 'failed', offset = ?, error_code = 'local_process_interrupted',
                    finished_at = ?
                WHERE id = ? AND state = 'running'
                """,
                (offset, now, row["id"]),
            )
        experiment_ids = connection.execute(
            """
            SELECT DISTINCT artifact.experiment_id
            FROM mf0_artifact_transfer AS transfer
            JOIN mf0_training_artifact AS artifact ON artifact.id = transfer.artifact_id
            WHERE transfer.error_code = 'local_process_interrupted'
              AND transfer.finished_at = ?
            """,
            (now,),
        ).fetchall()
        for experiment in experiment_ids:
            connection.execute(
                """
                UPDATE mf0_training_experiment SET state = 'download_failed'
                WHERE id = ? AND state = 'downloading'
                """,
                (experiment["experiment_id"],),
            )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return len(rows)


def _create_or_resume_transfer(
    connection: sqlite3.Connection,
    data_home: Path,
    artifact: sqlite3.Row,
) -> tuple[sqlite3.Row, Path]:
    destination = _transfer_destination(data_home, artifact)
    partial_path = destination.with_name(f"{destination.name}.partial")
    partial_relpath = partial_path.relative_to(data_home).as_posix()
    latest = _latest_transfer(connection, str(artifact["id"]))
    if latest is not None and latest["state"] == "running":
        raise AutoDLError(
            "artifact_transfer_already_running", "产物传输正在执行", status_code=409
        )
    if latest is not None and latest["state"] == "succeeded":
        if (
            destination.is_file()
            and destination.stat().st_size == int(artifact["size"])
            and sha256_file(destination) == artifact["artifact_sha256"]
        ):
            return latest, destination
        # Preserve the old immutable success receipt, but repair an application-owned
        # published file that has subsequently disappeared or changed.
        if destination.exists():
            if not destination.is_file():
                raise AutoDLError(
                    "artifact_local_destination_invalid",
                    "本地产物目标不是普通文件，无法恢复下载",
                    status_code=409,
                )
            destination.unlink()

    attempt_no = 1 if latest is None else int(latest["attempt_no"]) + 1
    transfer_id = f"artifact-transfer-{uuid.uuid4().hex}"
    offset = partial_path.stat().st_size if partial_path.is_file() else 0
    connection.execute(
        """
        INSERT INTO mf0_artifact_transfer(
            id, artifact_id, direction, attempt_no, partial_relpath, offset,
            expected_sha256, state
        ) VALUES (?, ?, 'download', ?, ?, ?, ?, 'pending')
        """,
        (
            transfer_id,
            artifact["id"],
            attempt_no,
            partial_relpath,
            offset,
            artifact["artifact_sha256"],
        ),
    )
    connection.commit()
    row = connection.execute(
        "SELECT * FROM mf0_artifact_transfer WHERE id = ?", (transfer_id,)
    ).fetchone()
    assert row is not None
    return row, destination


def _set_transfer_running(
    connection: sqlite3.Connection, transfer_id: str, offset: int
) -> None:
    cursor = connection.execute(
        """
        UPDATE mf0_artifact_transfer
        SET state = 'running', offset = ?, started_at = ?
        WHERE id = ? AND state = 'pending'
        """,
        (offset, _now(), transfer_id),
    )
    if cursor.rowcount != 1:
        connection.rollback()
        raise AutoDLError("artifact_transfer_state_conflict", "产物传输状态已变化", status_code=409)
    connection.commit()


def _set_experiment_downloading(
    connection: sqlite3.Connection, experiment: sqlite3.Row
) -> None:
    state = str(experiment["state"])
    if state in {"remote_succeeded", "download_failed"}:
        connection.execute(
            "UPDATE mf0_training_experiment SET state = 'downloading' WHERE id = ? AND state = ?",
            (experiment["id"], state),
        )
        connection.commit()
    elif state not in {"downloading", "local_verified"}:
        raise AutoDLError(
            "training_experiment_not_downloadable",
            "训练实验尚未进入产物下载阶段",
            status_code=409,
        )


def download_artifact(
    *,
    connection: sqlite3.Connection,
    data_home: Path,
    backend: SshBackend,
    profile: RemoteProfile,
    secret: str | None,
    known_hosts_path: Path,
    experiment_id: str,
    artifact_id: str,
    chunk_size: int | None = None,
) -> dict[str, Any]:
    """Download one frozen file artifact and persist resumable transfer state."""

    experiment = _experiment(connection, experiment_id)
    if str(experiment["profile_id"]) != profile.id:
        raise AutoDLError(
            "training_profile_mismatch", "产物与AutoDL Profile不匹配", status_code=409
        )
    artifact = _downloadable_artifact(connection, experiment_id, artifact_id)
    transfer, destination = _create_or_resume_transfer(connection, data_home, artifact)
    if transfer["state"] == "succeeded":
        return dict(transfer)
    _set_experiment_downloading(connection, experiment)
    partial_path = _safe_local_child(data_home, str(transfer["partial_relpath"]))
    current_offset = partial_path.stat().st_size if partial_path.is_file() else 0
    _set_transfer_running(connection, str(transfer["id"]), current_offset)

    session = None
    result: DownloadResult | None = None
    try:
        session = backend.connect(profile, secret=secret, known_hosts_path=known_hosts_path)
        if ensure_instance_marker(session, profile.instance_marker) != profile.instance_marker:
            raise AutoDLError("instance_marker_changed", "AutoDL实例marker变化", status_code=409)
        arguments: dict[str, Any] = {
            "expected_size": int(artifact["size"]),
            "expected_sha256": str(artifact["artifact_sha256"]),
        }
        if chunk_size is not None:
            arguments["chunk_size"] = chunk_size
        result = download_verified_file(
            session,
            f"{REMOTE_ROOT}/{str(artifact['remote_relpath']).lstrip('/')}",
            destination,
            **arguments,
        )
        local_relpath = result.path.relative_to(data_home).as_posix()
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """
            UPDATE mf0_training_artifact
            SET state = 'local_verified', local_relpath = ?
            WHERE id = ? AND state = 'remote_frozen'
            """,
            (local_relpath, artifact_id),
        )
        connection.execute(
            """
            UPDATE mf0_artifact_transfer
            SET state = 'succeeded', offset = ?, error_code = NULL, finished_at = ?
            WHERE id = ? AND state = 'running'
            """,
            (result.size, _now(), transfer["id"]),
        )
        connection.commit()
    except BaseException as error:
        connection.rollback()
        offset = partial_path.stat().st_size if partial_path.is_file() else 0
        code = error.code if isinstance(error, AutoDLError) else type(error).__name__
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """
            UPDATE mf0_artifact_transfer
            SET state = 'failed', offset = ?, error_code = ?, finished_at = ?
            WHERE id = ? AND state = 'running'
            """,
            (offset, code, _now(), transfer["id"]),
        )
        connection.execute(
            """
            UPDATE mf0_training_experiment SET state = 'download_failed'
            WHERE id = ? AND state = 'downloading'
            """,
            (experiment_id,),
        )
        connection.commit()
        raise
    finally:
        if session is not None:
            session.close()

    completed = connection.execute(
        "SELECT * FROM mf0_artifact_transfer WHERE id = ?", (transfer["id"],)
    ).fetchone()
    assert completed is not None and result is not None
    return dict(completed)
