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
from model_factory.autodl.remote_tasks import (
    consume_stale_preflight_claim,
    next_remote_task_queue_seq,
    python_requirements_lock_path,
    remote_task_queue_status,
    remote_runtime_paths,
    release_local_preflight_claim,
    toolchain_lock_path,
)
from model_factory.autodl.ssh import REMOTE_ROOT, SshBackend, ensure_instance_marker
from model_factory.mf0.contracts import (
    load_model_lock,
    load_toolchain_lock,
    preflight_runner_path,
    sha256_file,
)


ATTEMPT_STATES = {
    "queued",
    "staging",
    "running",
    "succeeded",
    "failed",
    "remote_unknown",
}
TERMINAL_STATES = {"succeeded", "failed", "remote_unknown"}
INTERRUPTED_ERROR = "preflight_interrupted"
NETWORK_SCHEMA = "model-factory-network-preflight/v1"
NETWORK_STAGES = ("configuration", "dns", "tcp", "tls", "http_semantic")
NETWORK_CHECK_SPECS = (
    ("git.llama_factory.revision", "git_revision"),
    ("git.llama_cpp.revision", "git_revision"),
    ("pypi.cmake.version", "pypi_wheel_download"),
    ("hf.qwen25_7b.revision", "hf_revision"),
    ("hf.qwen3_8b.revision", "hf_revision"),
)


@dataclass(frozen=True, slots=True)
class PreflightAttempt:
    id: str
    profile_id: str
    phase: str
    attempt_no: int
    request_id: str
    run_id: str
    input_fingerprint: str
    state: str
    remote_task_id: str
    runner_sha256: str
    toolchain_lock_sha256: str
    remote_relpath: str
    receipt_relpath: str | None
    receipt_sha256: str | None
    exit_code: int | None
    error_code: str | None
    created_at: str
    started_at: str | None
    finished_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "PreflightAttempt":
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
            "remote_task_id": self.remote_task_id,
            "runner_sha256": self.runner_sha256,
            "toolchain_lock_sha256": self.toolchain_lock_sha256,
            "remote_relpath": self.remote_relpath,
            "receipt_relpath": self.receipt_relpath,
            "receipt_sha256": self.receipt_sha256,
            "exit_code": self.exit_code,
            "error_code": self.error_code,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


@dataclass(frozen=True, slots=True)
class RemotePreflightResult:
    marker: str
    state: str
    exit_code: int | None
    error_code: str | None
    receipt_bytes: bytes | None
    stdout: bytes
    stderr: bytes


def get_attempt(connection: sqlite3.Connection, attempt_id: str) -> PreflightAttempt:
    row = connection.execute(
        "SELECT * FROM autodl_preflight_attempt WHERE id = ?", (attempt_id,)
    ).fetchone()
    if row is None:
        raise AutoDLError("preflight_not_found", "AutoDL preflight 记录不存在", status_code=404)
    return PreflightAttempt.from_row(row)


def find_attempt_by_request(
    connection: sqlite3.Connection, request_id: str
) -> PreflightAttempt | None:
    row = connection.execute(
        "SELECT * FROM autodl_preflight_attempt WHERE request_id = ?", (request_id,)
    ).fetchone()
    if row is None:
        return None
    attempt = PreflightAttempt.from_row(row)
    if attempt.state in {"staging", "running"} and consume_stale_preflight_claim(
        attempt.remote_task_id
    ):
        recover_interrupted_preflight_attempt(connection, attempt.id)
        attempt = get_attempt(connection, attempt.id)
    return attempt


def recover_interrupted_preflight_attempt(
    connection: sqlite3.Connection, attempt_id: str
) -> bool:
    """Atomically fail one synchronous preflight and release local ownership."""

    attempt = get_attempt(connection, attempt_id)
    now = datetime.now(UTC).isoformat()
    recovered = False
    try:
        connection.execute("BEGIN IMMEDIATE")
        cursor = connection.execute(
            """
            UPDATE autodl_preflight_attempt
            SET state='failed', error_code=?, finished_at=COALESCE(finished_at, ?)
            WHERE id=? AND state IN ('staging', 'running')
            """,
            (INTERRUPTED_ERROR, now, attempt_id),
        )
        recovered = cursor.rowcount == 1
        current = get_attempt(connection, attempt_id)
        if current.state not in TERMINAL_STATES:
            connection.rollback()
            return False
        parent = connection.execute(
            """
            UPDATE autodl_remote_task
            SET state=?, error_code=?, finished_at=COALESCE(finished_at, ?)
            WHERE id=?
              AND phase IN ('host_preflight', 'training_preflight')
              AND state NOT IN (
                  'succeeded', 'failed', 'resume_available', 'interrupted',
                  'remote_lost', 'cancelled'
              )
            """,
            (current.state, current.error_code, current.finished_at or now, current.remote_task_id),
        )
        if parent.rowcount != 1:
            parent_state = connection.execute(
                "SELECT state,error_code FROM autodl_remote_task WHERE id=?",
                (current.remote_task_id,),
            ).fetchone()
            if (
                parent_state is None
                or parent_state["state"] != current.state
                or parent_state["error_code"] != current.error_code
            ):
                raise AutoDLError(
                    "preflight_remote_task_invalid",
                    "preflight FIFO parent cannot be interrupted consistently",
                )
        connection.commit()
        return recovered
    except BaseException:
        connection.rollback()
        raise
    finally:
        release_local_preflight_claim(attempt.remote_task_id)


def recover_stale_preflight_attempts(connection: sqlite3.Connection) -> int:
    """Fail controller-owned in-flight attempts left behind by a prior process.

    A preflight is synchronous and has no detached remote runner to reconcile.
    Therefore a surviving ``staging``/``running`` row proves that the controller
    died before it could persist a result; keeping it active would permanently
    block the per-profile FIFO.
    """

    stale = connection.execute(
        """
        SELECT id,remote_task_id FROM autodl_preflight_attempt
        WHERE state IN ('staging', 'running') ORDER BY created_at,id
        """
    ).fetchall()
    recovered = 0
    for row in stale:
        task_id = str(row["remote_task_id"])
        if consume_stale_preflight_claim(task_id):
            recovered += int(
                recover_interrupted_preflight_attempt(connection, str(row["id"]))
            )
    return recovered


def list_attempts(
    connection: sqlite3.Connection, profile_id: str | None = None
) -> list[PreflightAttempt]:
    if profile_id:
        rows = connection.execute(
            """
            SELECT * FROM autodl_preflight_attempt
            WHERE profile_id = ? ORDER BY created_at DESC, id DESC
            """,
            (profile_id,),
        )
    else:
        rows = connection.execute(
            "SELECT * FROM autodl_preflight_attempt ORDER BY created_at DESC, id DESC"
        )
    return [PreflightAttempt.from_row(row) for row in rows]


def create_attempt(
    connection: sqlite3.Connection,
    *,
    profile_id: str,
    phase: str,
    request_id: str,
) -> tuple[PreflightAttempt, bool]:
    if phase not in {"host", "training"}:
        raise AutoDLError("preflight_phase_invalid", "preflight 阶段只能是 host 或 training")
    existing = find_attempt_by_request(connection, request_id)
    if existing is not None:
        if existing.profile_id != profile_id or existing.phase != phase:
            raise AutoDLError(
                "request_id_conflict",
                "request_id 已用于另一项 preflight",
                status_code=409,
            )
        return existing, False
    attempt_id = f"preflight-{uuid.uuid4().hex}"
    run_id = f"mf0-{phase}-{uuid.uuid4().hex}"
    runner_hash = sha256_file(preflight_runner_path())
    lock_hash = sha256_file(toolchain_lock_path())
    remote_relpath = f"preflights/{attempt_id}"
    remote_task_id = f"remote-task-{uuid.uuid4().hex}"
    remote_phase = f"{phase}_preflight"
    input_fingerprint = hashlib.sha256(
        json.dumps(
            {
                "profile_id": profile_id,
                "phase": phase,
                "runner_sha256": runner_hash,
                "toolchain_lock_sha256": lock_hash,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    try:
        connection.execute("BEGIN IMMEDIATE")
        existing = find_attempt_by_request(connection, request_id)
        if existing is not None:
            connection.rollback()
            if existing.profile_id != profile_id or existing.phase != phase:
                raise AutoDLError(
                    "request_id_conflict",
                    "request_id 已用于另一项 preflight",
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
                remote_task_id,
                profile_id,
                remote_phase,
                request_id,
                run_id,
                input_fingerprint,
                queue_seq,
                runner_hash,
                lock_hash,
                remote_relpath,
            ),
        )
        connection.execute(
            """
            INSERT INTO autodl_preflight_attempt(
                id, profile_id, phase, attempt_no, request_id, run_id, input_fingerprint, state,
                runner_sha256, toolchain_lock_sha256, remote_relpath, remote_task_id
            ) VALUES (?, ?, ?, 1, ?, ?, ?, 'queued', ?, ?, ?, ?)
            """,
            (
                attempt_id,
                profile_id,
                phase,
                request_id,
                run_id,
                input_fingerprint,
                runner_hash,
                lock_hash,
                remote_relpath,
                remote_task_id,
            ),
        )
        connection.commit()
    except sqlite3.IntegrityError as error:
        connection.rollback()
        existing = find_attempt_by_request(connection, request_id)
        if existing is not None:
            return existing, False
        raise AutoDLError(
            "preflight_conflict", "创建 preflight 记录失败", status_code=409
        ) from error
    return get_attempt(connection, attempt_id), True


def preflight_queue_status(
    connection: sqlite3.Connection, attempt: PreflightAttempt
) -> dict[str, Any]:
    return remote_task_queue_status(connection, attempt.remote_task_id)


def transition_attempt(
    connection: sqlite3.Connection,
    attempt_id: str,
    *,
    expected_state: str,
    state: str,
    receipt_relpath: str | None = None,
    receipt_sha256: str | None = None,
    exit_code: int | None = None,
    error_code: str | None = None,
) -> PreflightAttempt:
    if state not in ATTEMPT_STATES:
        raise ValueError(f"invalid preflight state: {state}")
    now = datetime.now(UTC).isoformat()
    started_at = now if state == "staging" else None
    finished_at = now if state in TERMINAL_STATES else None
    cursor = connection.execute(
        """
        UPDATE autodl_preflight_attempt
        SET state = ?,
            started_at = COALESCE(started_at, ?),
            finished_at = COALESCE(finished_at, ?),
            receipt_relpath = COALESCE(?, receipt_relpath),
            receipt_sha256 = COALESCE(?, receipt_sha256),
            exit_code = COALESCE(?, exit_code),
            error_code = COALESCE(?, error_code)
        WHERE id = ? AND state = ?
        """,
        (
            state,
            started_at,
            finished_at,
            receipt_relpath,
            receipt_sha256,
            exit_code,
            error_code,
            attempt_id,
            expected_state,
        ),
    )
    if cursor.rowcount != 1:
        connection.rollback()
        current = get_attempt(connection, attempt_id)
        raise AutoDLError(
            "preflight_state_conflict",
            f"preflight 状态已从 {expected_state} 变为 {current.state}",
            status_code=409,
        )
    connection.commit()
    return get_attempt(connection, attempt_id)


def mirror_preflight_terminal_state(
    connection: sqlite3.Connection, attempt: PreflightAttempt
) -> None:
    if attempt.state not in TERMINAL_STATES:
        raise ValueError("preflight attempt is not terminal")
    cursor = connection.execute(
        """
        UPDATE autodl_remote_task
        SET state=?, finished_at=COALESCE(finished_at, ?), error_code=?
        WHERE id=? AND phase IN ('host_preflight','training_preflight')
        """,
        (
            attempt.state,
            attempt.finished_at,
            attempt.error_code,
            attempt.remote_task_id,
        ),
    )
    if cursor.rowcount != 1:
        connection.rollback()
        raise AutoDLError("preflight_remote_task_invalid", "preflight FIFO task is missing")
    connection.commit()
    release_local_preflight_claim(attempt.remote_task_id)


def _quote(value: str) -> str:
    return shlex.quote(value)


def _receipt_invalid(message: str) -> None:
    raise AutoDLError("preflight_receipt_invalid", message)


def _public_distribution_version(value: object) -> str | None:
    """Return the public release while preserving independent CUDA gates."""

    if not isinstance(value, str) or not value:
        return None
    return value.partition("+")[0]


def _canonical_sha256(value: object) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _expected_network_scope(phase: str) -> tuple[dict[str, Any], dict[str, bool]]:
    toolchain_lock = load_toolchain_lock()
    model_lock = load_model_lock()
    required_by_id = {
        "git.llama_factory.revision": phase == "host",
        "git.llama_cpp.revision": phase == "host",
        "pypi.cmake.version": phase == "host",
        "hf.qwen25_7b.revision": True,
        "hf.qwen3_8b.revision": True,
    }
    components = toolchain_lock["components"]
    candidates = {item["id"]: item for item in model_lock["candidates"]}
    exact_resources = {
        "git.llama_factory.revision": {
            "id": "git.llama_factory.revision",
            "kind": "git_revision",
            "origin": "https://github.com",
            "path": "/hiyouga/LLaMA-Factory.git/info/refs?service=git-upload-pack",
            "expected": components["llama_factory"]["revision"],
        },
        "git.llama_cpp.revision": {
            "id": "git.llama_cpp.revision",
            "kind": "git_revision",
            "origin": "https://github.com",
            "path": "/ggml-org/llama.cpp.git/info/refs?service=git-upload-pack",
            "expected": components["llama_cpp"]["revision"],
        },
        "pypi.cmake.version": {
            "id": "pypi.cmake.version",
            "kind": "pypi_wheel_download",
            "origin": "https://pypi.org",
            "path": "/pypi/cmake/"
            + toolchain_lock["runtime"]["required_packages"]["cmake"]
            + "/json",
            "expected": toolchain_lock["runtime"]["required_packages"]["cmake"],
        },
        "hf.qwen25_7b.revision": {
            "id": "hf.qwen25_7b.revision",
            "kind": "hf_revision",
            "origin": "https://huggingface.co",
            "path": "/Qwen/Qwen2.5-7B-Instruct/resolve/"
            + candidates["qwen25-7b-instruct"]["revision"]
            + "/config.json",
            "expected": candidates["qwen25-7b-instruct"]["revision"],
        },
        "hf.qwen3_8b.revision": {
            "id": "hf.qwen3_8b.revision",
            "kind": "hf_revision",
            "origin": "https://huggingface.co",
            "path": "/Qwen/Qwen3-8B/resolve/"
            + candidates["qwen3-8b-nonthinking"]["revision"]
            + "/config.json",
            "expected": candidates["qwen3-8b-nonthinking"]["revision"],
        },
    }
    scope_resources = [
        {
            "id": check_id,
            "required": required_by_id[check_id],
            "resource_sha256": _canonical_sha256(exact_resources[check_id]),
        }
        for check_id, _kind in NETWORK_CHECK_SPECS
    ]
    scope = {
        "phase": phase,
        "toolchain_lock_sha256": sha256_file(toolchain_lock_path()),
        "model_lock_sha256": sha256_file(
            Path(__file__).resolve().parents[1] / "mf0" / "config" / "model-candidates.lock.json"
        ),
        "model_candidate_scope": ["qwen25-7b-instruct", "qwen3-8b-nonthinking"],
        "resources": scope_resources,
    }
    return scope, required_by_id


def _validate_network_receipt(payload: dict[str, Any], *, phase: str) -> None:
    network = payload.get("network")
    if not isinstance(network, dict) or network.get("schema") != NETWORK_SCHEMA:
        _receipt_invalid("preflight network 回执缺失或 schema 无效")
    expected_scope, required_by_id = _expected_network_scope(phase)
    if network.get("phase") != phase or network.get("scope") != expected_scope:
        _receipt_invalid("preflight network scope 与冻结资产不匹配")
    if network.get("scope_sha256") != _canonical_sha256(expected_scope):
        _receipt_invalid("preflight network scope hash 无效")
    checks = network.get("checks")
    if not isinstance(checks, list) or len(checks) != len(NETWORK_CHECK_SPECS):
        _receipt_invalid("preflight network check 集合无效")
    checks_by_id = {
        item.get("id"): item
        for item in checks
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    if set(checks_by_id) != {item[0] for item in NETWORK_CHECK_SPECS}:
        _receipt_invalid("preflight network check ID 集合无效")
    expected_presentation = {
        "git.llama_factory.revision": (
            "https://github.com",
            "/hiyouga/LLaMA-Factory.git/info/refs?service=git-upload-pack",
        ),
        "git.llama_cpp.revision": (
            "https://github.com",
            "/ggml-org/llama.cpp.git/info/refs?service=git-upload-pack",
        ),
        "pypi.cmake.version": (
            "https://pypi.org",
            "/pypi/{package}/{version}/json -> files.pythonhosted.org/{wheel}",
        ),
        "hf.qwen25_7b.revision": (
            "https://huggingface.co",
            "/Qwen/Qwen2.5-7B-Instruct/resolve/{revision}/config.json",
        ),
        "hf.qwen3_8b.revision": (
            "https://huggingface.co",
            "/Qwen/Qwen3-8B/resolve/{revision}/config.json",
        ),
    }
    for check_id, expected_kind in NETWORK_CHECK_SPECS:
        check = checks_by_id[check_id]
        expected_resource = next(
            item for item in expected_scope["resources"] if item["id"] == check_id
        )
        if (
            check.get("kind") != expected_kind
            or check.get("required") is not required_by_id[check_id]
            or check.get("resource_sha256") != expected_resource["resource_sha256"]
            or check.get("status") not in {"pass", "fail"}
            or not isinstance(check.get("origin"), str)
            or not check["origin"].startswith("https://")
            or "@" in check["origin"]
            or "?" in check["origin"]
            or "#" in check["origin"]
            or not isinstance(check.get("path_template"), str)
            or (check.get("origin"), check.get("path_template")) != expected_presentation[check_id]
            or "#" in check["path_template"]
        ):
            _receipt_invalid(f"preflight network check 元数据无效：{check_id}")
        stages = check.get("stages")
        if not isinstance(stages, dict) or set(stages) != set(NETWORK_STAGES):
            _receipt_invalid(f"preflight network stage 集合无效：{check_id}")
        values = [stages[name] for name in NETWORK_STAGES]
        if any(
            not isinstance(stage, dict)
            or stage.get("status") not in {"pass", "fail", "not_run"}
            or set(stage) - {"status", "error_code", "status_code"}
            for stage in values
        ):
            _receipt_invalid(f"preflight network stage 结构无效：{check_id}")
        failed_indexes = [index for index, stage in enumerate(values) if stage["status"] == "fail"]
        if check["status"] == "pass":
            if check.get("failed_stage") is not None or any(
                stage["status"] != "pass" for stage in values
            ):
                _receipt_invalid(f"preflight network pass 聚合矛盾：{check_id}")
        else:
            if len(failed_indexes) != 1:
                _receipt_invalid(f"preflight network fail stage 无效：{check_id}")
            failed_index = failed_indexes[0]
            if check.get("failed_stage") != NETWORK_STAGES[failed_index]:
                _receipt_invalid(f"preflight network failed_stage 矛盾：{check_id}")
            if any(values[index]["status"] != "pass" for index in range(failed_index)):
                _receipt_invalid(f"preflight network stage 前缀无效：{check_id}")
            if any(
                values[index]["status"] != "not_run"
                for index in range(failed_index + 1, len(values))
            ):
                _receipt_invalid(f"preflight network stage 后缀无效：{check_id}")
            if not isinstance(values[failed_index].get("error_code"), str):
                _receipt_invalid(f"preflight network error_code 缺失：{check_id}")
    required_failed = any(
        check["required"] and check["status"] == "fail" for check in checks_by_id.values()
    )
    expected_network_status = "fail" if required_failed else "pass"
    expected_error = "required_network_check_failed" if required_failed else None
    if (
        network.get("status") != expected_network_status
        or network.get("error_code") != expected_error
    ):
        _receipt_invalid("preflight network required/status 聚合矛盾")
    top_status = payload.get("status")
    failures = payload.get("failures")
    if required_failed:
        expected_failures = {
            f"network:{check['id']}:{check['failed_stage']}:"
            f"{check['stages'][check['failed_stage']]['error_code']}"
            for check in checks_by_id.values()
            if check["required"] and check["status"] == "fail"
        }
        actual_failures = {
            item for item in failures if isinstance(item, str) and item.startswith("network:")
        }
        if top_status != "fail" or actual_failures != expected_failures:
            _receipt_invalid("preflight 总状态未反映 required network 失败")
    elif any(isinstance(item, str) and item.startswith("network:") for item in failures):
        _receipt_invalid("preflight failures 伪造 network 失败")


def _is_strict_instance_busy_receipt(
    payload: dict[str, Any], *, phase: str, exit_code: int
) -> bool:
    """Validate the one failure contract emitted before frozen inputs can be read.

    The runner takes the shared instance lock before collecting any host or model
    evidence.  A lock collision therefore cannot carry the ordinary five-check
    network scope, and must instead match this deliberately tiny receipt exactly.
    """

    if payload.get("failures") != ["instance_busy"]:
        return False
    expected_keys = {
        "schema",
        "run_id",
        "phase",
        "status",
        "generated_at",
        "platform",
        "disk",
        "tools",
        "network",
        "packages",
        "pip_freeze",
        "torch",
        "toolchain",
        "training_clis",
        "runner_sha256",
        "failures",
    }
    empty_objects = (
        "platform",
        "disk",
        "tools",
        "packages",
        "pip_freeze",
        "torch",
        "toolchain",
        "training_clis",
    )
    scope = {
        "phase": phase,
        "toolchain_lock_sha256": None,
        "model_lock_sha256": None,
        "model_candidate_scope": ["qwen25-7b-instruct", "qwen3-8b-nonthinking"],
        "resources": [],
    }
    expected_network = {
        "schema": NETWORK_SCHEMA,
        "phase": phase,
        "scope": scope,
        "scope_sha256": _canonical_sha256(scope),
        "status": "fail",
        "checks": [],
        "error_code": "instance_busy",
    }
    if (
        exit_code != 2
        or payload.get("status") != "fail"
        or set(payload) != expected_keys
        or not isinstance(payload.get("generated_at"), str)
        or not payload["generated_at"]
        or any(payload.get(key) != {} for key in empty_objects)
        or payload.get("network") != expected_network
    ):
        _receipt_invalid("preflight instance_busy 回执合同无效")
    return True


def _successful_command_record(
    value: object, *, label: str, executable: str | None = None
) -> dict[str, Any]:
    if not isinstance(value, dict):
        _receipt_invalid(f"training preflight 缺少命令证据：{label}")
    if value.get("available") is not True or value.get("exit_code") != 0:
        _receipt_invalid(f"training preflight 命令未通过：{label}")
    if executable is not None and value.get("executable") != executable:
        _receipt_invalid(f"training preflight 命令路径不匹配：{label}")
    if not isinstance(value.get("argv"), list):
        _receipt_invalid(f"training preflight 命令参数缺失：{label}")
    return value


def _validate_training_pass_receipt(payload: dict[str, Any], attempt: PreflightAttempt) -> None:
    paths = remote_runtime_paths(attempt.toolchain_lock_sha256)
    lock = load_toolchain_lock()
    components = lock["components"]

    if not isinstance(payload.get("generated_at"), str) or not payload["generated_at"]:
        _receipt_invalid("training preflight 缺少生成时间")
    platform_payload = payload.get("platform")
    if (
        not isinstance(platform_payload, dict)
        or platform_payload.get("system") != "Linux"
        or not isinstance(platform_payload.get("release"), str)
        or not platform_payload["release"]
        or not isinstance(platform_payload.get("machine"), str)
        or not platform_payload["machine"]
        or not isinstance(platform_payload.get("python"), str)
        or not platform_payload["python"].startswith(lock["runtime"]["python"]["major_minor"] + ".")
    ):
        _receipt_invalid("training preflight 平台证据无效")

    workspace = payload.get("workspace")
    if (
        not isinstance(workspace, dict)
        or workspace.get("path") != REMOTE_ROOT
        or not isinstance(workspace.get("free_bytes"), int)
        or workspace["free_bytes"] < 120 * 1024**3
        or not isinstance(workspace.get("total_bytes"), int)
        or workspace["total_bytes"] < workspace["free_bytes"]
    ):
        _receipt_invalid("training preflight 工作盘证据无效")

    _successful_command_record(payload.get("nvidia_smi"), label="nvidia-smi")
    nvidia = payload["nvidia_smi"]
    if not isinstance(nvidia.get("stdout"), str) or not nvidia["stdout"].strip():
        _receipt_invalid("training preflight 缺少 GPU 清单")

    tools = payload.get("tools")
    if not isinstance(tools, dict):
        _receipt_invalid("training preflight 工具证据无效")
    for tool in ("git", "tmux", "nvcc", "gcc", "cmake"):
        _successful_command_record(
            tools.get(tool),
            label=tool,
            executable=f"{paths['venv_dir']}/bin/cmake" if tool == "cmake" else None,
        )
    expected_cuda_toolkit = lock["runtime"]["cuda"]["toolkit_major_minor"]
    if tools["nvcc"].get("toolkit_major_minor") != expected_cuda_toolkit:
        _receipt_invalid("training preflight nvcc toolkit does not match the frozen lock")

    packages = payload.get("python_packages")
    required_packages = lock["runtime"]["required_packages"]
    receipt_packages = {**required_packages, "safetensors": "0.8.0"}
    if not isinstance(packages, dict) or set(packages) != set(receipt_packages):
        _receipt_invalid("training preflight Python 包集合无效")
    for name, expected_version in receipt_packages.items():
        item = packages[name]
        actual_version = item.get("version") if isinstance(item, dict) else None
        version_matches = (
            _public_distribution_version(actual_version) == expected_version
            if name in {"torch", "torchvision", "torchaudio"}
            else actual_version == expected_version
        )
        if not isinstance(item, dict) or item.get("importable") is not True or not version_matches:
            _receipt_invalid(f"training preflight Python 包版本或可用性无效：{name}")

    torch_runtime = payload.get("torch_runtime")
    if (
        not isinstance(torch_runtime, dict)
        or torch_runtime.get("importable") is not True
        or torch_runtime.get("cuda_available") is not True
        or _public_distribution_version(torch_runtime.get("version")) != required_packages["torch"]
        or not isinstance(torch_runtime.get("cuda_version"), str)
        or not torch_runtime["cuda_version"].startswith(
            lock["runtime"]["cuda"]["torch_runtime_major_minor"]
        )
        or not isinstance(torch_runtime.get("devices"), list)
        or not torch_runtime["devices"]
    ):
        _receipt_invalid("training preflight Torch/CUDA 证据无效")
    if any(
        not isinstance(device, dict)
        or not isinstance(device.get("name"), str)
        or not isinstance(device.get("total_memory_bytes"), int)
        or device["total_memory_bytes"] <= 0
        or not isinstance(device.get("compute_capability"), str)
        for device in torch_runtime["devices"]
    ):
        _receipt_invalid("training preflight GPU 设备证据无效")

    pip_freeze = _successful_command_record(
        payload.get("pip_freeze"), label="pip-freeze", executable=paths["python"]
    )
    if not isinstance(pip_freeze.get("stdout"), str) or not pip_freeze["stdout"].strip():
        _receipt_invalid("training preflight pip freeze 为空")
    frozen_versions: dict[str, str] = {}
    for line in pip_freeze["stdout"].splitlines():
        if "==" not in line or line.startswith("#"):
            continue
        name, version = line.split("==", 1)
        frozen_versions[name.strip().lower().replace("_", "-")] = version.strip()
    for name, expected_version in receipt_packages.items():
        normalized = name.lower().replace("_", "-")
        frozen_version = frozen_versions.get(normalized)
        version_matches = (
            _public_distribution_version(frozen_version) == expected_version
            if name in {"torch", "torchvision", "torchaudio"}
            else frozen_version == expected_version
        )
        if not version_matches:
            _receipt_invalid(f"training preflight pip freeze 缺少冻结版本：{name}")

    toolchain = payload.get("toolchain")
    if (
        not isinstance(toolchain, dict)
        or toolchain.get("status") != "pass"
        or toolchain.get("lock_sha256") != attempt.toolchain_lock_sha256
        or toolchain.get("expected_lock_sha256") != attempt.toolchain_lock_sha256
        or toolchain.get("runner_embedded_lock_sha256") != attempt.toolchain_lock_sha256
    ):
        _receipt_invalid("training preflight 未绑定冻结 toolchain lock")
    checkouts = toolchain.get("checkouts")
    if not isinstance(checkouts, dict) or set(checkouts) != set(components):
        _receipt_invalid("training preflight checkout 集合无效")
    expected_checkout_paths = {
        "llama_factory": paths["llama_factory_dir"],
        "llama_cpp": paths["llama_cpp_dir"],
    }
    for name, expected_path in expected_checkout_paths.items():
        checkout = checkouts.get(name)
        if (
            not isinstance(checkout, dict)
            or checkout.get("status") != "pass"
            or checkout.get("path") != expected_path
            or checkout.get("expected_revision") != components[name]["revision"]
            or checkout.get("actual_revision") != components[name]["revision"]
            or checkout.get("clean") is not True
        ):
            _receipt_invalid(f"training preflight checkout 无效：{name}")
    for name in ("ms_swift_fallback", "lighteval_sidecar"):
        if checkouts.get(name) != {"status": "not_requested"}:
            _receipt_invalid(f"training preflight 未安装侧车状态无效：{name}")
    requirements_hash = lock["runtime"]["requirements_lock"]["sha256"]
    requirements_receipt = toolchain.get("requirements_lock")
    if (
        not isinstance(requirements_receipt, dict)
        or requirements_receipt.get("status") != "pass"
        or requirements_receipt.get("sha256") != requirements_hash
        or requirements_receipt.get("expected_sha256") != requirements_hash
        or requirements_receipt.get("runner_embedded_sha256") != requirements_hash
    ):
        _receipt_invalid("training preflight 未绑定冻结 Python requirements lock")

    training_clis = payload.get("training_clis")
    if not isinstance(training_clis, dict) or training_clis.get("status") != "pass":
        _receipt_invalid("training preflight CLI 总状态无效")
    cli_checks = training_clis.get("checks")
    if not isinstance(cli_checks, dict):
        _receipt_invalid("training preflight CLI 证据缺失")
    for name in ("llamafactory_cli", "llamafactory_train", "llamafactory_export"):
        _successful_command_record(
            cli_checks.get(name), label=name, executable=paths["llamafactory_cli"]
        )
    factory_import = _successful_command_record(
        cli_checks.get("llamafactory_import"),
        label="llamafactory_import",
        executable=paths["python"],
    )
    imported_path = factory_import.get("stdout")
    if not isinstance(imported_path, str) or not imported_path.startswith(
        paths["llama_factory_dir"] + "/"
    ):
        _receipt_invalid("training preflight LLaMA-Factory import 来源无效")
    llama_cli = _successful_command_record(
        cli_checks.get("llama_cli"), label="llama_cli", executable=paths["llama_cli"]
    )
    revision = components["llama_cpp"]["revision"]
    tokens = llama_cli.get("reported_revision_tokens")
    if (
        llama_cli.get("expected_revision") != revision
        or not isinstance(tokens, list)
        or not any(isinstance(token, str) and revision.startswith(token) for token in tokens)
    ):
        _receipt_invalid("training preflight llama.cpp CLI revision 无效")


def _validate_receipt(
    raw: bytes,
    *,
    attempt: PreflightAttempt,
    exit_code: int,
) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise AutoDLError(
            "preflight_receipt_invalid", "远端 preflight 收据不是有效 JSON"
        ) from error
    if not isinstance(payload, dict):
        raise AutoDLError("preflight_receipt_invalid", "远端 preflight 收据必须是对象")
    expected = {
        "schema": "model-factory-autodl-preflight/v1",
        "run_id": attempt.run_id,
        "phase": attempt.phase,
        "runner_sha256": attempt.runner_sha256,
    }
    for key, value in expected.items():
        if payload.get(key) != value:
            raise AutoDLError(
                "preflight_receipt_invalid",
                f"远端 preflight 收据字段不匹配：{key}",
            )
    status = payload.get("status")
    if status not in {"pass", "fail"}:
        raise AutoDLError("preflight_receipt_invalid", "远端 preflight 收据状态无效")
    if (status == "pass" and exit_code != 0) or (status == "fail" and exit_code == 0):
        raise AutoDLError("preflight_receipt_invalid", "远端 preflight 状态与退出码矛盾")
    failures = payload.get("failures")
    if not isinstance(failures, list) or any(not isinstance(item, str) for item in failures):
        raise AutoDLError("preflight_receipt_invalid", "远端 preflight failures 字段无效")
    if (status == "pass" and failures) or (status == "fail" and not failures):
        raise AutoDLError("preflight_receipt_invalid", "远端 preflight 状态与 failures 矛盾")
    if _is_strict_instance_busy_receipt(payload, phase=attempt.phase, exit_code=exit_code):
        return payload
    _validate_network_receipt(payload, phase=attempt.phase)
    if attempt.phase == "training":
        toolchain = payload.get("toolchain")
        if (
            not isinstance(toolchain, dict)
            or toolchain.get("lock_sha256") != attempt.toolchain_lock_sha256
        ):
            raise AutoDLError(
                "preflight_receipt_invalid",
                "training preflight 未绑定冻结 toolchain lock",
            )
        training_clis = payload.get("training_clis")
        if status == "pass" and (
            toolchain.get("status") != "pass"
            or not isinstance(training_clis, dict)
            or training_clis.get("status") != "pass"
        ):
            raise AutoDLError(
                "preflight_receipt_invalid",
                "training preflight 通过状态与工具链检查矛盾",
            )
        if status == "pass":
            _validate_training_pass_receipt(payload, attempt)
    return payload


def _write_nonreplace(path: Path, data: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as error:
        raise AutoDLError(
            "local_receipt_conflict", "本机 preflight 收据已存在", status_code=409
        ) from error
    return hashlib.sha256(data).hexdigest()


def execute_remote_preflight(
    *,
    backend: SshBackend,
    profile: RemoteProfile,
    secret: str | None,
    known_hosts_path: Path,
    attempt: PreflightAttempt,
) -> RemotePreflightResult:
    session = backend.connect(profile, secret=secret, known_hosts_path=known_hosts_path)
    marker = profile.instance_marker or ""
    try:
        marker = ensure_instance_marker(session, profile.instance_marker)
        remote_dir = f"{REMOTE_ROOT}/{attempt.remote_relpath}"
        session.mkdir_p(remote_dir)
        runner_path = preflight_runner_path()
        local_toolchain_lock = toolchain_lock_path()
        local_model_lock = local_toolchain_lock.with_name("model-candidates.lock.json")
        requirements_path = python_requirements_lock_path()
        remote_runner = f"{remote_dir}/mf0_preflight.py"
        remote_lock = f"{remote_dir}/toolchain-lock.v1.json"
        remote_model_lock = f"{remote_dir}/model-candidates.lock.json"
        remote_requirements = f"{remote_dir}/python-requirements.lock.txt"
        remote_receipt = f"{remote_dir}/receipt.json"
        session.write_exclusive(remote_runner, runner_path.read_bytes())
        session.write_exclusive(remote_lock, local_toolchain_lock.read_bytes())
        session.write_exclusive(remote_model_lock, local_model_lock.read_bytes())
        if attempt.phase == "training":
            session.write_exclusive(remote_requirements, requirements_path.read_bytes())
        if hashlib.sha256(session.read_bytes(remote_runner)).hexdigest() != attempt.runner_sha256:
            raise AutoDLError("remote_upload_hash_mismatch", "远端 runner 上传后哈希不一致")
        if (
            hashlib.sha256(session.read_bytes(remote_lock)).hexdigest()
            != attempt.toolchain_lock_sha256
        ):
            raise AutoDLError("remote_upload_hash_mismatch", "远端 model lock 上传后哈希不一致")
        if hashlib.sha256(session.read_bytes(remote_model_lock)).hexdigest() != sha256_file(
            local_model_lock
        ):
            raise AutoDLError("remote_upload_hash_mismatch", "远端 model lock 上传后哈希不一致")
        requirements_hash = hashlib.sha256(requirements_path.read_bytes()).hexdigest()
        if attempt.phase == "training" and (
            hashlib.sha256(session.read_bytes(remote_requirements)).hexdigest() != requirements_hash
        ):
            raise AutoDLError(
                "remote_upload_hash_mismatch", "远端 Python requirements lock 上传后哈希不一致"
            )

        runtime = remote_runtime_paths(attempt.toolchain_lock_sha256)
        command_parts = [
            runtime["python"] if attempt.phase == "training" else "python3",
            remote_runner,
            "--phase",
            attempt.phase,
            "--run-id",
            attempt.run_id,
            "--workspace",
            REMOTE_ROOT,
            "--toolchain-lock",
            remote_lock,
            "--model-lock",
            remote_model_lock,
            "--output",
            remote_receipt,
        ]
        if attempt.phase == "training":
            command_parts.extend(
                [
                    "--expected-toolchain-lock-sha256",
                    attempt.toolchain_lock_sha256,
                    "--requirements-lock",
                    remote_requirements,
                    "--expected-requirements-lock-sha256",
                    requirements_hash,
                    "--llama-factory-dir",
                    runtime["llama_factory_dir"],
                    "--llama-cpp-dir",
                    runtime["llama_cpp_dir"],
                    "--llama-cli",
                    runtime["llama_cli"],
                    "--llamafactory-cli",
                    runtime["llamafactory_cli"],
                    "--cmake",
                    f"{runtime['venv_dir']}/bin/cmake",
                ]
            )
        result = session.run(" ".join(_quote(part) for part in command_parts), timeout=300.0)
        if not session.exists(remote_receipt, after_launch=True):
            raise AutoDLError("preflight_receipt_missing", "远端 preflight 没有生成收据")
        receipt = session.read_bytes(remote_receipt)
        payload = _validate_receipt(receipt, attempt=attempt, exit_code=result.exit_code)
        passed = payload["status"] == "pass"
        return RemotePreflightResult(
            marker=marker,
            state="succeeded" if passed else "failed",
            exit_code=result.exit_code,
            error_code=None if passed else "environment_preflight_failed",
            receipt_bytes=receipt,
            stdout=result.stdout,
            stderr=result.stderr,
        )
    except AutoDLError as error:
        return RemotePreflightResult(
            marker=marker,
            state="remote_unknown" if error.code == "remote_unknown" else "failed",
            exit_code=None,
            error_code=error.code,
            receipt_bytes=None,
            stdout=b"",
            stderr=str(error).encode("utf-8"),
        )
    finally:
        try:
            session.close()
        except Exception:
            # The authoritative result was already captured; close errors cannot replace it.
            pass


def persist_remote_result(
    *,
    connection: sqlite3.Connection,
    data_home: Path,
    attempt: PreflightAttempt,
    result: RemotePreflightResult,
) -> PreflightAttempt:
    attempt_dir = data_home / "workspace" / "autodl" / "preflights" / attempt.id
    _write_nonreplace(attempt_dir / "stdout.bin", result.stdout)
    _write_nonreplace(attempt_dir / "stderr.bin", result.stderr)
    receipt_relpath: str | None = None
    receipt_hash: str | None = None
    if result.receipt_bytes is not None:
        receipt_path = attempt_dir / "receipt.json"
        receipt_hash = _write_nonreplace(receipt_path, result.receipt_bytes)
        receipt_relpath = receipt_path.relative_to(data_home).as_posix()
    if result.state not in TERMINAL_STATES:
        raise ValueError("remote preflight result must be terminal")
    now = datetime.now(UTC).isoformat()
    try:
        connection.execute("BEGIN IMMEDIATE")
        attempt_update = connection.execute(
            """
            UPDATE autodl_preflight_attempt
            SET state=?, finished_at=COALESCE(finished_at, ?),
                receipt_relpath=COALESCE(?, receipt_relpath),
                receipt_sha256=COALESCE(?, receipt_sha256),
                exit_code=COALESCE(?, exit_code),
                error_code=COALESCE(?, error_code)
            WHERE id=? AND state='running'
            """,
            (
                result.state,
                now,
                receipt_relpath,
                receipt_hash,
                result.exit_code,
                result.error_code,
                attempt.id,
            ),
        )
        if attempt_update.rowcount != 1:
            raise AutoDLError(
                "preflight_state_conflict",
                "preflight no longer owns the running result slot",
                status_code=409,
            )
        parent_update = connection.execute(
            """
            UPDATE autodl_remote_task
            SET state=?, finished_at=COALESCE(finished_at, ?), error_code=?
            WHERE id=? AND phase IN ('host_preflight','training_preflight')
              AND state NOT IN (
                  'succeeded','failed','resume_available','interrupted',
                  'remote_lost','cancelled'
              )
            """,
            (result.state, now, result.error_code, attempt.remote_task_id),
        )
        if parent_update.rowcount != 1:
            raise AutoDLError(
                "preflight_remote_task_invalid",
                "preflight FIFO parent cannot settle atomically",
            )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    release_local_preflight_claim(attempt.remote_task_id)
    return get_attempt(connection, attempt.id)
