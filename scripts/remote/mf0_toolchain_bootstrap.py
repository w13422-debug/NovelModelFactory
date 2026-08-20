#!/usr/bin/env python3
"""Fixed Linux bootstrap for the MF-0 LLaMA-Factory / llama.cpp toolchain.

This runner is intentionally a narrow remote phase helper.  It accepts identifiers,
paths, and expected hashes only; repository URLs, revisions, install actions and build
arguments are read exclusively from the immutable toolchain lock.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

try:  # The module remains importable by Windows-side unit tests.
    import fcntl
except ImportError:  # pragma: no cover - enforced before remote execution
    fcntl = None  # type: ignore[assignment]


REMOTE_ROOT = Path("/root/autodl-tmp/novel-model-factory-v1")
PHASE = "bootstrap_toolchain"
SUBMISSION_SCHEMA = "model-factory-autodl-submission/v1"
PHASE_RECEIPT_SCHEMA = "nmf-phase-receipt/v1"
STATUS_SCHEMA = "nmf-remote-status/v1"
RUNTIME_MANIFEST_SCHEMA = "model-factory-mf0-runtime-manifest/v1"
RECONCILE_SCHEMA = "model-factory-autodl-reconcile/v1"
TOOLCHAIN_LOCK_SCHEMA = "model-factory-mf0-toolchain-lock/v1"
FIXED_TOOLCHAIN_LOCK_SHA256 = (
    "5069af43f83809911b27ee84b0971709f30cf4ef83c542a6b42d60509b498ba9"
)
FIXED_REQUIREMENTS_LOCK_SHA256 = (
    "d2212169c10890ff11b4802334fcdc3024f8f87894c07c0a71f36af717eee1ec"
)
IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,79}$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
GIT_REVISION_PATTERN = re.compile(r"^[0-9a-f]{40}$")
NVCC_RELEASE_PATTERN = re.compile(r"\brelease\s+([0-9]+\.[0-9]+)\b", re.IGNORECASE)
URL_PATTERN = re.compile(r"https?://[^\s]+", re.IGNORECASE)
HF_TOKEN_PATTERN = re.compile(r"\bhf_[A-Za-z0-9]{8,}\b")
SENSITIVE_QUERY_MARKERS = (
    "accesskey",
    "apikey",
    "authorization",
    "credential",
    "password",
    "secret",
    "signature",
    "token",
)
ALLOWED_COMPONENTS = {
    "llama_factory": "clone_clean_checkout_and_editable_install",
    "llama_cpp": "clone_clean_checkout_and_cmake_build",
    "ms_swift_fallback": "record_only_not_installed",
    "lighteval_sidecar": "record_only_not_installed",
}
FIXED_COMPONENTS = {
    "llama_factory": (
        "hiyouga/LLaMA-Factory",
        "0bbe481e6e621527284d37f1e13a6b9556c303ec",
    ),
    "llama_cpp": (
        "ggml-org/llama.cpp",
        "153d324bcf86d220b235ca010eeb11213f32b5d1",
    ),
    "ms_swift_fallback": (
        "modelscope/ms-swift",
        "c1da149fff8cf3f33c1904f61089e9fa22abc92e",
    ),
    "lighteval_sidecar": (
        "huggingface/lighteval",
        "64f4f5ae173626509fad6e477ca4ee56ebb26129",
    ),
}
FIXED_RUNTIME_PACKAGES = {
    "torch": "2.6.0",
    "torchvision": "0.21.0",
    "torchaudio": "2.6.0",
    "transformers": "4.57.1",
    "datasets": "4.0.0",
    "accelerate": "1.11.0",
    "peft": "0.18.1",
    "trl": "0.24.0",
    "torchdata": "0.11.0",
    "bitsandbytes": "0.45.5",
    "cmake": "3.31.6",
}


class BootstrapError(RuntimeError):
    """An expected bootstrap failure that can be represented in a receipt."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _canonical_json(payload: dict[str, Any]) -> bytes:
    return (
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + "\n"
    ).encode("utf-8")


def _print_json(payload: dict[str, Any]) -> None:
    sys.stdout.buffer.write(_canonical_json(payload))
    sys.stdout.buffer.flush()


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def runner_path() -> Path:
    return Path(__file__).resolve()


def runner_sha256() -> str:
    return sha256_file(runner_path())


def _redact(value: str) -> str:
    """Keep credentials out of command records, errors, and receipts."""

    def redact_url(match: re.Match[str]) -> str:
        raw = match.group(0)
        suffix = ""
        while raw and raw[-1] in ",;)]}":
            suffix = raw[-1] + suffix
            raw = raw[:-1]
        try:
            parsed = urlsplit(raw)
            host = parsed.hostname or ""
            if parsed.port is not None:
                host = f"{host}:{parsed.port}"
            if parsed.username is not None or parsed.password is not None:
                host = f"***@{host}"

            def sensitive(key: str) -> bool:
                compact = re.sub(r"[^a-z0-9]", "", key.lower())
                return any(marker in compact for marker in SENSITIVE_QUERY_MARKERS)

            query = urlencode(
                [
                    (key, "***" if sensitive(key) else item)
                    for key, item in parse_qsl(parsed.query)
                ]
            )
            return (
                urlunsplit((parsed.scheme, host, parsed.path, query, parsed.fragment))
                + suffix
            )
        except (TypeError, ValueError):
            return "<redacted-url>" + suffix

    return HF_TOKEN_PATTERN.sub("hf_***", URL_PATTERN.sub(redact_url, value))


def _safe_error(error: BaseException) -> str:
    return _redact(f"{type(error).__name__}: {error}")


def _require_linux() -> None:
    if platform.system() != "Linux" or fcntl is None:
        raise BootstrapError(
            "linux_required", "MF-0 toolchain bootstrap only runs on Linux"
        )


def _validate_identifier(value: str, field: str) -> str:
    if not IDENTIFIER_PATTERN.fullmatch(value):
        raise BootstrapError("identifier_invalid", f"{field} is invalid")
    return value


def _validate_sha256(value: str, field: str) -> str:
    lowered = value.lower()
    if not SHA256_PATTERN.fullmatch(lowered):
        raise BootstrapError(
            "sha256_invalid", f"{field} must be a 64-character SHA-256"
        )
    return lowered


def _resolve_existing(path: Path, *, field: str) -> Path:
    try:
        return path.expanduser().resolve(strict=True)
    except OSError as error:
        raise BootstrapError("path_invalid", f"{field} cannot be resolved") from error


def _ensure_within(
    path: Path, root: Path, *, field: str, allow_missing: bool = False
) -> Path:
    try:
        resolved = path.expanduser().resolve(strict=not allow_missing)
        root_resolved = root.expanduser().resolve(strict=not allow_missing)
        resolved.relative_to(root_resolved)
    except (OSError, ValueError) as error:
        raise BootstrapError(
            "path_outside_remote_root", f"{field} must stay under REMOTE_ROOT"
        ) from error
    return resolved


def _validate_workspace_and_task(workspace: Path, task_dir: Path) -> tuple[Path, Path]:
    remote_root = REMOTE_ROOT.expanduser().resolve()
    supplied_workspace = workspace.expanduser().resolve()
    if supplied_workspace != remote_root:
        raise BootstrapError(
            "workspace_invalid", "workspace must equal the fixed REMOTE_ROOT"
        )
    task = _ensure_within(task_dir, remote_root, field="task_dir", allow_missing=True)
    jobs_root = (remote_root / "jobs").resolve()
    try:
        task.relative_to(jobs_root)
    except ValueError as error:
        raise BootstrapError(
            "task_dir_invalid", "task_dir must be inside REMOTE_ROOT/jobs"
        ) from error
    return remote_root, task


def _submission_path(task_dir: Path, path: Path) -> Path:
    receipt = _ensure_within(
        path, task_dir, field="submission_receipt", allow_missing=True
    )
    try:
        receipt.relative_to((task_dir / "receipts").resolve())
    except ValueError as error:
        raise BootstrapError(
            "submission_receipt_invalid",
            "submission receipt must be under task receipts",
        ) from error
    return receipt


def _phase_receipt_path(task_dir: Path) -> Path:
    return task_dir / "receipts" / "phases" / f"{PHASE}.json"


def _status_path(task_dir: Path) -> Path:
    return task_dir / "receipts" / "status.json"


def _runtime_manifest_path(task_dir: Path) -> Path:
    return task_dir / "receipts" / "runtime-manifest.json"


def _read_json(path: Path, *, field: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BootstrapError("json_invalid", f"{field} is not valid JSON") from error
    if not isinstance(payload, dict):
        raise BootstrapError("json_invalid", f"{field} must be a JSON object")
    return payload


def _load_toolchain_lock(
    path: Path, expected_sha256: str
) -> tuple[dict[str, Any], str]:
    lock_path = _resolve_existing(path, field="toolchain_lock")
    actual_sha256 = sha256_file(lock_path)
    if (
        expected_sha256 != FIXED_TOOLCHAIN_LOCK_SHA256
        or actual_sha256 != FIXED_TOOLCHAIN_LOCK_SHA256
    ):
        raise BootstrapError(
            "toolchain_lock_sha256_mismatch", "toolchain lock SHA-256 mismatch"
        )
    payload = _read_json(lock_path, field="toolchain_lock")
    if payload.get("schema") != TOOLCHAIN_LOCK_SCHEMA:
        raise BootstrapError(
            "toolchain_lock_invalid", "unexpected toolchain lock schema"
        )
    if (
        payload.get("language") != "zh-CN"
        or payload.get("capability") != "book_atom_extraction"
    ):
        raise BootstrapError(
            "toolchain_scope_invalid", "toolchain lock is outside MF-0 scope"
        )
    if payload.get("platform") != "linux" or payload.get("remote_root") != str(
        REMOTE_ROOT
    ):
        raise BootstrapError(
            "toolchain_platform_invalid",
            "toolchain lock does not target fixed Linux root",
        )
    runtime = payload.get("runtime")
    if not isinstance(runtime, dict):
        raise BootstrapError(
            "toolchain_runtime_invalid", "toolchain runtime lock is missing"
        )
    if runtime.get("python") != {"implementation": "CPython", "major_minor": "3.11"}:
        raise BootstrapError(
            "toolchain_runtime_invalid", "Python runtime lock is invalid"
        )
    if runtime.get("cuda") != {
        "toolkit_major_minor": "12.4",
        "torch_runtime_major_minor": "12.4",
    }:
        raise BootstrapError(
            "toolchain_runtime_invalid", "CUDA runtime lock is invalid"
        )
    requirements = runtime.get("requirements_lock")
    if (
        not isinstance(requirements, dict)
        or requirements.get("filename") != "python-requirements.lock.txt"
        or requirements.get("sha256") != FIXED_REQUIREMENTS_LOCK_SHA256
        or requirements.get("install_arguments") != ["--require-hashes"]
        or requirements.get("python_platform") != "x86_64-manylinux_2_28"
    ):
        raise BootstrapError(
            "toolchain_runtime_invalid", "Python requirements lock metadata is invalid"
        )
    if runtime.get("required_packages") != FIXED_RUNTIME_PACKAGES:
        raise BootstrapError(
            "toolchain_runtime_invalid", "runtime package versions are invalid"
        )
    components = payload.get("components")
    if not isinstance(components, dict) or set(components) != set(ALLOWED_COMPONENTS):
        raise BootstrapError(
            "toolchain_components_invalid", "toolchain component set is invalid"
        )
    for name, action in ALLOWED_COMPONENTS.items():
        component = components[name]
        if not isinstance(component, dict) or component.get("action") != action:
            raise BootstrapError(
                "toolchain_component_invalid", f"invalid component action: {name}"
            )
        for key in ("repository", "clone_url", "revision"):
            if not isinstance(component.get(key), str) or not component[key]:
                raise BootstrapError(
                    "toolchain_component_invalid",
                    f"invalid component field: {name}.{key}",
                )
        if not GIT_REVISION_PATTERN.fullmatch(component["revision"]):
            raise BootstrapError(
                "toolchain_component_invalid", f"invalid revision: {name}"
            )
        expected_repository, expected_revision = FIXED_COMPONENTS[name]
        if (
            component["repository"] != expected_repository
            or component["revision"] != expected_revision
        ):
            raise BootstrapError(
                "toolchain_component_invalid", f"unexpected fixed component: {name}"
            )
        clone_url = component["clone_url"]
        if not clone_url.startswith("https://") or any(
            char.isspace() for char in clone_url
        ):
            raise BootstrapError(
                "toolchain_component_invalid", f"invalid clone URL: {name}"
            )
    factory_pip = components["llama_factory"].get("pip_arguments")
    if factory_pip != ["--no-deps", "--no-build-isolation", "--editable"]:
        raise BootstrapError(
            "toolchain_component_invalid",
            "LLaMA-Factory editable install must reuse the hash-locked build backend",
        )
    llama_cmake = components["llama_cpp"].get("cmake_configure_arguments")
    if llama_cmake != ["-DGGML_CUDA=ON", "-DCMAKE_BUILD_TYPE=Release"]:
        raise BootstrapError(
            "toolchain_component_invalid", "llama.cpp must build with GGML_CUDA"
        )
    if components["llama_cpp"].get("cmake_targets") != [
        "llama-cli",
        "llama-server",
        "llama-quantize",
    ]:
        raise BootstrapError(
            "toolchain_component_invalid",
            "llama.cpp targets must include the fixed CLI, server, and quantizer",
        )
    return payload, actual_sha256


def _load_requirements_lock(
    path: Path,
    expected_sha256: str,
    *,
    lock: dict[str, Any],
) -> tuple[Path, str]:
    requirements_path = _resolve_existing(path, field="requirements_lock")
    actual_sha256 = sha256_file(requirements_path)
    if (
        expected_sha256 != FIXED_REQUIREMENTS_LOCK_SHA256
        or actual_sha256 != FIXED_REQUIREMENTS_LOCK_SHA256
    ):
        raise BootstrapError(
            "requirements_lock_sha256_mismatch",
            "Python requirements lock SHA-256 mismatch",
        )
    try:
        text = requirements_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise BootstrapError(
            "requirements_lock_invalid", "requirements lock is not UTF-8"
        ) from error
    if "--hash=sha256:" not in text:
        raise BootstrapError(
            "requirements_lock_invalid", "requirements lock has no wheel hashes"
        )
    metadata = lock["runtime"]["requirements_lock"]
    if requirements_path.name != metadata["filename"]:
        raise BootstrapError(
            "requirements_lock_invalid",
            "requirements lock filename differs from toolchain lock",
        )
    for name, version in FIXED_RUNTIME_PACKAGES.items():
        if f"{name}=={version}" not in text:
            raise BootstrapError(
                "requirements_lock_invalid",
                f"requirements lock is missing {name}=={version}",
            )
    return requirements_path, actual_sha256


def _command(
    argv: list[str], *, cwd: Path | None = None, timeout: int = 1800
) -> dict[str, Any]:
    """Execute a fixed command vector, retaining only redacted bounded diagnostics."""

    try:
        completed = subprocess.run(
            argv,
            cwd=str(cwd) if cwd is not None else None,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return {
            "argv": [_redact(item) for item in argv],
            "returncode": completed.returncode,
            "stdout": _redact(completed.stdout[-8000:]),
            "stderr": _redact(completed.stderr[-8000:]),
        }
    except (OSError, subprocess.TimeoutExpired) as error:
        return {
            "argv": [_redact(item) for item in argv],
            "returncode": None,
            "stdout": "",
            "stderr": _safe_error(error),
        }


def _require_command(
    argv: list[str], *, cwd: Path | None = None, timeout: int = 1800
) -> dict[str, Any]:
    record = _command(argv, cwd=cwd, timeout=timeout)
    if record["returncode"] != 0:
        raise BootstrapError(
            "command_failed", f"fixed command failed: {Path(argv[0]).name}"
        )
    return record


def _fsync_directory(path: Path) -> None:
    try:
        descriptor = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _write_nonreplace_json(path: Path, payload: dict[str, Any]) -> str:
    """Publish a complete receipt atomically without replacing any prior evidence."""

    path.parent.mkdir(parents=True, exist_ok=True)
    data = _canonical_json(payload)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=str(path.parent)
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)
        _fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)
    return hashlib.sha256(data).hexdigest()


def _write_status(task_dir: Path, payload: dict[str, Any]) -> str:
    """Atomically project current state; terminal evidence remains nonreplace."""

    path = _status_path(task_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _canonical_json(payload)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=str(path.parent)
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)
    return hashlib.sha256(data).hexdigest()


@contextlib.contextmanager
def _submission_lock(task_dir: Path) -> Iterator[None]:
    if fcntl is None:
        raise BootstrapError("linux_required", "flock is unavailable")
    lock_path = task_dir / "control" / "submit.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _acquire_instance_lock() -> Any:
    """Acquire the one active remote phase slot for this AutoDL instance."""

    if fcntl is None:
        raise BootstrapError("linux_required", "flock is unavailable")
    lock_path = REMOTE_ROOT / "locks" / "instance.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        handle.close()
        raise BootstrapError(
            "instance_busy",
            "another Model Factory phase is active on this AutoDL instance",
        ) from error
    return handle


def _release_instance_lock(handle: Any) -> None:
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    handle.close()


def _tmux_session(run_id: str, request_id: str) -> str:
    digest = hashlib.sha256(f"{run_id}:{request_id}".encode()).hexdigest()[:20]
    return f"nmf-bootstrap-{digest}"


def _tmux_active(session: str) -> dict[str, Any]:
    record = _command(["tmux", "has-session", "-t", session], timeout=30)
    return {
        "session": session,
        "active": record["returncode"] == 0,
        "returncode": record["returncode"],
    }


def _status_payload(
    *,
    state: str,
    run_id: str,
    request_id: str,
    lock_sha256: str,
    requirements_lock_sha256: str,
    error: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema": STATUS_SCHEMA,
        "phase": PHASE,
        "state": state,
        "run_id": run_id,
        "request_id": request_id,
        "runner_sha256": runner_sha256(),
        "toolchain_lock_sha256": lock_sha256,
        "requirements_lock_sha256": requirements_lock_sha256,
        "updated_at": _now(),
    }
    if error:
        payload["error"] = _redact(error)
    return payload


def _assert_identity(
    payload: dict[str, Any],
    *,
    run_id: str,
    request_id: str,
    lock_sha256: str,
    requirements_lock_sha256: str,
) -> None:
    expected = {
        "run_id": run_id,
        "request_id": request_id,
        "phase": PHASE,
        "runner_sha256": runner_sha256(),
        "toolchain_lock_sha256": lock_sha256,
        "requirements_lock_sha256": requirements_lock_sha256,
    }
    for key, value in expected.items():
        if payload.get(key) != value:
            raise BootstrapError(
                "receipt_identity_mismatch", f"existing receipt mismatches {key}"
            )


def _validate_terminal_phase_receipt(
    payload: dict[str, Any],
    *,
    task_dir: Path,
    run_id: str,
    request_id: str,
    lock_sha256: str,
    requirements_lock_path: Path,
    requirements_lock_sha256: str,
    session: str,
) -> str:
    _assert_identity(
        payload,
        run_id=run_id,
        request_id=request_id,
        lock_sha256=lock_sha256,
        requirements_lock_sha256=requirements_lock_sha256,
    )
    state = payload.get("state")
    if payload.get("schema") != PHASE_RECEIPT_SCHEMA or state not in {
        "succeeded",
        "failed",
    }:
        raise BootstrapError("phase_receipt_invalid", "phase receipt is invalid")
    expected = {
        "task_dir": str(task_dir),
        "requirements_lock_path": str(requirements_lock_path),
        "tmux_session": session,
        "status_path": str(_status_path(task_dir)),
    }
    for key, value in expected.items():
        if payload.get(key) != value:
            raise BootstrapError(
                "phase_receipt_invalid", f"phase receipt mismatches {key}"
            )
    for key in ("started_at", "finished_at"):
        if not isinstance(payload.get(key), str) or not payload[key]:
            raise BootstrapError("phase_receipt_invalid", f"phase receipt has no {key}")
    if not isinstance(payload.get("command_records"), list):
        raise BootstrapError(
            "phase_receipt_invalid", "phase receipt command records are invalid"
        )
    error = payload.get("error")
    if state == "failed":
        if not isinstance(error, str) or not error.strip():
            raise BootstrapError(
                "phase_receipt_invalid", "failed phase receipt has no error"
            )
        if (
            payload.get("runtime_manifest_path") is not None
            or payload.get("runtime_manifest_sha256") is not None
        ):
            raise BootstrapError(
                "phase_receipt_invalid",
                "failed phase receipt contains a runtime manifest",
            )
    else:
        if error is not None:
            raise BootstrapError(
                "phase_receipt_invalid", "successful phase receipt has an error"
            )
        if payload.get("runtime_manifest_path") != str(
            _runtime_manifest_path(task_dir)
        ):
            raise BootstrapError(
                "phase_receipt_invalid",
                "successful phase receipt manifest path mismatch",
            )
        manifest_sha256 = payload.get("runtime_manifest_sha256")
        if not isinstance(manifest_sha256, str):
            raise BootstrapError(
                "phase_receipt_invalid", "successful phase receipt has no manifest hash"
            )
        _validate_sha256(manifest_sha256, "runtime_manifest_sha256")
    return str(state)


def _project_terminal_status(
    task_dir: Path,
    terminal: dict[str, Any],
    *,
    run_id: str,
    request_id: str,
    lock_sha256: str,
    requirements_lock_sha256: str,
) -> None:
    state = str(terminal["state"])
    _write_status(
        task_dir,
        _status_payload(
            state=state,
            run_id=run_id,
            request_id=request_id,
            lock_sha256=lock_sha256,
            requirements_lock_sha256=requirements_lock_sha256,
            error=terminal.get("error") if state == "failed" else None,
        ),
    )


def _submission_payload(
    *,
    state: str,
    task_dir: Path,
    run_id: str,
    request_id: str,
    lock_sha256: str,
    requirements_lock_path: Path,
    requirements_lock_sha256: str,
    session: str,
    error: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema": SUBMISSION_SCHEMA,
        "phase": PHASE,
        "state": state,
        "task_dir": str(task_dir),
        "run_id": run_id,
        "request_id": request_id,
        "runner_sha256": runner_sha256(),
        "toolchain_lock_sha256": lock_sha256,
        "requirements_lock_path": str(requirements_lock_path),
        "requirements_lock_sha256": requirements_lock_sha256,
        "tmux_session": session,
        "created_at": _now(),
    }
    if error:
        payload["error"] = _redact(error)
    return payload


def _phase_payload(
    *,
    state: str,
    task_dir: Path,
    run_id: str,
    request_id: str,
    lock_sha256: str,
    requirements_lock_path: Path,
    requirements_lock_sha256: str,
    session: str,
    started_at: str,
    command_records: list[dict[str, Any]],
    runtime_manifest_path: Path | None = None,
    runtime_manifest_sha256: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema": PHASE_RECEIPT_SCHEMA,
        "phase": PHASE,
        "state": state,
        "task_dir": str(task_dir),
        "run_id": run_id,
        "request_id": request_id,
        "runner_sha256": runner_sha256(),
        "toolchain_lock_sha256": lock_sha256,
        "requirements_lock_path": str(requirements_lock_path),
        "requirements_lock_sha256": requirements_lock_sha256,
        "tmux_session": session,
        "started_at": started_at,
        "finished_at": _now(),
        "status_path": str(_status_path(task_dir)),
        "runtime_manifest_path": str(runtime_manifest_path)
        if runtime_manifest_path
        else None,
        "runtime_manifest_sha256": runtime_manifest_sha256,
        "command_records": command_records,
    }
    if error:
        payload["error"] = _redact(error)
    return payload


def _verify_checkout(
    path: Path, revision: str, command_records: list[dict[str, Any]]
) -> None:
    head = _require_command(["git", "-C", str(path), "rev-parse", "HEAD"], timeout=120)
    command_records.append(head)
    if head["stdout"].strip() != revision:
        raise BootstrapError(
            "checkout_revision_mismatch", f"checkout revision mismatch: {path.name}"
        )
    clean = _require_command(
        ["git", "-C", str(path), "status", "--porcelain"], timeout=120
    )
    command_records.append(clean)
    if clean["stdout"].strip():
        raise BootstrapError(
            "checkout_not_clean", f"checkout is not clean: {path.name}"
        )


def _assert_current_lock_checkout_target(target: Path, lock_sha256: str) -> None:
    expected_parent = REMOTE_ROOT / "runtime" / "toolchains" / lock_sha256
    if target.parent != expected_parent or target.name not in {
        "LLaMA-Factory",
        "llama.cpp",
    }:
        raise BootstrapError(
            "checkout_target_invalid", "checkout target is outside the current lock"
        )


def _remove_current_lock_partial(target: Path, lock_sha256: str) -> None:
    """Remove only a failed checkout belonging to the lock held by this phase."""

    _assert_current_lock_checkout_target(target, lock_sha256)
    if target.is_symlink() or not target.is_dir():
        raise BootstrapError(
            "checkout_partial_unsafe", f"refusing to remove checkout target: {target}"
        )
    try:
        shutil.rmtree(target)
    except OSError as error:
        raise BootstrapError("checkout_partial_cleanup_failed", str(error)) from error


def _clone_clean_checkout(
    *,
    component: dict[str, Any],
    target: Path,
    lock_sha256: str,
    command_records: list[dict[str, Any]],
) -> Path:
    """Clone and verify a sibling checkout before publishing it under the instance flock."""

    _assert_current_lock_checkout_target(target, lock_sha256)
    revision = component["revision"]
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() or target.is_symlink():
        try:
            _verify_checkout(target, revision, command_records)
        except BootstrapError:
            # A previous interrupted phase may have left this lock-scoped partial.
            # Do not remove it until a fresh sibling checkout has been fully verified.
            pass
        else:
            return target

    temporary = target.parent / f".{target.name}.tmp-{uuid.uuid4().hex[:8]}"
    try:
        clone = _require_command(
            ["git", "clone", "--no-checkout", component["clone_url"], str(temporary)],
            timeout=1800,
        )
        command_records.append(clone)
        checkout = _require_command(
            ["git", "-C", str(temporary), "checkout", "--detach", revision],
            timeout=1800,
        )
        command_records.append(checkout)
        _verify_checkout(temporary, revision, command_records)

        if target.exists() or target.is_symlink():
            try:
                _verify_checkout(target, revision, command_records)
            except BootstrapError:
                _remove_current_lock_partial(target, lock_sha256)
            else:
                return target
        os.replace(temporary, target)
        return target
    finally:
        if temporary.exists() or temporary.is_symlink():
            if temporary.is_dir() and not temporary.is_symlink():
                shutil.rmtree(temporary)
            else:
                temporary.unlink()


def _venv_python(venv_dir: Path) -> Path:
    return venv_dir / "bin" / "python"


def _create_or_validate_venv(
    venv_dir: Path, command_records: list[dict[str, Any]]
) -> Path:
    python = _venv_python(venv_dir)
    if not python.is_file():
        create = _require_command(["python3", "-m", "venv", str(venv_dir)], timeout=900)
        command_records.append(create)
    configuration = venv_dir / "pyvenv.cfg"
    try:
        config_lines = configuration.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise BootstrapError("venv_invalid", "venv pyvenv.cfg is missing") from error
    system_site_packages = {
        key.strip().lower(): value.strip().lower()
        for line in config_lines
        if "=" in line
        for key, value in [line.split("=", 1)]
    }.get("include-system-site-packages")
    if system_site_packages != "false":
        raise BootstrapError(
            "venv_invalid", "venv must be isolated from system site packages"
        )
    version = _require_command([str(python), "--version"], timeout=120)
    command_records.append(version)
    return python


def _install_and_verify_llama_factory(
    *,
    python: Path,
    checkout: Path,
    requirements_lock: Path,
    requirements_lock_sha256: str,
    command_records: list[dict[str, Any]],
) -> dict[str, Any]:
    install_runtime = _require_command(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--require-hashes",
            "-r",
            str(requirements_lock),
        ],
        timeout=7200,
    )
    command_records.append(install_runtime)
    install_factory = _require_command(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--no-deps",
            "--no-build-isolation",
            "--editable",
            str(checkout),
        ],
        timeout=1800,
    )
    command_records.append(install_factory)
    pip_check = _require_command([str(python), "-m", "pip", "check"], timeout=300)
    command_records.append(pip_check)
    pip_freeze = _require_command([str(python), "-m", "pip", "freeze"], timeout=300)
    command_records.append(pip_freeze)
    imported = _require_command(
        [
            str(python),
            "-c",
            "import pathlib,llamafactory;print(pathlib.Path(llamafactory.__file__).resolve())",
        ],
        timeout=180,
    )
    command_records.append(imported)
    imported_path = Path(imported["stdout"].strip()).resolve()
    if (
        imported_path != checkout.resolve()
        and checkout.resolve() not in imported_path.parents
    ):
        raise BootstrapError(
            "llamafactory_import_mismatch",
            "LLaMA-Factory import is outside locked checkout",
        )
    cli = python.parent / "llamafactory-cli"
    help_record = _require_command([str(cli), "--help"], timeout=300)
    command_records.append(help_record)
    python_version = _require_command([str(python), "--version"], timeout=120)
    command_records.append(python_version)
    probe_code = (
        "import importlib.metadata as m,json,platform,torch;"
        f"names={list(FIXED_RUNTIME_PACKAGES)!r};"
        "print(json.dumps({'python':platform.python_version(),"
        "'packages':{n:m.version(n) for n in names},"
        "'torch_cuda':torch.version.cuda},sort_keys=True))"
    )
    runtime_probe = _require_command([str(python), "-c", probe_code], timeout=300)
    command_records.append(runtime_probe)
    try:
        probed = json.loads(runtime_probe["stdout"].strip())
    except (TypeError, json.JSONDecodeError) as error:
        raise BootstrapError(
            "runtime_probe_invalid", "runtime version probe is invalid"
        ) from error
    python_probe = probed.get("python") if isinstance(probed, dict) else None
    package_probe = probed.get("packages") if isinstance(probed, dict) else None
    torch_cuda = probed.get("torch_cuda") if isinstance(probed, dict) else None
    if (
        not isinstance(python_probe, str)
        or ".".join(python_probe.split(".")[:2]) != "3.11"
    ):
        raise BootstrapError(
            "python_version_mismatch", "runtime Python must be CPython 3.11"
        )
    if package_probe != FIXED_RUNTIME_PACKAGES:
        raise BootstrapError(
            "runtime_package_mismatch", "installed package versions differ from lock"
        )
    if not isinstance(torch_cuda, str) or not torch_cuda.startswith("12.4"):
        raise BootstrapError("torch_cuda_mismatch", "Torch CUDA runtime must be 12.4")
    frozen_lines = [line for line in pip_freeze["stdout"].splitlines() if line.strip()]
    return {
        "executable": str(python),
        "version": python_version["stdout"].strip(),
        "python_major_minor": "3.11",
        "torch_cuda_major_minor": "12.4",
        "requirements_lock_sha256": requirements_lock_sha256,
        "required_packages": package_probe,
        "pip_freeze_sha256": hashlib.sha256(
            pip_freeze["stdout"].encode("utf-8")
        ).hexdigest(),
        "pip_freeze_line_count": len(frozen_lines),
    }


def _build_and_verify_llama_cpp(
    *,
    checkout: Path,
    component: dict[str, Any],
    cmake: Path,
    expected_toolkit_major_minor: str,
    command_records: list[dict[str, Any]],
) -> tuple[dict[str, Path], dict[str, str]]:
    nvcc_version = _require_command(["nvcc", "--version"], timeout=120)
    command_records.append(nvcc_version)
    version_text = f"{nvcc_version['stdout']}\n{nvcc_version['stderr']}"
    match = NVCC_RELEASE_PATTERN.search(version_text)
    if match is None:
        raise BootstrapError(
            "nvcc_version_invalid", "nvcc --version did not report a toolkit release"
        )
    toolkit_major_minor = match.group(1)
    if toolkit_major_minor != expected_toolkit_major_minor:
        raise BootstrapError(
            "nvcc_toolkit_mismatch",
            f"nvcc toolkit must be {expected_toolkit_major_minor}, got {toolkit_major_minor}",
        )
    cmake_version = _require_command([str(cmake), "--version"], timeout=120)
    command_records.append(cmake_version)
    build_dir = checkout / "build"
    configure = _require_command(
        [
            str(cmake),
            "-S",
            str(checkout),
            "-B",
            str(build_dir),
            *component["cmake_configure_arguments"],
        ],
        timeout=1800,
    )
    command_records.append(configure)
    build = _require_command(
        [
            str(cmake),
            "--build",
            str(build_dir),
            "--config",
            "Release",
            "--target",
            *component["cmake_targets"],
        ],
        timeout=3600,
    )
    command_records.append(build)
    binaries = {
        "llama_cli": build_dir / "bin" / "llama-cli",
        "llama_server": build_dir / "bin" / "llama-server",
        "llama_quantize": build_dir / "bin" / "llama-quantize",
    }
    for name, path in binaries.items():
        if not path.is_file():
            raise BootstrapError(
                f"{name}_missing",
                f"CMake build did not produce {path.relative_to(checkout)}",
            )
        version = _require_command([str(path), "--version"], timeout=300)
        command_records.append(version)
    return binaries, {
        "executable": str(nvcc_version["argv"][0]),
        "toolkit_major_minor": toolkit_major_minor,
    }


def _runtime_manifest(
    *,
    task_dir: Path,
    run_id: str,
    request_id: str,
    lock_sha256: str,
    lock: dict[str, Any],
    requirements_lock: Path,
    requirements_lock_sha256: str,
    factory_checkout: Path,
    llama_cpp_checkout: Path,
    venv_dir: Path,
    python_environment: dict[str, Any],
    cuda_toolkit: dict[str, str],
    llama_cpp_binaries: dict[str, Path],
) -> dict[str, Any]:
    components = lock["components"]
    return {
        "schema": RUNTIME_MANIFEST_SCHEMA,
        "phase": PHASE,
        "run_id": run_id,
        "request_id": request_id,
        "runner_sha256": runner_sha256(),
        "toolchain_lock_sha256": lock_sha256,
        "python_requirements_lock_sha256": requirements_lock_sha256,
        "requirements_lock": {
            "path": str(requirements_lock),
            "sha256": requirements_lock_sha256,
            "install_arguments": lock["runtime"]["requirements_lock"][
                "install_arguments"
            ],
        },
        "language": lock["language"],
        "capability": lock["capability"],
        "task_dir": str(task_dir),
        "created_at": _now(),
        "runtime": {
            "venv": str(venv_dir),
            "python": python_environment,
            "cuda": cuda_toolkit,
            "llama_factory": {
                "repository": components["llama_factory"]["repository"],
                "revision": components["llama_factory"]["revision"],
                "checkout": str(factory_checkout),
                "install": "editable",
            },
            "llama_cpp": {
                "repository": components["llama_cpp"]["repository"],
                "revision": components["llama_cpp"]["revision"],
                "checkout": str(llama_cpp_checkout),
                "llama_cli": str(llama_cpp_binaries["llama_cli"]),
                "llama_server": str(llama_cpp_binaries["llama_server"]),
                "llama_quantize": str(llama_cpp_binaries["llama_quantize"]),
                "binary_sha256": {
                    name: sha256_file(path)
                    for name, path in sorted(llama_cpp_binaries.items())
                },
                "cmake_configure_arguments": components["llama_cpp"][
                    "cmake_configure_arguments"
                ],
                "cmake_targets": components["llama_cpp"]["cmake_targets"],
            },
        },
        "record_only_not_installed": {
            name: {
                "repository": components[name]["repository"],
                "revision": components[name]["revision"],
            }
            for name in ("ms_swift_fallback", "lighteval_sidecar")
        },
    }


def _terminal_phase(
    *,
    task_dir: Path,
    run_id: str,
    request_id: str,
    lock_sha256: str,
    requirements_lock_path: Path,
    requirements_lock_sha256: str,
    session: str,
    started_at: str,
    command_records: list[dict[str, Any]],
    state: str,
    runtime_manifest_path: Path | None = None,
    runtime_manifest_sha256: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    payload = _phase_payload(
        state=state,
        task_dir=task_dir,
        run_id=run_id,
        request_id=request_id,
        lock_sha256=lock_sha256,
        requirements_lock_path=requirements_lock_path,
        requirements_lock_sha256=requirements_lock_sha256,
        session=session,
        started_at=started_at,
        command_records=command_records,
        runtime_manifest_path=runtime_manifest_path,
        runtime_manifest_sha256=runtime_manifest_sha256,
        error=error,
    )
    path = _phase_receipt_path(task_dir)
    if path.exists():
        existing = _read_json(path, field="phase_receipt")
        _validate_terminal_phase_receipt(
            existing,
            task_dir=task_dir,
            run_id=run_id,
            request_id=request_id,
            lock_sha256=lock_sha256,
            requirements_lock_path=requirements_lock_path,
            requirements_lock_sha256=requirements_lock_sha256,
            session=session,
        )
        _project_terminal_status(
            task_dir,
            existing,
            run_id=run_id,
            request_id=request_id,
            lock_sha256=lock_sha256,
            requirements_lock_sha256=requirements_lock_sha256,
        )
        return existing
    _write_nonreplace_json(path, payload)
    _project_terminal_status(
        task_dir,
        payload,
        run_id=run_id,
        request_id=request_id,
        lock_sha256=lock_sha256,
        requirements_lock_sha256=requirements_lock_sha256,
    )
    return payload


def run_bootstrap(
    *,
    workspace: Path,
    task_dir: Path,
    run_id: str,
    request_id: str,
    toolchain_lock: Path,
    expected_toolchain_lock_sha256: str,
    requirements_lock: Path,
    expected_requirements_lock_sha256: str,
    expected_runner_sha256: str,
) -> dict[str, Any]:
    """Run the one allowed bootstrap phase and always attempt a terminal receipt."""

    _require_linux()
    run_id = _validate_identifier(run_id, "run_id")
    request_id = _validate_identifier(request_id, "request_id")
    expected_runner_sha256 = _validate_sha256(
        expected_runner_sha256, "expected_runner_sha256"
    )
    expected_toolchain_lock_sha256 = _validate_sha256(
        expected_toolchain_lock_sha256, "expected_toolchain_lock_sha256"
    )
    expected_requirements_lock_sha256 = _validate_sha256(
        expected_requirements_lock_sha256, "expected_requirements_lock_sha256"
    )
    _, task = _validate_workspace_and_task(workspace, task_dir)
    session = _tmux_session(run_id, request_id)
    started_at = _now()
    command_records: list[dict[str, Any]] = []
    lock_sha256 = expected_toolchain_lock_sha256
    requirements_lock_path = requirements_lock
    requirements_lock_sha256 = expected_requirements_lock_sha256
    instance_lock = None
    try:
        if runner_sha256() != expected_runner_sha256:
            raise BootstrapError("runner_sha256_mismatch", "runner SHA-256 mismatch")
        lock, lock_sha256 = _load_toolchain_lock(
            toolchain_lock, expected_toolchain_lock_sha256
        )
        requirements_lock_path, requirements_lock_sha256 = _load_requirements_lock(
            requirements_lock,
            expected_requirements_lock_sha256,
            lock=lock,
        )
        instance_lock = _acquire_instance_lock()
        terminal = _phase_receipt_path(task)
        if terminal.exists():
            existing = _read_json(terminal, field="phase_receipt")
            _validate_terminal_phase_receipt(
                existing,
                task_dir=task,
                run_id=run_id,
                request_id=request_id,
                lock_sha256=lock_sha256,
                requirements_lock_path=requirements_lock_path,
                requirements_lock_sha256=requirements_lock_sha256,
                session=session,
            )
            _project_terminal_status(
                task,
                existing,
                run_id=run_id,
                request_id=request_id,
                lock_sha256=lock_sha256,
                requirements_lock_sha256=requirements_lock_sha256,
            )
            return existing
        _write_status(
            task,
            _status_payload(
                state="running",
                run_id=run_id,
                request_id=request_id,
                lock_sha256=lock_sha256,
                requirements_lock_sha256=requirements_lock_sha256,
            ),
        )
        runtime_root = REMOTE_ROOT / "runtime" / "toolchains" / lock_sha256
        factory = _clone_clean_checkout(
            component=lock["components"]["llama_factory"],
            target=runtime_root / "LLaMA-Factory",
            lock_sha256=lock_sha256,
            command_records=command_records,
        )
        llama_cpp = _clone_clean_checkout(
            component=lock["components"]["llama_cpp"],
            target=runtime_root / "llama.cpp",
            lock_sha256=lock_sha256,
            command_records=command_records,
        )
        venv_dir = REMOTE_ROOT / "runtime" / "envs" / lock_sha256
        python = _create_or_validate_venv(venv_dir, command_records)
        python_environment = _install_and_verify_llama_factory(
            python=python,
            checkout=factory,
            requirements_lock=requirements_lock_path,
            requirements_lock_sha256=requirements_lock_sha256,
            command_records=command_records,
        )
        llama_cpp_binaries, cuda_toolkit = _build_and_verify_llama_cpp(
            checkout=llama_cpp,
            component=lock["components"]["llama_cpp"],
            cmake=python.parent / "cmake",
            expected_toolkit_major_minor=lock["runtime"]["cuda"]["toolkit_major_minor"],
            command_records=command_records,
        )
        manifest_path = _runtime_manifest_path(task)
        manifest = _runtime_manifest(
            task_dir=task,
            run_id=run_id,
            request_id=request_id,
            lock_sha256=lock_sha256,
            lock=lock,
            requirements_lock=requirements_lock_path,
            requirements_lock_sha256=requirements_lock_sha256,
            factory_checkout=factory,
            llama_cpp_checkout=llama_cpp,
            venv_dir=venv_dir,
            python_environment=python_environment,
            cuda_toolkit=cuda_toolkit,
            llama_cpp_binaries=llama_cpp_binaries,
        )
        manifest_sha256 = _write_nonreplace_json(manifest_path, manifest)
        receipt = _terminal_phase(
            task_dir=task,
            run_id=run_id,
            request_id=request_id,
            lock_sha256=lock_sha256,
            requirements_lock_path=requirements_lock_path,
            requirements_lock_sha256=requirements_lock_sha256,
            session=session,
            started_at=started_at,
            command_records=command_records,
            state="succeeded",
            runtime_manifest_path=manifest_path,
            runtime_manifest_sha256=manifest_sha256,
        )
        _write_status(
            task,
            _status_payload(
                state="succeeded",
                run_id=run_id,
                request_id=request_id,
                lock_sha256=lock_sha256,
                requirements_lock_sha256=requirements_lock_sha256,
            ),
        )
        return receipt
    except Exception as error:  # noqa: BLE001 - terminal receipt must cover unexpected process failures.
        safe_error = _safe_error(error)
        try:
            receipt = _terminal_phase(
                task_dir=task,
                run_id=run_id,
                request_id=request_id,
                lock_sha256=lock_sha256,
                requirements_lock_path=requirements_lock_path,
                requirements_lock_sha256=requirements_lock_sha256,
                session=session,
                started_at=started_at,
                command_records=command_records,
                state="failed",
                error=safe_error,
            )
            _write_status(
                task,
                _status_payload(
                    state="failed",
                    run_id=run_id,
                    request_id=request_id,
                    lock_sha256=lock_sha256,
                    requirements_lock_sha256=requirements_lock_sha256,
                    error=safe_error,
                ),
            )
            return receipt
        except Exception as receipt_error:  # noqa: BLE001 - preserve the original failure if receipt I/O also fails.
            if isinstance(error, BootstrapError):
                raise error
            raise BootstrapError(
                "phase_receipt_write_failed", _safe_error(receipt_error)
            ) from error
    finally:
        if instance_lock is not None:
            _release_instance_lock(instance_lock)


def submit_bootstrap(
    *,
    workspace: Path,
    task_dir: Path,
    run_id: str,
    request_id: str,
    toolchain_lock: Path,
    expected_toolchain_lock_sha256: str,
    requirements_lock: Path,
    expected_requirements_lock_sha256: str,
    expected_runner_sha256: str,
    submission_receipt: Path,
) -> dict[str, Any]:
    """Validate, flock, and idempotently start the fixed `run` command in tmux."""

    _require_linux()
    run_id = _validate_identifier(run_id, "run_id")
    request_id = _validate_identifier(request_id, "request_id")
    expected_runner_sha256 = _validate_sha256(
        expected_runner_sha256, "expected_runner_sha256"
    )
    expected_toolchain_lock_sha256 = _validate_sha256(
        expected_toolchain_lock_sha256, "expected_toolchain_lock_sha256"
    )
    expected_requirements_lock_sha256 = _validate_sha256(
        expected_requirements_lock_sha256, "expected_requirements_lock_sha256"
    )
    _, task = _validate_workspace_and_task(workspace, task_dir)
    receipt_path = _submission_path(task, submission_receipt)
    session = _tmux_session(run_id, request_id)
    lock_sha256 = expected_toolchain_lock_sha256
    requirements_lock_path = requirements_lock
    requirements_lock_sha256 = expected_requirements_lock_sha256
    try:
        if runner_sha256() != expected_runner_sha256:
            raise BootstrapError("runner_sha256_mismatch", "runner SHA-256 mismatch")
        lock, lock_sha256 = _load_toolchain_lock(
            toolchain_lock, expected_toolchain_lock_sha256
        )
        requirements_lock_path, requirements_lock_sha256 = _load_requirements_lock(
            requirements_lock,
            expected_requirements_lock_sha256,
            lock=lock,
        )
        with _submission_lock(task):
            terminal_path = _phase_receipt_path(task)
            if receipt_path.exists():
                existing = _read_json(receipt_path, field="submission_receipt")
                if existing.get("schema") != SUBMISSION_SCHEMA:
                    raise BootstrapError(
                        "submission_receipt_invalid",
                        "submission receipt schema mismatch",
                    )
                _assert_identity(
                    existing,
                    run_id=run_id,
                    request_id=request_id,
                    lock_sha256=lock_sha256,
                    requirements_lock_sha256=requirements_lock_sha256,
                )
                if existing.get("task_dir") != str(task):
                    raise BootstrapError(
                        "submission_receipt_invalid", "submission receipt task mismatch"
                    )
                if existing.get("requirements_lock_path") != str(
                    requirements_lock_path
                ):
                    raise BootstrapError(
                        "submission_receipt_invalid",
                        "submission receipt requirements lock mismatch",
                    )
                existing_state = existing.get("state")
                if existing_state not in {"submitted", "running", "failed"}:
                    raise BootstrapError(
                        "submission_receipt_invalid",
                        "submission receipt state is invalid",
                    )
                if existing.get("tmux_session") != session:
                    raise BootstrapError(
                        "submission_receipt_invalid",
                        "submission receipt tmux session mismatch",
                    )
                created_at = existing.get("created_at")
                if not isinstance(created_at, str) or not created_at:
                    raise BootstrapError(
                        "submission_receipt_invalid",
                        "submission receipt has no creation time",
                    )
                existing_error = existing.get("error")
                if existing_state == "failed" and (
                    not isinstance(existing_error, str) or not existing_error.strip()
                ):
                    raise BootstrapError(
                        "submission_receipt_invalid",
                        "failed submission receipt has no error",
                    )
                terminal: dict[str, Any] | None = None
                if terminal_path.exists():
                    terminal = _read_json(terminal_path, field="phase_receipt")
                    _validate_terminal_phase_receipt(
                        terminal,
                        task_dir=task,
                        run_id=run_id,
                        request_id=request_id,
                        lock_sha256=lock_sha256,
                        requirements_lock_path=requirements_lock_path,
                        requirements_lock_sha256=requirements_lock_sha256,
                        session=session,
                    )
                    _project_terminal_status(
                        task,
                        terminal,
                        run_id=run_id,
                        request_id=request_id,
                        lock_sha256=lock_sha256,
                        requirements_lock_sha256=requirements_lock_sha256,
                    )
                if existing_state == "failed":
                    if terminal is None:
                        terminal = _terminal_phase(
                            task_dir=task,
                            run_id=run_id,
                            request_id=request_id,
                            lock_sha256=lock_sha256,
                            requirements_lock_path=requirements_lock_path,
                            requirements_lock_sha256=requirements_lock_sha256,
                            session=session,
                            started_at=created_at,
                            command_records=[],
                            state="failed",
                            error=existing_error,
                        )
                    terminal_state = _validate_terminal_phase_receipt(
                        terminal,
                        task_dir=task,
                        run_id=run_id,
                        request_id=request_id,
                        lock_sha256=lock_sha256,
                        requirements_lock_path=requirements_lock_path,
                        requirements_lock_sha256=requirements_lock_sha256,
                        session=session,
                    )
                    if (
                        terminal_state != "failed"
                        or terminal.get("error") != existing_error
                    ):
                        raise BootstrapError(
                            "phase_receipt_invalid",
                            "failed submission conflicts with terminal phase receipt",
                        )
                    return existing
                if terminal is not None:
                    return existing
                tmux = _tmux_active(session)
                if tmux["active"]:
                    return existing
                command = [
                    "python3",
                    str(runner_path()),
                    "run",
                    "--workspace",
                    str(REMOTE_ROOT),
                    "--task-dir",
                    str(task),
                    "--run-id",
                    run_id,
                    "--request-id",
                    request_id,
                    "--toolchain-lock",
                    str(_resolve_existing(toolchain_lock, field="toolchain_lock")),
                    "--expected-toolchain-lock-sha256",
                    lock_sha256,
                    "--requirements-lock",
                    str(requirements_lock_path),
                    "--expected-requirements-lock-sha256",
                    requirements_lock_sha256,
                    "--expected-runner-sha256",
                    expected_runner_sha256,
                ]
                _require_command(
                    ["tmux", "new-session", "-d", "-s", session, shlex.join(command)],
                    timeout=120,
                )
                _write_status(
                    task,
                    _status_payload(
                        state="running",
                        run_id=run_id,
                        request_id=request_id,
                        lock_sha256=lock_sha256,
                        requirements_lock_sha256=requirements_lock_sha256,
                    ),
                )
                return existing
            if terminal_path.exists():
                terminal = _read_json(terminal_path, field="phase_receipt")
                terminal_state = _validate_terminal_phase_receipt(
                    terminal,
                    task_dir=task,
                    run_id=run_id,
                    request_id=request_id,
                    lock_sha256=lock_sha256,
                    requirements_lock_path=requirements_lock_path,
                    requirements_lock_sha256=requirements_lock_sha256,
                    session=session,
                )
                _project_terminal_status(
                    task,
                    terminal,
                    run_id=run_id,
                    request_id=request_id,
                    lock_sha256=lock_sha256,
                    requirements_lock_sha256=requirements_lock_sha256,
                )
                terminal_error = terminal.get("error")
                state = "running" if terminal_state == "succeeded" else "failed"
                payload = _submission_payload(
                    state=state,
                    task_dir=task,
                    run_id=run_id,
                    request_id=request_id,
                    lock_sha256=lock_sha256,
                    requirements_lock_path=requirements_lock_path,
                    requirements_lock_sha256=requirements_lock_sha256,
                    session=session,
                    error=terminal_error if terminal_state == "failed" else None,
                )
                _write_nonreplace_json(receipt_path, payload)
                return payload
            tmux = _tmux_active(session)
            if tmux["active"]:
                payload = _submission_payload(
                    state="running",
                    task_dir=task,
                    run_id=run_id,
                    request_id=request_id,
                    lock_sha256=lock_sha256,
                    requirements_lock_path=requirements_lock_path,
                    requirements_lock_sha256=requirements_lock_sha256,
                    session=session,
                )
            else:
                command = [
                    "python3",
                    str(runner_path()),
                    "run",
                    "--workspace",
                    str(REMOTE_ROOT),
                    "--task-dir",
                    str(task),
                    "--run-id",
                    run_id,
                    "--request-id",
                    request_id,
                    "--toolchain-lock",
                    str(_resolve_existing(toolchain_lock, field="toolchain_lock")),
                    "--expected-toolchain-lock-sha256",
                    lock_sha256,
                    "--requirements-lock",
                    str(requirements_lock_path),
                    "--expected-requirements-lock-sha256",
                    requirements_lock_sha256,
                    "--expected-runner-sha256",
                    expected_runner_sha256,
                ]
                _require_command(
                    ["tmux", "new-session", "-d", "-s", session, shlex.join(command)],
                    timeout=120,
                )
                payload = _submission_payload(
                    state="submitted",
                    task_dir=task,
                    run_id=run_id,
                    request_id=request_id,
                    lock_sha256=lock_sha256,
                    requirements_lock_path=requirements_lock_path,
                    requirements_lock_sha256=requirements_lock_sha256,
                    session=session,
                )
            _write_status(
                task,
                _status_payload(
                    state="running",
                    run_id=run_id,
                    request_id=request_id,
                    lock_sha256=lock_sha256,
                    requirements_lock_sha256=requirements_lock_sha256,
                ),
            )
            _write_nonreplace_json(receipt_path, payload)
            return payload
    except BootstrapError as error:
        failure = _submission_payload(
            state="failed",
            task_dir=task,
            run_id=run_id,
            request_id=request_id,
            lock_sha256=lock_sha256,
            requirements_lock_path=requirements_lock_path,
            requirements_lock_sha256=requirements_lock_sha256,
            session=session,
            error=str(error),
        )
        if not receipt_path.exists():
            _write_nonreplace_json(receipt_path, failure)
        _terminal_phase(
            task_dir=task,
            run_id=run_id,
            request_id=request_id,
            lock_sha256=lock_sha256,
            requirements_lock_path=requirements_lock_path,
            requirements_lock_sha256=requirements_lock_sha256,
            session=session,
            started_at=_now(),
            command_records=[],
            state="failed",
            error=str(error),
        )
        _write_status(
            task,
            _status_payload(
                state="failed",
                run_id=run_id,
                request_id=request_id,
                lock_sha256=lock_sha256,
                requirements_lock_sha256=requirements_lock_sha256,
                error=str(error),
            ),
        )
        return failure


def reconcile_bootstrap(
    *, task_dir: Path, run_id: str, request_id: str
) -> dict[str, Any]:
    """Read only the terminal receipt, projected status, and fixed tmux session."""

    _require_linux()
    run_id = _validate_identifier(run_id, "run_id")
    request_id = _validate_identifier(request_id, "request_id")
    remote_root = REMOTE_ROOT.expanduser().resolve()
    task = _ensure_within(task_dir, remote_root, field="task_dir", allow_missing=True)
    try:
        task.relative_to((remote_root / "jobs").resolve())
    except ValueError as error:
        raise BootstrapError(
            "task_dir_invalid", "task_dir must be inside REMOTE_ROOT/jobs"
        ) from error
    status_file = _status_path(task)
    phase_file = _phase_receipt_path(task)
    status = _read_json(status_file, field="status") if status_file.is_file() else None
    phase_receipt = (
        _read_json(phase_file, field="phase_receipt") if phase_file.is_file() else None
    )
    session = _tmux_session(run_id, request_id)
    tmux = _tmux_active(session)
    if status is not None:
        status_lock = status.get("toolchain_lock_sha256")
        status_requirements_lock = status.get("requirements_lock_sha256")
        if not isinstance(status_lock, str) or not isinstance(
            status_requirements_lock, str
        ):
            raise BootstrapError("status_invalid", "status has no lock hash")
        if status.get("schema") != STATUS_SCHEMA:
            raise BootstrapError("status_invalid", "status schema is invalid")
        _assert_identity(
            status,
            run_id=run_id,
            request_id=request_id,
            lock_sha256=status_lock,
            requirements_lock_sha256=status_requirements_lock,
        )
    if phase_receipt is not None:
        receipt_lock = phase_receipt.get("toolchain_lock_sha256")
        receipt_requirements_lock = phase_receipt.get("requirements_lock_sha256")
        if not isinstance(receipt_lock, str) or not isinstance(
            receipt_requirements_lock, str
        ):
            raise BootstrapError(
                "phase_receipt_invalid", "phase receipt has no lock hash"
            )
        _assert_identity(
            phase_receipt,
            run_id=run_id,
            request_id=request_id,
            lock_sha256=receipt_lock,
            requirements_lock_sha256=receipt_requirements_lock,
        )
        if phase_receipt.get("schema") != PHASE_RECEIPT_SCHEMA or phase_receipt.get(
            "state"
        ) not in {
            "succeeded",
            "failed",
        }:
            raise BootstrapError("phase_receipt_invalid", "phase receipt is invalid")
        state = phase_receipt["state"]
    elif tmux["active"]:
        state = "running"
    else:
        state = "remote_unknown"
    return {
        "schema": RECONCILE_SCHEMA,
        "phase": PHASE,
        "state": state,
        "run_id": run_id,
        "request_id": request_id,
        "status": status,
        "phase_receipt": phase_receipt,
        "tmux": tmux,
    }


def _arguments() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="MF-0 fixed Linux toolchain bootstrap runner"
    )
    actions = parser.add_subparsers(dest="action", required=True)

    submit = actions.add_parser("submit")
    submit.add_argument("--workspace", required=True, type=Path)
    submit.add_argument("--task-dir", required=True, type=Path)
    submit.add_argument("--run-id", required=True)
    submit.add_argument("--request-id", required=True)
    submit.add_argument("--toolchain-lock", required=True, type=Path)
    submit.add_argument("--expected-toolchain-lock-sha256", required=True)
    submit.add_argument("--requirements-lock", required=True, type=Path)
    submit.add_argument("--expected-requirements-lock-sha256", required=True)
    submit.add_argument("--expected-runner-sha256", required=True)
    submit.add_argument("--submission-receipt", required=True, type=Path)

    run = actions.add_parser("run")
    run.add_argument("--workspace", required=True, type=Path)
    run.add_argument("--task-dir", required=True, type=Path)
    run.add_argument("--run-id", required=True)
    run.add_argument("--request-id", required=True)
    run.add_argument("--toolchain-lock", required=True, type=Path)
    run.add_argument("--expected-toolchain-lock-sha256", required=True)
    run.add_argument("--requirements-lock", required=True, type=Path)
    run.add_argument("--expected-requirements-lock-sha256", required=True)
    run.add_argument("--expected-runner-sha256", required=True)

    reconcile = actions.add_parser("reconcile")
    reconcile.add_argument("--task-dir", required=True, type=Path)
    reconcile.add_argument("--run-id", required=True)
    reconcile.add_argument("--request-id", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _arguments().parse_args(argv)
    try:
        if arguments.action == "submit":
            payload = submit_bootstrap(
                workspace=arguments.workspace,
                task_dir=arguments.task_dir,
                run_id=arguments.run_id,
                request_id=arguments.request_id,
                toolchain_lock=arguments.toolchain_lock,
                expected_toolchain_lock_sha256=arguments.expected_toolchain_lock_sha256,
                requirements_lock=arguments.requirements_lock,
                expected_requirements_lock_sha256=arguments.expected_requirements_lock_sha256,
                expected_runner_sha256=arguments.expected_runner_sha256,
                submission_receipt=arguments.submission_receipt,
            )
            _print_json(payload)
            return 0 if payload.get("state") in {"submitted", "running"} else 2
        if arguments.action == "run":
            payload = run_bootstrap(
                workspace=arguments.workspace,
                task_dir=arguments.task_dir,
                run_id=arguments.run_id,
                request_id=arguments.request_id,
                toolchain_lock=arguments.toolchain_lock,
                expected_toolchain_lock_sha256=arguments.expected_toolchain_lock_sha256,
                requirements_lock=arguments.requirements_lock,
                expected_requirements_lock_sha256=arguments.expected_requirements_lock_sha256,
                expected_runner_sha256=arguments.expected_runner_sha256,
            )
            _print_json(payload)
            return 0 if payload.get("state") == "succeeded" else 2
        payload = reconcile_bootstrap(
            task_dir=arguments.task_dir,
            run_id=arguments.run_id,
            request_id=arguments.request_id,
        )
        _print_json(payload)
        return 0
    except BootstrapError as error:
        _print_json(
            {
                "schema": "nmf-runner-error/v1",
                "error_code": error.code,
                "error": _redact(str(error)),
            }
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
