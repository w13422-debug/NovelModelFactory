from __future__ import annotations

import hashlib
import json
import os
import shlex
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from model_factory.autodl.profiles import AutoDLError, RemoteProfile
from model_factory.autodl.ssh import REMOTE_ROOT, SshBackend, ensure_instance_marker
from model_factory.mf0.contracts import (
    load_toolchain_lock,
    python_requirements_lock_path as _contract_python_requirements_lock_path,
    toolchain_bootstrap_runner_path as _contract_bootstrap_runner_path,
    toolchain_lock_path as _contract_toolchain_lock_path,
)


BOOTSTRAP_PHASE = "bootstrap_toolchain"
REMOTE_TASK_STATES = {
    "queued",
    "submitting",
    "running",
    "succeeded",
    "failed",
    "remote_unknown",
    "resume_available",
    "interrupted",
    "remote_lost",
    "cancelling",
    "cancelled",
}
TERMINAL_TASK_STATES = {
    "succeeded",
    "failed",
    "resume_available",
    "interrupted",
    "remote_lost",
    "cancelled",
}
REMOTE_TASK_TRANSITIONS = {
    "queued": {"submitting", "failed"},
    # Re-sending the same immutable request while submission state is unknown is
    # intentional.  It does not create another remote phase attempt.
    "submitting": {"submitting", "running", "failed", "remote_unknown"},
    "running": {"succeeded", "failed", "remote_unknown", "cancelling"},
    "remote_unknown": {
        "submitting",
        "running",
        "succeeded",
        "failed",
        "resume_available",
        "interrupted",
        "remote_lost",
        "cancelling",
    },
    "cancelling": {"cancelled"},
}
REMOTE_RUNTIME_ROOT = f"{REMOTE_ROOT}/runtime"
PREFLIGHT_PHASES = {"host_preflight", "training_preflight"}
_LOCAL_PREFLIGHT_CLAIMS: set[str] = set()


@dataclass(frozen=True, slots=True)
class RemoteTask:
    id: str
    profile_id: str
    phase: str
    attempt_no: int
    request_id: str
    run_id: str
    input_fingerprint: str
    state: str
    queue_seq: int
    runner_sha256: str
    toolchain_lock_sha256: str
    remote_relpath: str
    submission_receipt_relpath: str | None
    submission_receipt_sha256: str | None
    phase_receipt_relpath: str | None
    phase_receipt_sha256: str | None
    error_code: str | None
    created_at: str
    started_at: str | None
    finished_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "RemoteTask":
        return cls(**{key: row[key] for key in cls.__dataclass_fields__})

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "profile_id": self.profile_id,
            "phase": self.phase,
            "attempt_no": self.attempt_no,
            "request_id": self.request_id,
            "run_id": self.run_id,
            "input_fingerprint": self.input_fingerprint,
            "state": self.state,
            "queue_seq": self.queue_seq,
            "runner_sha256": self.runner_sha256,
            "toolchain_lock_sha256": self.toolchain_lock_sha256,
            "remote_relpath": self.remote_relpath,
            "submission_receipt_relpath": self.submission_receipt_relpath,
            "submission_receipt_sha256": self.submission_receipt_sha256,
            "phase_receipt_relpath": self.phase_receipt_relpath,
            "phase_receipt_sha256": self.phase_receipt_sha256,
            "error_code": self.error_code,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


@dataclass(frozen=True, slots=True)
class RemoteBootstrapResult:
    marker: str
    state: str
    error_code: str | None
    submission_receipt_bytes: bytes | None
    stdout: bytes
    stderr: bytes
    phase_receipt_bytes: bytes | None = None


@dataclass(frozen=True, slots=True)
class RemoteReconcileResult:
    marker: str
    state: str
    error_code: str | None
    phase_receipt_bytes: bytes | None
    runtime_manifest_bytes: bytes | None
    stdout: bytes
    stderr: bytes


def bootstrap_runner_path() -> Path:
    return _contract_bootstrap_runner_path()


def toolchain_lock_path() -> Path:
    return _contract_toolchain_lock_path()


def python_requirements_lock_path() -> Path:
    return _contract_python_requirements_lock_path()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def current_toolchain_lock_sha256() -> str:
    return _sha256_file(toolchain_lock_path())


def _quote(value: str) -> str:
    return shlex.quote(value)


def _canonical_json(payload: dict[str, Any]) -> bytes:
    return (
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def _tmux_session(run_id: str, request_id: str) -> str:
    digest = hashlib.sha256(f"{run_id}:{request_id}".encode()).hexdigest()[:20]
    return f"nmf-bootstrap-{digest}"


def _parse_json_object(raw: bytes, *, error_code: str, message: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise AutoDLError(error_code, message) from error
    if not isinstance(payload, dict):
        raise AutoDLError(error_code, message)
    return payload


def _validate_submission_receipt(raw: bytes, *, task: RemoteTask, task_dir: str) -> dict[str, Any]:
    payload = _parse_json_object(
        raw,
        error_code="submission_receipt_invalid",
        message="远端工具链提交收据不是有效 JSON 对象",
    )
    if raw != _canonical_json(payload):
        raise AutoDLError("submission_receipt_invalid", "远端工具链提交收据不是规范 JSON")
    expected = {
        "schema": "model-factory-autodl-submission/v1",
        "request_id": task.request_id,
        "run_id": task.run_id,
        "phase": BOOTSTRAP_PHASE,
        "runner_sha256": task.runner_sha256,
        "toolchain_lock_sha256": task.toolchain_lock_sha256,
        "requirements_lock_path": _remote_requirements_lock(task),
        "requirements_lock_sha256": _sha256_file(python_requirements_lock_path()),
        "task_dir": task_dir,
        "tmux_session": _tmux_session(task.run_id, task.request_id),
    }
    for key, value in expected.items():
        if payload.get(key) != value:
            raise AutoDLError("submission_receipt_invalid", f"工具链提交收据字段不匹配：{key}")
    state = payload.get("state")
    if state not in {"submitted", "running", "failed"}:
        raise AutoDLError("submission_receipt_invalid", "工具链提交收据状态无效")
    if state == "failed" and (
        not isinstance(payload.get("error"), str) or not payload["error"].strip()
    ):
        raise AutoDLError("submission_receipt_invalid", "失败提交收据缺少错误信息")
    if not isinstance(payload.get("created_at"), str) or not payload["created_at"]:
        raise AutoDLError("submission_receipt_invalid", "工具链提交收据缺少创建时间")
    return payload


def _validate_phase_receipt(raw: bytes, *, task: RemoteTask) -> dict[str, Any]:
    payload = _parse_json_object(
        raw,
        error_code="phase_receipt_invalid",
        message="远端工具链阶段收据不是有效 JSON 对象",
    )
    if raw != _canonical_json(payload):
        raise AutoDLError("phase_receipt_invalid", "远端工具链阶段收据不是规范 JSON")
    expected = {
        "schema": "nmf-phase-receipt/v1",
        "request_id": task.request_id,
        "run_id": task.run_id,
        "phase": BOOTSTRAP_PHASE,
        "runner_sha256": task.runner_sha256,
        "toolchain_lock_sha256": task.toolchain_lock_sha256,
        "requirements_lock_path": _remote_requirements_lock(task),
        "requirements_lock_sha256": _sha256_file(python_requirements_lock_path()),
        "task_dir": _task_dir(task),
        "status_path": f"{_task_dir(task)}/receipts/status.json",
        "tmux_session": _tmux_session(task.run_id, task.request_id),
    }
    for key, value in expected.items():
        if payload.get(key) != value:
            raise AutoDLError("phase_receipt_invalid", f"工具链阶段收据字段不匹配：{key}")
    if payload.get("state") not in TERMINAL_TASK_STATES:
        raise AutoDLError("phase_receipt_invalid", "工具链阶段收据状态无效")
    if not isinstance(payload.get("status_path"), str) or not payload["status_path"]:
        raise AutoDLError("phase_receipt_invalid", "工具链阶段收据缺少状态路径")
    error = payload.get("error")
    for key in ("started_at", "finished_at"):
        if not isinstance(payload.get(key), str) or not payload[key]:
            raise AutoDLError("phase_receipt_invalid", f"工具链阶段收据缺少 {key}")
    if not isinstance(payload.get("command_records"), list):
        raise AutoDLError("phase_receipt_invalid", "工具链阶段收据 command_records 无效")
    if payload["state"] == "succeeded":
        manifest_path = payload.get("runtime_manifest_path")
        manifest_hash = payload.get("runtime_manifest_sha256")
        if not isinstance(manifest_path, str) or not isinstance(manifest_hash, str):
            raise AutoDLError("phase_receipt_invalid", "成功阶段收据缺少 runtime manifest")
        if not _is_sha256(manifest_hash):
            raise AutoDLError("phase_receipt_invalid", "成功阶段收据 runtime manifest hash 无效")
        if error is not None:
            raise AutoDLError("phase_receipt_invalid", "成功阶段收据不应包含错误")
    else:
        if not isinstance(error, str) or not error.strip():
            raise AutoDLError("phase_receipt_invalid", "失败阶段收据缺少错误")
        if (
            payload.get("runtime_manifest_path") is not None
            or payload.get("runtime_manifest_sha256") is not None
        ):
            raise AutoDLError("phase_receipt_invalid", "失败阶段收据不应包含 runtime manifest")
    return payload


def _validate_runtime_manifest(raw: bytes, *, task: RemoteTask) -> dict[str, Any]:
    payload = _parse_json_object(
        raw,
        error_code="runtime_manifest_invalid",
        message="runtime manifest 不是有效 JSON 对象",
    )
    if raw != _canonical_json(payload):
        raise AutoDLError("runtime_manifest_invalid", "runtime manifest 不是规范 JSON")
    expected = {
        "schema": "model-factory-mf0-runtime-manifest/v1",
        "phase": BOOTSTRAP_PHASE,
        "run_id": task.run_id,
        "request_id": task.request_id,
        "runner_sha256": task.runner_sha256,
        "toolchain_lock_sha256": task.toolchain_lock_sha256,
        "python_requirements_lock_sha256": _sha256_file(python_requirements_lock_path()),
        "language": "zh-CN",
        "capability": "book_atom_extraction",
        "task_dir": _task_dir(task),
    }
    for key, value in expected.items():
        if payload.get(key) != value:
            raise AutoDLError("runtime_manifest_invalid", f"runtime manifest 字段不匹配：{key}")
    if current_toolchain_lock_sha256() != task.toolchain_lock_sha256:
        raise AutoDLError("runtime_manifest_invalid", "本机工具链 lock 已与远端任务代际不同")
    toolchain_lock = load_toolchain_lock()
    components = toolchain_lock["components"]
    runtime = payload.get("runtime")
    paths = remote_runtime_paths(task.toolchain_lock_sha256)
    if not isinstance(runtime, dict) or runtime.get("venv") != paths["venv_dir"]:
        raise AutoDLError("runtime_manifest_invalid", "runtime manifest venv 路径不匹配")
    python_environment = runtime.get("python")
    if (
        not isinstance(python_environment, dict)
        or python_environment.get("executable") != paths["python"]
        or not isinstance(python_environment.get("version"), str)
        or not python_environment["version"]
        or not _is_sha256(python_environment.get("pip_freeze_sha256"))
        or not isinstance(python_environment.get("pip_freeze_line_count"), int)
        or python_environment["pip_freeze_line_count"] < 0
        or python_environment.get("requirements_lock_sha256")
        != toolchain_lock["runtime"]["requirements_lock"]["sha256"]
        or python_environment.get("required_packages")
        != toolchain_lock["runtime"]["required_packages"]
        or python_environment.get("python_major_minor")
        != toolchain_lock["runtime"]["python"]["major_minor"]
        or python_environment.get("torch_cuda_major_minor")
        != toolchain_lock["runtime"]["cuda"]["torch_runtime_major_minor"]
    ):
        raise AutoDLError("runtime_manifest_invalid", "runtime manifest Python 环境信息无效")
    cuda_environment = runtime.get("cuda")
    if (
        not isinstance(cuda_environment, dict)
        or cuda_environment.get("executable") != "nvcc"
        or cuda_environment.get("toolkit_major_minor")
        != toolchain_lock["runtime"]["cuda"]["toolkit_major_minor"]
    ):
        raise AutoDLError("runtime_manifest_invalid", "runtime manifest CUDA toolkit 信息无效")
    factory = runtime.get("llama_factory")
    if (
        not isinstance(factory, dict)
        or factory.get("checkout") != paths["llama_factory_dir"]
        or factory.get("install") != "editable"
        or factory.get("repository") != components["llama_factory"]["repository"]
        or factory.get("revision") != components["llama_factory"]["revision"]
    ):
        raise AutoDLError("runtime_manifest_invalid", "runtime manifest LLaMA-Factory 信息无效")
    llama_cpp = runtime.get("llama_cpp")
    llama_cpp_binary_hashes = (
        llama_cpp.get("binary_sha256") if isinstance(llama_cpp, dict) else None
    )
    if (
        not isinstance(llama_cpp, dict)
        or llama_cpp.get("checkout") != paths["llama_cpp_dir"]
        or llama_cpp.get("llama_cli") != paths["llama_cli"]
        or llama_cpp.get("llama_server") != paths["llama_server"]
        or llama_cpp.get("llama_quantize") != paths["llama_quantize"]
        or llama_cpp.get("cmake_targets") != components["llama_cpp"]["cmake_targets"]
        or not isinstance(llama_cpp_binary_hashes, dict)
        or set(llama_cpp_binary_hashes) != {"llama_cli", "llama_server", "llama_quantize"}
        or not all(_is_sha256(value) for value in llama_cpp_binary_hashes.values())
        or llama_cpp.get("repository") != components["llama_cpp"]["repository"]
        or llama_cpp.get("revision") != components["llama_cpp"]["revision"]
        or llama_cpp.get("cmake_configure_arguments")
        != components["llama_cpp"]["cmake_configure_arguments"]
    ):
        raise AutoDLError("runtime_manifest_invalid", "runtime manifest llama.cpp 信息无效")
    if not isinstance(payload.get("created_at"), str) or not payload["created_at"]:
        raise AutoDLError("runtime_manifest_invalid", "runtime manifest 缺少创建时间")
    record_only = payload.get("record_only_not_installed")
    expected_record_only = {
        name: {
            "repository": components[name]["repository"],
            "revision": components[name]["revision"],
        }
        for name in ("ms_swift_fallback", "lighteval_sidecar")
    }
    if record_only != expected_record_only:
        raise AutoDLError("runtime_manifest_invalid", "runtime manifest 未安装侧车信息不匹配")
    return payload


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def remote_runtime_paths(toolchain_lock_sha256: str) -> dict[str, str]:
    """Return the immutable runtime generation paths for one verified toolchain lock."""
    if not _is_sha256(toolchain_lock_sha256):
        raise AutoDLError("toolchain_lock_invalid", "工具链 lock hash 无效")
    toolchain_root = f"{REMOTE_RUNTIME_ROOT}/toolchains/{toolchain_lock_sha256}"
    venv_dir = f"{REMOTE_RUNTIME_ROOT}/envs/{toolchain_lock_sha256}"
    llama_cpp_dir = f"{toolchain_root}/llama.cpp"
    return {
        "venv_dir": venv_dir,
        "python": f"{venv_dir}/bin/python",
        "llama_factory_dir": f"{toolchain_root}/LLaMA-Factory",
        "llama_cpp_dir": llama_cpp_dir,
        "llamafactory_cli": f"{venv_dir}/bin/llamafactory-cli",
        "llama_cli": f"{llama_cpp_dir}/build/bin/llama-cli",
        "llama_server": f"{llama_cpp_dir}/build/bin/llama-server",
        "llama_quantize": f"{llama_cpp_dir}/build/bin/llama-quantize",
    }


def _task_dir(task: RemoteTask) -> str:
    return f"{REMOTE_ROOT}/{task.remote_relpath}"


def _remote_runner(task: RemoteTask) -> str:
    return f"{_task_dir(task)}/mf0_toolchain_bootstrap.py"


def _remote_lock(task: RemoteTask) -> str:
    return f"{_task_dir(task)}/toolchain-lock.v1.json"


def _submission_receipt_path(task: RemoteTask) -> str:
    return f"{_task_dir(task)}/receipts/submission.json"


def _phase_receipt_path(task: RemoteTask) -> str:
    return f"{_task_dir(task)}/receipts/phases/{BOOTSTRAP_PHASE}.json"


def _runtime_manifest_path(task: RemoteTask) -> str:
    return f"{_task_dir(task)}/receipts/runtime-manifest.json"


def _remote_requirements_lock(task: RemoteTask) -> str:
    return f"{_task_dir(task)}/python-requirements.lock.txt"


def _stage_exact_remote_asset(
    session: Any,
    *,
    path: str,
    data: bytes,
    expected_sha256: str,
    label: str,
) -> None:
    """Idempotently stage one immutable task asset.

    A controller process can die after uploading but before persisting the launch receipt.
    Replaying the same request must verify and reuse the exact bytes rather than fail on
    exclusive-create or overwrite an unknown remote file.
    """

    if session.exists(path):
        actual = hashlib.sha256(session.read_bytes(path)).hexdigest()
        if actual != expected_sha256:
            raise AutoDLError("remote_upload_hash_mismatch", f"远端 {label} 已存在但 hash 不匹配")
        return
    try:
        session.write_exclusive(path, data)
    except AutoDLError as error:
        if error.code != "remote_write_conflict":
            raise
        actual = hashlib.sha256(session.read_bytes(path)).hexdigest()
        if actual != expected_sha256:
            raise AutoDLError(
                "remote_upload_hash_mismatch", f"远端 {label} 并发写入后 hash 不匹配"
            ) from error
    actual = hashlib.sha256(session.read_bytes(path)).hexdigest()
    if actual != expected_sha256:
        raise AutoDLError("remote_upload_hash_mismatch", f"远端 {label} 上传后 hash 不匹配")


def get_remote_task(connection: sqlite3.Connection, task_id: str) -> RemoteTask:
    row = connection.execute("SELECT * FROM autodl_remote_task WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise AutoDLError("remote_task_not_found", "AutoDL 远端任务记录不存在", status_code=404)
    return RemoteTask.from_row(row)


def get_linked_preflight_attempt_id(
    connection: sqlite3.Connection, task_id: str
) -> str | None:
    row = connection.execute(
        "SELECT id FROM autodl_preflight_attempt WHERE remote_task_id=?", (task_id,)
    ).fetchone()
    return str(row["id"]) if row is not None else None


def release_local_preflight_claim(task_id: str) -> None:
    _LOCAL_PREFLIGHT_CLAIMS.discard(task_id)


def reset_local_preflight_claims() -> None:
    """Drop process-local ownership markers during application shutdown.

    A later FastAPI lifespan in the same interpreter represents a fresh
    controller process for recovery purposes (notably in embedded/test hosts).
    """

    _LOCAL_PREFLIGHT_CLAIMS.clear()


def consume_stale_preflight_claim(task_id: str) -> bool:
    """Identify a claim with no owner in this controller process.

    The marker must remain present until terminal settlement.  Removing it on an
    idempotent replay would let a second concurrent replay misclassify a live
    synchronous preflight as stale and fail it underneath the original request.
    """
    if task_id in _LOCAL_PREFLIGHT_CLAIMS:
        return False
    return True


def _fifo_state_expression(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return (
        f"CASE WHEN {prefix}phase IN ('host_preflight','training_preflight') "
        f"THEN (SELECT state FROM autodl_preflight_attempt "
        f"WHERE remote_task_id={prefix}id) ELSE {prefix}state END"
    )


def _fifo_active_expression(alias: str) -> str:
    state = _fifo_state_expression(alias)
    return (
        f"(({alias}.phase IN ('host_preflight','training_preflight') "
        f"AND {state} IN ('staging','running','remote_unknown')) OR "
        f"({alias}.phase NOT IN ('host_preflight','training_preflight') "
        f"AND {state} IN ('submitting','running','remote_unknown','cancelling')))"
    )


def find_remote_task_by_request(
    connection: sqlite3.Connection, request_id: str
) -> RemoteTask | None:
    row = connection.execute(
        "SELECT * FROM autodl_remote_task WHERE request_id = ?", (request_id,)
    ).fetchone()
    return RemoteTask.from_row(row) if row is not None else None


def find_active_remote_task(connection: sqlite3.Connection, profile_id: str) -> RemoteTask | None:
    row = connection.execute(
        f"""
        SELECT task.* FROM autodl_remote_task AS task
        WHERE task.profile_id = ?
          AND {_fifo_active_expression('task')}
        ORDER BY task.queue_seq LIMIT 1
        """,
        (profile_id,),
    ).fetchone()
    return RemoteTask.from_row(row) if row is not None else None


def remote_task_queue_status(connection: sqlite3.Connection, task_id: str) -> dict[str, Any]:
    """Return durable FIFO position and whether a queued task is claimable."""
    task = get_remote_task(connection, task_id)
    queued = connection.execute(
        f"""
        SELECT task.id FROM autodl_remote_task AS task
        WHERE task.profile_id=? AND {_fifo_state_expression('task')}='queued'
        ORDER BY task.queue_seq
        """,
        (task.profile_id,),
    ).fetchall()
    head_id = str(queued[0]["id"]) if queued else None
    queue_position = next(
        (
            index
            for index, row in enumerate(queued, start=1)
            if str(row["id"]) == task.id
        ),
        None,
    )
    active = find_active_remote_task(connection, task.profile_id)
    return {
        "profile_id": task.profile_id,
        "queue_seq": task.queue_seq,
        "queue_position": queue_position,
        "queue_head_id": head_id,
        "is_queue_head": task.id == head_id,
        "active_task_id": active.id if active is not None else None,
        "claimable": task.id == head_id and active is None,
    }


def next_remote_task_queue_seq(
    connection: sqlite3.Connection, profile_id: str
) -> int:
    """Allocate the next per-profile sequence inside a caller-owned write transaction.

    Callers that must insert a phase-specific link row atomically with the
    ``autodl_remote_task`` row use this primitive after ``BEGIN IMMEDIATE``.
    Keeping the transaction at the caller lets the task row and its owning
    inference/training attempt become visible together without holding a
    transaction across any SSH operation.
    """

    if not connection.in_transaction:
        raise RuntimeError("remote task queue allocation requires an active transaction")
    return int(
        connection.execute(
            "SELECT coalesce(max(queue_seq), 0) + 1 "
            "FROM autodl_remote_task WHERE profile_id=?",
            (profile_id,),
        ).fetchone()[0]
    )


def list_remote_tasks(
    connection: sqlite3.Connection, profile_id: str | None = None
) -> list[RemoteTask]:
    if profile_id is None:
        rows = connection.execute(
            "SELECT * FROM autodl_remote_task ORDER BY profile_id, queue_seq"
        )
    else:
        rows = connection.execute(
            """
            SELECT * FROM autodl_remote_task
            WHERE profile_id = ? ORDER BY queue_seq
            """,
            (profile_id,),
        )
    return [RemoteTask.from_row(row) for row in rows]


def create_bootstrap_task(
    connection: sqlite3.Connection, *, profile_id: str, request_id: str
) -> tuple[RemoteTask, bool]:
    existing = find_remote_task_by_request(connection, request_id)
    if existing is not None:
        if existing.profile_id != profile_id or existing.phase != BOOTSTRAP_PHASE:
            raise AutoDLError(
                "request_id_conflict",
                "request_id already belongs to another AutoDL remote task",
                status_code=409,
            )
        return existing, False
    runner_hash = _sha256_file(bootstrap_runner_path())
    lock_hash = current_toolchain_lock_sha256()
    task_id = f"remote-task-{uuid.uuid4().hex}"
    run_id = f"mf0-{BOOTSTRAP_PHASE}-{uuid.uuid4().hex}"
    remote_relpath = f"jobs/{task_id}"
    input_fingerprint = hashlib.sha256(
        json.dumps(
            {
                "profile_id": profile_id,
                "phase": BOOTSTRAP_PHASE,
                "runner_sha256": runner_hash,
                "toolchain_lock_sha256": lock_hash,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    try:
        # Queue sequence allocation and request-id insertion are one immediate
        # transaction, so concurrent writers cannot claim the same FIFO slot.
        connection.execute("BEGIN IMMEDIATE")
        existing = find_remote_task_by_request(connection, request_id)
        if existing is not None:
            connection.rollback()
            if existing.profile_id != profile_id or existing.phase != BOOTSTRAP_PHASE:
                raise AutoDLError(
                    "request_id_conflict",
                    "request_id already belongs to another AutoDL remote task",
                    status_code=409,
                )
            return existing, False
        queue_seq = next_remote_task_queue_seq(connection, profile_id)
        connection.execute(
            """
            INSERT INTO autodl_remote_task(
                id, profile_id, phase, attempt_no, request_id, run_id, input_fingerprint, state,
                queue_seq, runner_sha256, toolchain_lock_sha256, remote_relpath
            ) VALUES (?, ?, ?, 1, ?, ?, ?, 'queued', ?, ?, ?, ?)
            """,
            (
                task_id,
                profile_id,
                BOOTSTRAP_PHASE,
                request_id,
                run_id,
                input_fingerprint,
                queue_seq,
                runner_hash,
                lock_hash,
                remote_relpath,
            ),
        )
        connection.commit()
    except sqlite3.Error as error:
        connection.rollback()
        existing = find_remote_task_by_request(connection, request_id)
        if existing is not None:
            if existing.profile_id != profile_id or existing.phase != BOOTSTRAP_PHASE:
                raise AutoDLError(
                    "request_id_conflict",
                    "request_id already belongs to another AutoDL remote task",
                    status_code=409,
                ) from error
            return existing, False
        raise AutoDLError(
            "remote_task_conflict", "failed to create AutoDL remote task", status_code=409
        ) from error
    return get_remote_task(connection, task_id), True


def claim_remote_task(connection: sqlite3.Connection, task_id: str) -> RemoteTask:
    """Atomically promote the sole FIFO head into the active submitting slot."""
    try:
        connection.execute("BEGIN IMMEDIATE")
        task = get_remote_task(connection, task_id)
        if task.state != "queued":
            connection.rollback()
            raise AutoDLError(
                "remote_task_state_conflict",
                f"AutoDL remote task is not queued: {task.state}",
                status_code=409,
            )
        cursor = connection.execute(
            """
            UPDATE autodl_remote_task AS task
            SET state='submitting',
                started_at=COALESCE(started_at, ?),
                error_code=NULL
            WHERE task.id=? AND task.state='queued'
              AND NOT EXISTS (
                  SELECT 1 FROM autodl_remote_task AS active
                  WHERE active.profile_id=task.profile_id
                    AND active.id != task.id
                    AND active.state IN ('submitting', 'running', 'remote_unknown', 'cancelling')
              )
              AND NOT EXISTS (
                  SELECT 1 FROM autodl_remote_task AS earlier
                  WHERE earlier.profile_id=task.profile_id
                    AND earlier.state='queued'
                    AND earlier.queue_seq < task.queue_seq
              )
            """,
            (datetime.now(UTC).isoformat(), task_id),
        )
        if cursor.rowcount != 1:
            connection.rollback()
            raise AutoDLError(
                "remote_task_not_queue_head",
                "only the queue head without an active task can submit",
                status_code=409,
            )
        connection.commit()
    except sqlite3.Error as error:
        connection.rollback()
        raise AutoDLError(
            "remote_task_claim_conflict", "failed to claim the AutoDL FIFO head", status_code=409
        ) from error
    return get_remote_task(connection, task_id)


def claim_preflight_remote_task(
    connection: sqlite3.Connection, task_id: str
) -> RemoteTask:
    """Atomically reserve the FIFO head for a linked preflight attempt."""
    try:
        connection.execute("BEGIN IMMEDIATE")
        task = get_remote_task(connection, task_id)
        attempt_id = get_linked_preflight_attempt_id(connection, task_id)
        if task.phase not in PREFLIGHT_PHASES or attempt_id is None:
            connection.rollback()
            raise AutoDLError(
                "preflight_remote_task_invalid", "AutoDL FIFO task is not linked to preflight"
            )
        cursor = connection.execute(
            f"""
            UPDATE autodl_preflight_attempt AS attempt
            SET state='staging', started_at=COALESCE(started_at, ?), error_code=NULL
            WHERE attempt.id=? AND attempt.state='queued'
              AND NOT EXISTS (
                  SELECT 1 FROM autodl_remote_task AS active
                  WHERE active.profile_id=? AND active.id != ?
                    AND {_fifo_active_expression('active')}
              )
              AND NOT EXISTS (
                  SELECT 1 FROM autodl_remote_task AS earlier
                  WHERE earlier.profile_id=? AND earlier.queue_seq < ?
                    AND {_fifo_state_expression('earlier')}='queued'
              )
            """,
            (
                datetime.now(UTC).isoformat(),
                attempt_id,
                task.profile_id,
                task.id,
                task.profile_id,
                task.queue_seq,
            ),
        )
        if cursor.rowcount != 1:
            connection.rollback()
            raise AutoDLError(
                "remote_task_not_queue_head",
                "only the queue head without an active task can submit",
                status_code=409,
            )
        connection.commit()
    except sqlite3.Error as error:
        connection.rollback()
        raise AutoDLError(
            "remote_task_claim_conflict", "failed to claim the AutoDL FIFO head", status_code=409
        ) from error
    _LOCAL_PREFLIGHT_CLAIMS.add(task_id)
    return get_remote_task(connection, task_id)


def transition_remote_task(
    connection: sqlite3.Connection,
    task_id: str,
    *,
    expected_state: str,
    state: str,
    submission_receipt_relpath: str | None = None,
    submission_receipt_sha256: str | None = None,
    phase_receipt_relpath: str | None = None,
    phase_receipt_sha256: str | None = None,
    error_code: str | None = None,
    increment_attempt: bool = False,
) -> RemoteTask:
    if state not in REMOTE_TASK_STATES or expected_state not in REMOTE_TASK_STATES:
        raise ValueError("invalid AutoDL remote task state")
    if expected_state in TERMINAL_TASK_STATES:
        raise AutoDLError("remote_task_terminal", "终态 AutoDL 远端任务不可回写", status_code=409)
    if state not in REMOTE_TASK_TRANSITIONS.get(expected_state, set()):
        raise AutoDLError(
            "remote_task_transition_invalid",
            f"非法 AutoDL 远端任务状态转换：{expected_state} -> {state}",
            status_code=409,
        )
    if increment_attempt and not (
        expected_state in {"submitting", "remote_unknown"} and state == "submitting"
    ):
        raise ValueError("attempt can only increment when replaying an unfinished submission")
    if expected_state == "queued" and state == "submitting":
        # Keep the established transition API but make queued submission
        # impossible without the atomic FIFO claim primitive.
        return claim_remote_task(connection, task_id)
    now = datetime.now(UTC).isoformat()
    started_at = now if state == "submitting" else None
    finished_at = now if state in TERMINAL_TASK_STATES else None
    cursor = connection.execute(
        """
        UPDATE autodl_remote_task
        SET state = ?,
            attempt_no = attempt_no + ?,
            started_at = COALESCE(started_at, ?),
            finished_at = COALESCE(finished_at, ?),
            submission_receipt_relpath = COALESCE(?, submission_receipt_relpath),
            submission_receipt_sha256 = COALESCE(?, submission_receipt_sha256),
            phase_receipt_relpath = COALESCE(?, phase_receipt_relpath),
            phase_receipt_sha256 = COALESCE(?, phase_receipt_sha256),
            error_code = CASE
                WHEN ? IN ('submitting', 'running', 'succeeded') THEN NULL
                ELSE COALESCE(?, error_code)
            END
        WHERE id = ? AND state = ?
        """,
        (
            state,
            1 if increment_attempt else 0,
            started_at,
            finished_at,
            submission_receipt_relpath,
            submission_receipt_sha256,
            phase_receipt_relpath,
            phase_receipt_sha256,
            state,
            error_code,
            task_id,
            expected_state,
        ),
    )
    if cursor.rowcount != 1:
        connection.rollback()
        current = get_remote_task(connection, task_id)
        raise AutoDLError(
            "remote_task_state_conflict",
            f"AutoDL 远端任务状态已从 {expected_state} 变为 {current.state}",
            status_code=409,
        )
    connection.commit()
    return get_remote_task(connection, task_id)


def has_succeeded_bootstrap(
    connection: sqlite3.Connection, *, profile_id: str, toolchain_lock_sha256: str
) -> bool:
    row = connection.execute(
        """
        SELECT 1 FROM autodl_remote_task
        WHERE profile_id = ? AND phase = ? AND toolchain_lock_sha256 = ? AND state = 'succeeded'
        LIMIT 1
        """,
        (profile_id, BOOTSTRAP_PHASE, toolchain_lock_sha256),
    ).fetchone()
    return row is not None


def execute_remote_bootstrap(
    *,
    backend: SshBackend,
    profile: RemoteProfile,
    secret: str | None,
    known_hosts_path: Path,
    task: RemoteTask,
) -> RemoteBootstrapResult:
    marker = profile.instance_marker or ""
    session = None
    launch_attempted = False
    try:
        session = backend.connect(profile, secret=secret, known_hosts_path=known_hosts_path)
        marker = ensure_instance_marker(session, profile.instance_marker)
        task_dir = _task_dir(task)
        runner_path = bootstrap_runner_path()
        lock_path = toolchain_lock_path()
        requirements_path = python_requirements_lock_path()
        remote_runner = _remote_runner(task)
        remote_lock = _remote_lock(task)
        remote_requirements = _remote_requirements_lock(task)
        remote_submission_receipt = _submission_receipt_path(task)
        session.mkdir_p(task_dir)
        _stage_exact_remote_asset(
            session,
            path=remote_runner,
            data=runner_path.read_bytes(),
            expected_sha256=task.runner_sha256,
            label="bootstrap runner",
        )
        _stage_exact_remote_asset(
            session,
            path=remote_lock,
            data=lock_path.read_bytes(),
            expected_sha256=task.toolchain_lock_sha256,
            label="toolchain lock",
        )
        requirements_hash = hashlib.sha256(requirements_path.read_bytes()).hexdigest()
        _stage_exact_remote_asset(
            session,
            path=remote_requirements,
            data=requirements_path.read_bytes(),
            expected_sha256=requirements_hash,
            label="Python requirements lock",
        )
        command_parts = [
            "python3",
            remote_runner,
            "submit",
            "--workspace",
            REMOTE_ROOT,
            "--task-dir",
            task_dir,
            "--run-id",
            task.run_id,
            "--request-id",
            task.request_id,
            "--toolchain-lock",
            remote_lock,
            "--expected-toolchain-lock-sha256",
            task.toolchain_lock_sha256,
            "--requirements-lock",
            remote_requirements,
            "--expected-requirements-lock-sha256",
            requirements_hash,
            "--expected-runner-sha256",
            task.runner_sha256,
            "--submission-receipt",
            remote_submission_receipt,
        ]
        launch_attempted = True
        result = session.run(" ".join(_quote(item) for item in command_parts), timeout=90.0)
        if not session.exists(remote_submission_receipt, after_launch=True):
            raise AutoDLError("submission_receipt_missing", "远端工具链 bootstrap 未生成提交收据")
        submission = session.read_bytes(remote_submission_receipt)
        stdout_payload = _validate_submission_receipt(result.stdout, task=task, task_dir=task_dir)
        submission_payload = _validate_submission_receipt(submission, task=task, task_dir=task_dir)
        if submission != result.stdout:
            raise AutoDLError("submission_receipt_invalid", "提交 stdout 与远端收据不一致")
        if stdout_payload != submission_payload:
            raise AutoDLError("submission_receipt_invalid", "提交 stdout 与远端收据语义不一致")
        remote_state = str(submission_payload["state"])
        failed = remote_state == "failed"
        if (failed and result.exit_code == 0) or (not failed and result.exit_code != 0):
            raise AutoDLError("submission_receipt_invalid", "提交收据状态与退出码冲突")
        phase_receipt: bytes | None = None
        if failed:
            phase_path = _phase_receipt_path(task)
            if not session.exists(phase_path, after_launch=True):
                raise AutoDLError("phase_receipt_missing", "失败工具链提交缺少阶段收据")
            phase_receipt = session.read_bytes(phase_path)
            phase_payload = _validate_phase_receipt(phase_receipt, task=task)
            if phase_payload["state"] != "failed":
                raise AutoDLError("phase_receipt_invalid", "失败提交与阶段收据状态冲突")
            if phase_payload.get("error") != submission_payload.get("error"):
                raise AutoDLError("phase_receipt_invalid", "失败提交与阶段收据错误不一致")
        return RemoteBootstrapResult(
            marker=marker,
            state="failed" if failed else "running",
            error_code="bootstrap_submit_failed" if failed else None,
            submission_receipt_bytes=submission,
            stdout=result.stdout,
            stderr=result.stderr,
            phase_receipt_bytes=phase_receipt,
        )
    except AutoDLError as error:
        return RemoteBootstrapResult(
            marker=marker,
            state="remote_unknown" if launch_attempted else "failed",
            error_code="remote_unknown" if launch_attempted else error.code,
            submission_receipt_bytes=None,
            stdout=b"",
            stderr=str(error).encode("utf-8"),
            phase_receipt_bytes=None,
        )
    except Exception as error:  # noqa: BLE001 - never leave a local task in submitting.
        return RemoteBootstrapResult(
            marker=marker,
            state="remote_unknown" if launch_attempted else "failed",
            error_code="remote_unknown" if launch_attempted else "bootstrap_controller_error",
            submission_receipt_bytes=None,
            stdout=b"",
            stderr=f"{type(error).__name__}: {error}".encode("utf-8", errors="replace"),
            phase_receipt_bytes=None,
        )
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


def reconcile_remote_task(
    *,
    backend: SshBackend,
    profile: RemoteProfile,
    secret: str | None,
    known_hosts_path: Path,
    task: RemoteTask,
) -> RemoteReconcileResult:
    if task.state not in {"submitting", "running", "remote_unknown"}:
        return RemoteReconcileResult(
            marker=profile.instance_marker or "",
            state=task.state,
            error_code=None,
            phase_receipt_bytes=None,
            runtime_manifest_bytes=None,
            stdout=b"",
            stderr=b"",
        )
    marker = profile.instance_marker or ""
    session = None
    try:
        session = backend.connect(profile, secret=secret, known_hosts_path=known_hosts_path)
        marker = ensure_instance_marker(session, profile.instance_marker)
        task_dir = _task_dir(task)
        command_parts = [
            "python3",
            _remote_runner(task),
            "reconcile",
            "--task-dir",
            task_dir,
            "--run-id",
            task.run_id,
            "--request-id",
            task.request_id,
        ]
        result = session.run(" ".join(_quote(item) for item in command_parts), timeout=90.0)
        if result.exit_code != 0:
            raise AutoDLError("bootstrap_reconcile_failed", "远端工具链 bootstrap 对账命令失败")
        payload = _parse_json_object(
            result.stdout,
            error_code="reconcile_receipt_invalid",
            message="远端工具链对账结果不是有效 JSON 对象",
        )
        expected = {
            "schema": "model-factory-autodl-reconcile/v1",
            "request_id": task.request_id,
            "run_id": task.run_id,
            "phase": BOOTSTRAP_PHASE,
        }
        for key, value in expected.items():
            if payload.get(key) != value:
                raise AutoDLError("reconcile_receipt_invalid", f"工具链对账字段不匹配：{key}")
        reported_state = payload.get("state")
        if reported_state not in {"running", "remote_unknown", *TERMINAL_TASK_STATES}:
            raise AutoDLError("reconcile_receipt_invalid", "工具链对账状态无效")
        tmux = payload.get("tmux")
        if (
            not isinstance(tmux, dict)
            or not isinstance(tmux.get("active"), bool)
            or tmux.get("session") != _tmux_session(task.run_id, task.request_id)
        ):
            raise AutoDLError("reconcile_receipt_invalid", "工具链对账 tmux 字段无效")
        if payload.get("status") is not None and not isinstance(payload["status"], dict):
            raise AutoDLError("reconcile_receipt_invalid", "工具链对账 status 字段无效")
        embedded_phase = payload.get("phase_receipt")
        if embedded_phase is None:
            if reported_state in TERMINAL_TASK_STATES:
                raise AutoDLError("reconcile_receipt_invalid", "终态工具链对账缺少阶段收据")
            return RemoteReconcileResult(
                marker=marker,
                state=reported_state,
                error_code=None if reported_state == "running" else "remote_unknown",
                phase_receipt_bytes=None,
                runtime_manifest_bytes=None,
                stdout=result.stdout,
                stderr=result.stderr,
            )
        if not isinstance(embedded_phase, dict):
            raise AutoDLError("reconcile_receipt_invalid", "工具链对账阶段收据字段无效")
        phase_path = _phase_receipt_path(task)
        if not session.exists(phase_path, after_launch=True):
            raise AutoDLError("phase_receipt_missing", "远端工具链阶段收据缺失")
        phase_bytes = session.read_bytes(phase_path)
        phase_receipt = _validate_phase_receipt(phase_bytes, task=task)
        if embedded_phase != phase_receipt:
            raise AutoDLError("phase_receipt_invalid", "远端对账与阶段收据不一致")
        if reported_state != phase_receipt["state"]:
            raise AutoDLError("reconcile_receipt_invalid", "工具链对账状态与阶段收据冲突")
        terminal_state = str(phase_receipt["state"])
        manifest: bytes | None = None
        if terminal_state == "succeeded":
            manifest_path = str(phase_receipt["runtime_manifest_path"])
            if manifest_path != _runtime_manifest_path(task):
                raise AutoDLError("phase_receipt_invalid", "runtime manifest 路径越界")
            manifest = session.read_bytes(manifest_path)
            if hashlib.sha256(manifest).hexdigest() != phase_receipt["runtime_manifest_sha256"]:
                raise AutoDLError("phase_receipt_invalid", "runtime manifest hash 不匹配")
            _validate_runtime_manifest(manifest, task=task)
        return RemoteReconcileResult(
            marker=marker,
            state=terminal_state,
            error_code=phase_receipt.get("error") if terminal_state == "failed" else None,
            phase_receipt_bytes=phase_bytes,
            runtime_manifest_bytes=manifest,
            stdout=result.stdout,
            stderr=result.stderr,
        )
    except AutoDLError as error:
        return RemoteReconcileResult(
            marker=marker,
            state="remote_unknown",
            error_code=error.code,
            phase_receipt_bytes=None,
            runtime_manifest_bytes=None,
            stdout=b"",
            stderr=str(error).encode("utf-8"),
        )
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


def _write_nonreplace(path: Path, data: bytes) -> str:
    """Publish immutable local evidence, tolerating an exact crash replay.

    The remote operation can finish and one or more local artifacts can be fsynced
    before the SQLite state transition commits.  Replaying the same request must
    reuse those exact bytes.  A different payload at the same immutable path is
    still a hard conflict.
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    expected_sha256 = hashlib.sha256(data).hexdigest()
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        # A same-directory hard link is an atomic non-replacing publish on the
        # supported local filesystems.  A crash while writing can therefore only
        # leave an unreferenced temp file, never a truncated immutable receipt.
        os.link(temporary, path)
    except FileExistsError as error:
        try:
            existing = path.read_bytes()
        except OSError as read_error:
            raise AutoDLError(
                "local_receipt_conflict", "本机 AutoDL 收据已存在但无法校验", status_code=409
            ) from read_error
        if existing != data:
            raise AutoDLError(
                "local_receipt_conflict", "本机 AutoDL 收据已存在且内容冲突", status_code=409
            ) from error
    finally:
        temporary.unlink(missing_ok=True)
    return expected_sha256


def _task_artifact_dir(data_home: Path, task: RemoteTask) -> Path:
    return data_home / "workspace" / "autodl" / "remote-tasks" / task.id


def _task_attempt_artifact_dir(data_home: Path, task: RemoteTask) -> Path:
    return _task_artifact_dir(data_home, task) / "attempts" / f"{task.attempt_no:04d}"


def persist_bootstrap_submission(
    *,
    connection: sqlite3.Connection,
    data_home: Path,
    task: RemoteTask,
    result: RemoteBootstrapResult,
) -> RemoteTask:
    artifact_dir = _task_artifact_dir(data_home, task)
    attempt_dir = _task_attempt_artifact_dir(data_home, task)
    _write_nonreplace(attempt_dir / "submit.stdout", result.stdout)
    _write_nonreplace(attempt_dir / "submit.stderr", result.stderr)
    receipt_relpath: str | None = None
    receipt_hash: str | None = None
    phase_relpath: str | None = None
    phase_hash: str | None = None
    if result.submission_receipt_bytes is not None:
        receipt_path = artifact_dir / "submission-receipt.json"
        receipt_hash = _write_nonreplace(receipt_path, result.submission_receipt_bytes)
        receipt_relpath = receipt_path.relative_to(data_home).as_posix()
    if result.phase_receipt_bytes is not None:
        phase_path = artifact_dir / "phase-receipt.json"
        phase_hash = _write_nonreplace(phase_path, result.phase_receipt_bytes)
        phase_relpath = phase_path.relative_to(data_home).as_posix()
    if (
        result.state == "failed"
        and result.submission_receipt_bytes is not None
        and result.phase_receipt_bytes is None
    ):
        raise AutoDLError("phase_receipt_missing", "失败工具链提交缺少本机阶段收据")
    return transition_remote_task(
        connection,
        task.id,
        expected_state="submitting",
        state=result.state,
        submission_receipt_relpath=receipt_relpath,
        submission_receipt_sha256=receipt_hash,
        phase_receipt_relpath=phase_relpath,
        phase_receipt_sha256=phase_hash,
        error_code=result.error_code,
    )


def persist_reconcile_result(
    *,
    connection: sqlite3.Connection,
    data_home: Path,
    task: RemoteTask,
    result: RemoteReconcileResult,
) -> RemoteTask:
    if task.state not in {"submitting", "running", "remote_unknown"}:
        return task
    if result.state == task.state and result.phase_receipt_bytes is None:
        return task
    artifact_dir = _task_artifact_dir(data_home, task)
    receipt_relpath: str | None = None
    receipt_hash: str | None = None
    if result.phase_receipt_bytes is not None:
        receipt_path = artifact_dir / "phase-receipt.json"
        receipt_hash = _write_nonreplace(receipt_path, result.phase_receipt_bytes)
        receipt_relpath = receipt_path.relative_to(data_home).as_posix()
    if result.runtime_manifest_bytes is not None:
        _write_nonreplace(artifact_dir / "runtime-manifest.json", result.runtime_manifest_bytes)
    return transition_remote_task(
        connection,
        task.id,
        expected_state=task.state,
        state=result.state,
        phase_receipt_relpath=receipt_relpath,
        phase_receipt_sha256=receipt_hash,
        error_code=result.error_code,
    )
