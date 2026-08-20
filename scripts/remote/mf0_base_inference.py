from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import platform
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - the production runner is Linux-only.
    fcntl = None


REMOTE_ROOT = Path("/root/autodl-tmp/novel-model-factory-v1")
PHASE = "mf0_base_inference"
RUN_MANIFEST_SCHEMA = "model-factory-mf0-base-inference-run/v1"
OUTPUT_MANIFEST_SCHEMA = "model-factory-mf0-base-inference-output/v1"
SUBMISSION_SCHEMA = "model-factory-autodl-submission/v1"
PHASE_RECEIPT_SCHEMA = "nmf-phase-receipt/v1"
STATUS_SCHEMA = "nmf-remote-status/v1"
RECONCILE_SCHEMA = "model-factory-autodl-reconcile/v1"
IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
REVISION_PATTERN = re.compile(r"^[0-9a-f]{40}$")
REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
MAX_ARCHIVE_MEMBER_SIZE = 64 * 1024 * 1024
MAX_ARCHIVE_TOTAL_SIZE = 512 * 1024 * 1024
EXPECTED_CHUNK_COUNT = 200
REQUIRED_CONTRACT_HASHES = frozenset(
    {"model_lock", "prompt", "response_schema", "selection_gate", "toolchain_lock"}
)


class InferenceError(RuntimeError):
    """A stable remote-runner failure that is safe to place in a receipt."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _canonical_payload(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def _canonical_json(payload: Any) -> bytes:
    return _canonical_payload(payload) + b"\n"


def _print_json(payload: dict[str, Any]) -> None:
    sys.stdout.buffer.write(_canonical_json(payload))
    sys.stdout.buffer.flush()


def sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def runner_path() -> Path:
    return Path(__file__).resolve()


def runner_sha256() -> str:
    return sha256_file(runner_path())


def _safe_error(error: BaseException) -> str:
    text = f"{type(error).__name__}: {error}"
    text = re.sub(r"\bhf_[A-Za-z0-9]{8,}\b", "hf_***", text)
    return text[-4000:]


def _require_linux() -> None:
    if platform.system() != "Linux" or fcntl is None:
        raise InferenceError("linux_required", "MF-0 base inference runner only runs on Linux")


def _validate_identifier(value: str, field: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER_PATTERN.fullmatch(value):
        raise InferenceError("identifier_invalid", f"{field} is invalid")
    return value


def _validate_sha256(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise InferenceError("sha256_invalid", f"{field} must be a SHA-256")
    lowered = value.lower()
    if not SHA256_PATTERN.fullmatch(lowered):
        raise InferenceError("sha256_invalid", f"{field} must be a 64-character SHA-256")
    return lowered


def _read_json_bytes(raw: bytes, *, field: str, canonical: bool = False) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise InferenceError("json_invalid", f"{field} is not valid UTF-8 JSON") from error
    if not isinstance(payload, dict):
        raise InferenceError("json_invalid", f"{field} must be a JSON object")
    if canonical and raw != _canonical_json(payload):
        raise InferenceError("json_not_canonical", f"{field} is not canonical JSON")
    return payload


def _read_json(path: Path, *, field: str, canonical: bool = False) -> dict[str, Any]:
    try:
        return _read_json_bytes(path.read_bytes(), field=field, canonical=canonical)
    except OSError as error:
        raise InferenceError("path_invalid", f"{field} cannot be read") from error


def _safe_relpath(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise InferenceError("bundle_path_invalid", f"{field} is invalid")
    supplied = PurePosixPath(value)
    if supplied.is_absolute() or ".." in supplied.parts or supplied.as_posix() != value:
        raise InferenceError("bundle_path_invalid", f"{field} escapes the bundle")
    if supplied.parts[0].endswith(":") or value.endswith("/"):
        raise InferenceError("bundle_path_invalid", f"{field} is invalid")
    return value


def _ensure_within(path: Path, root: Path, *, field: str, allow_missing: bool = False) -> Path:
    try:
        resolved = path.expanduser().resolve(strict=not allow_missing)
        resolved.relative_to(root.expanduser().resolve(strict=not allow_missing))
    except (OSError, ValueError) as error:
        raise InferenceError("path_outside_remote_root", f"{field} is outside its fixed root") from error
    return resolved


def _validate_workspace_and_task(workspace: Path, task_dir: Path) -> tuple[Path, Path]:
    remote_root = REMOTE_ROOT.expanduser().resolve()
    if workspace.expanduser().resolve() != remote_root:
        raise InferenceError("workspace_invalid", "workspace must equal the fixed REMOTE_ROOT")
    task = _ensure_within(task_dir, remote_root, field="task_dir", allow_missing=True)
    try:
        task.relative_to((remote_root / "jobs").resolve())
    except ValueError as error:
        raise InferenceError("task_dir_invalid", "task_dir must be under REMOTE_ROOT/jobs") from error
    return remote_root, task


def _classify_file(entry: dict[str, Any]) -> str:
    declared = entry.get("role", entry.get("kind"))
    if declared in {"prompt", "response_schema", "input", "auxiliary"}:
        return str(declared)
    relpath = str(entry["relpath"])
    name = PurePosixPath(relpath).name.lower()
    if (relpath.startswith("inputs/") or "/inputs/" in relpath) and name.endswith(".json"):
        return "input"
    if "prompt" in name:
        return "prompt"
    if "schema" in name and name.endswith(".json"):
        return "response_schema"
    if name.endswith(".json"):
        return "auxiliary"
    return "unknown"


def _validate_candidate(candidate: Any) -> dict[str, Any]:
    if not isinstance(candidate, dict):
        raise InferenceError("run_manifest_invalid", "candidate must be an object")
    required = {"id", "repository", "revision", "thinking", "chat_template_kwargs"}
    if not required.issubset(candidate):
        raise InferenceError("run_manifest_invalid", "candidate fields are incomplete")
    _validate_identifier(candidate["id"], "candidate.id")
    repository = candidate["repository"]
    if not isinstance(repository, str) or not REPOSITORY_PATTERN.fullmatch(repository):
        raise InferenceError("run_manifest_invalid", "candidate.repository is invalid")
    revision = candidate["revision"]
    if not isinstance(revision, str) or not REVISION_PATTERN.fullmatch(revision.lower()):
        raise InferenceError("run_manifest_invalid", "candidate.revision must be an exact commit")
    if not isinstance(candidate["thinking"], str):
        raise InferenceError("run_manifest_invalid", "candidate.thinking is invalid")
    kwargs = candidate["chat_template_kwargs"]
    if not isinstance(kwargs, dict):
        raise InferenceError("run_manifest_invalid", "candidate.chat_template_kwargs is invalid")
    is_qwen3 = "qwen3" in candidate["id"].lower() or "qwen3" in repository.lower()
    if is_qwen3 and (
        candidate["thinking"] != "disabled" or kwargs != {"enable_thinking": False}
    ):
        raise InferenceError(
            "qwen3_thinking_not_disabled",
            "Qwen3 inference must bind enable_thinking=false and thinking=disabled",
        )
    if kwargs.get("enable_thinking") is True:
        raise InferenceError("thinking_enabled", "thinking mode is forbidden for MF-0 base inference")
    return candidate


def _validate_manifest_structure(manifest: dict[str, Any]) -> None:
    required = {
        "schema",
        "run_id",
        "candidate",
        "selection",
        "contracts",
        "runtime",
        "files",
        "root_sha256",
    }
    if not required.issubset(manifest) or manifest.get("schema") != RUN_MANIFEST_SCHEMA:
        raise InferenceError("run_manifest_invalid", "run manifest schema or fields are invalid")
    _validate_identifier(manifest["run_id"], "run_id")
    if "request_id" in manifest:
        raise InferenceError(
            "run_manifest_invalid",
            "the immutable plan Run Bundle must not bind a later execution request_id",
        )
    _validate_candidate(manifest["candidate"])

    selection = manifest["selection"]
    if not isinstance(selection, dict):
        raise InferenceError("run_manifest_invalid", "selection must be an object")
    for key in ("generation_id", "root_sha256", "manifest_sha256", "chunk_count"):
        if key not in selection:
            raise InferenceError("run_manifest_invalid", f"selection.{key} is missing")
    _validate_identifier(selection["generation_id"], "selection.generation_id")
    _validate_sha256(selection["root_sha256"], "selection.root_sha256")
    _validate_sha256(selection["manifest_sha256"], "selection.manifest_sha256")
    if selection["chunk_count"] != EXPECTED_CHUNK_COUNT:
        raise InferenceError("selection_count_invalid", "MF-0 base inference requires 200 chunks")

    contracts = manifest["contracts"]
    if not isinstance(contracts, dict) or not REQUIRED_CONTRACT_HASHES.issubset(contracts):
        raise InferenceError("run_manifest_invalid", "contract hashes are incomplete")
    for name, digest in contracts.items():
        _validate_sha256(digest, f"contracts.{name}")

    runtime = manifest["runtime"]
    if not isinstance(runtime, dict):
        raise InferenceError("run_manifest_invalid", "runtime must be an object")
    if runtime.get("engine") != "llama.cpp" or runtime.get("quantization") != "Q4_K_M":
        raise InferenceError("runtime_invalid", "runtime must be llama.cpp Q4_K_M")
    for key in ("context_size", "max_output_tokens"):
        value = runtime.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise InferenceError("runtime_invalid", f"runtime.{key} must be a positive integer")
    sampling = runtime.get("sampling")
    if not isinstance(sampling, dict) or not {"temperature", "top_p", "seed"}.issubset(sampling):
        raise InferenceError("runtime_invalid", "runtime.sampling is incomplete")
    if isinstance(sampling["temperature"], bool) or not isinstance(
        sampling["temperature"], (int, float)
    ):
        raise InferenceError("runtime_invalid", "sampling.temperature is invalid")
    if isinstance(sampling["top_p"], bool) or not isinstance(sampling["top_p"], (int, float)):
        raise InferenceError("runtime_invalid", "sampling.top_p is invalid")
    if not isinstance(sampling["seed"], int) or isinstance(sampling["seed"], bool):
        raise InferenceError("runtime_invalid", "sampling.seed is invalid")

    expected_root = _validate_sha256(manifest["root_sha256"], "root_sha256")
    without_root = {key: value for key, value in manifest.items() if key != "root_sha256"}
    if sha256_bytes(_canonical_payload(without_root)) != expected_root:
        raise InferenceError("run_manifest_root_mismatch", "run manifest root hash is invalid")


def validate_inference_bundle(
    bundle_path: Path,
    *,
    expected_bundle_sha256: str | None = None,
    expected_run_id: str | None = None,
    expected_request_id: str | None = None,
) -> dict[str, Any]:
    """Validate the deterministic, closed-world inference ZIP without extracting it."""

    try:
        bundle = bundle_path.expanduser().resolve(strict=True)
    except OSError as error:
        raise InferenceError("bundle_missing", "inference bundle does not exist") from error
    bundle_sha256 = sha256_file(bundle)
    if expected_bundle_sha256 is not None and bundle_sha256 != _validate_sha256(
        expected_bundle_sha256, "expected_bundle_sha256"
    ):
        raise InferenceError("bundle_hash_mismatch", "inference bundle hash mismatch")

    try:
        archive = zipfile.ZipFile(bundle)
    except (OSError, zipfile.BadZipFile) as error:
        raise InferenceError("bundle_invalid", "inference bundle is not a valid ZIP") from error
    with archive:
        infos = archive.infolist()
        names = [info.filename for info in infos]
        if len(names) != len(set(names)):
            raise InferenceError("bundle_duplicate_member", "inference bundle has duplicate members")
        if names != sorted(names):
            raise InferenceError("bundle_not_deterministic", "ZIP members must be sorted")
        total_size = 0
        for info in infos:
            _safe_relpath(info.filename, "zip member")
            mode = (info.external_attr >> 16) & 0xFFFF
            if info.is_dir() or stat.S_ISLNK(mode) or info.flag_bits & 0x1:
                raise InferenceError("bundle_member_invalid", "ZIP directories, links, or encryption are forbidden")
            if info.file_size > MAX_ARCHIVE_MEMBER_SIZE:
                raise InferenceError("bundle_too_large", "ZIP member exceeds the size limit")
            total_size += info.file_size
        if total_size > MAX_ARCHIVE_TOTAL_SIZE:
            raise InferenceError("bundle_too_large", "ZIP uncompressed size exceeds the limit")
        if "run-manifest.json" not in names:
            raise InferenceError("run_manifest_missing", "run-manifest.json is missing")
        try:
            members = {name: archive.read(name) for name in names}
        except (OSError, RuntimeError, zipfile.BadZipFile) as error:
            raise InferenceError("bundle_invalid", "ZIP members cannot be read") from error

    manifest = _read_json_bytes(
        members["run-manifest.json"], field="run-manifest.json", canonical=True
    )
    _validate_manifest_structure(manifest)
    if expected_run_id is not None and manifest["run_id"] != expected_run_id:
        raise InferenceError("bundle_identity_mismatch", "bundle run_id mismatch")
    if expected_request_id is not None:
        raise InferenceError(
            "bundle_identity_mismatch", "execution request_id is not part of the plan bundle"
        )

    file_entries = manifest["files"]
    if not isinstance(file_entries, list):
        raise InferenceError("run_manifest_invalid", "files must be an array")
    declared_paths: list[str] = []
    prompt_paths: list[str] = []
    schema_paths: list[str] = []
    input_paths: list[str] = []
    auxiliary_paths: list[str] = []
    chunk_ids: set[str] = set()
    for index, entry in enumerate(file_entries):
        if not isinstance(entry, dict) or not {"relpath", "sha256", "size"}.issubset(entry):
            raise InferenceError("run_manifest_invalid", f"files[{index}] is invalid")
        relpath = _safe_relpath(entry["relpath"], f"files[{index}].relpath")
        if relpath == "run-manifest.json" or relpath in declared_paths:
            raise InferenceError("bundle_duplicate_member", "manifest file paths are not unique")
        declared_paths.append(relpath)
        if relpath not in members:
            raise InferenceError("bundle_member_missing", f"declared member is missing: {relpath}")
        raw = members[relpath]
        if _validate_sha256(entry["sha256"], f"files[{index}].sha256") != sha256_bytes(raw):
            raise InferenceError("bundle_member_hash_mismatch", f"member hash mismatch: {relpath}")
        if not isinstance(entry["size"], int) or isinstance(entry["size"], bool):
            raise InferenceError("run_manifest_invalid", f"member size is invalid: {relpath}")
        if entry["size"] != len(raw):
            raise InferenceError("bundle_member_size_mismatch", f"member size mismatch: {relpath}")
        role = _classify_file(entry)
        if role == "prompt":
            prompt_paths.append(relpath)
        elif role == "response_schema":
            schema_paths.append(relpath)
        elif role == "input":
            payload = _read_json_bytes(raw, field=relpath, canonical=True)
            chunk_id = _validate_identifier(payload.get("chunk_id"), f"{relpath}.chunk_id")
            if chunk_id in chunk_ids:
                raise InferenceError("bundle_chunk_duplicate", f"duplicate chunk_id: {chunk_id}")
            chunk_ids.add(chunk_id)
            input_paths.append(relpath)
        elif role == "auxiliary":
            _read_json_bytes(raw, field=relpath, canonical=False)
            auxiliary_paths.append(relpath)
        else:
            raise InferenceError("bundle_member_role_invalid", f"member role is unknown: {relpath}")

    if declared_paths != sorted(declared_paths):
        raise InferenceError("bundle_not_deterministic", "manifest files must be sorted")
    actual_paths = set(members) - {"run-manifest.json"}
    if actual_paths != set(declared_paths):
        extra = sorted(actual_paths - set(declared_paths))
        missing = sorted(set(declared_paths) - actual_paths)
        raise InferenceError(
            "bundle_closed_world_mismatch", f"bundle closed world mismatch: extra={extra}, missing={missing}"
        )
    if len(prompt_paths) != 1 or len(schema_paths) != 1:
        raise InferenceError("bundle_contract_member_invalid", "bundle needs one prompt and one schema")
    if len(input_paths) != EXPECTED_CHUNK_COUNT or len(chunk_ids) != EXPECTED_CHUNK_COUNT:
        raise InferenceError("bundle_input_count_invalid", "bundle must contain exactly 200 inputs")
    contracts = manifest["contracts"]
    if sha256_bytes(members[prompt_paths[0]]) != contracts["prompt"]:
        raise InferenceError("bundle_contract_hash_mismatch", "prompt contract hash mismatch")
    if sha256_bytes(members[schema_paths[0]]) != contracts["response_schema"]:
        raise InferenceError("bundle_contract_hash_mismatch", "response schema hash mismatch")
    if any("gold" in PurePosixPath(path).name.lower() for path in declared_paths):
        raise InferenceError("bundle_gold_forbidden", "Gold assets must not enter inference bundles")
    contract_paths = {
        "model_lock": "contracts/model-lock.json",
        "selection_gate": "contracts/selection-gate.json",
    }
    for contract_name, contract_path in contract_paths.items():
        if contract_path not in members or sha256_bytes(members[contract_path]) != contracts[
            contract_name
        ]:
            raise InferenceError(
                "bundle_contract_hash_mismatch", f"{contract_name} contract hash mismatch"
            )
    if contracts.get("base_inference_runner") not in {None, runner_sha256()}:
        raise InferenceError("bundle_contract_hash_mismatch", "runner contract hash mismatch")
    model_lock = _read_json_bytes(
        members[contract_paths["model_lock"]], field="contracts/model-lock.json"
    )
    candidates = model_lock.get("candidates")
    locked_candidate = None
    if isinstance(candidates, list):
        locked_candidate = next(
            (
                item
                for item in candidates
                if isinstance(item, dict) and item.get("id") == manifest["candidate"]["id"]
            ),
            None,
        )
    expected_candidate = manifest["candidate"]
    if locked_candidate is None or any(
        locked_candidate.get(key) != expected_candidate[key]
        for key in ("id", "repository", "revision", "thinking", "chat_template_kwargs")
    ):
        raise InferenceError("candidate_lock_mismatch", "candidate is not exactly locked")
    selection_manifest_paths = [
        path for path in auxiliary_paths if path == "selection/manifest.json"
    ]
    if len(selection_manifest_paths) != 1:
        raise InferenceError(
            "selection_manifest_missing", "bundle must contain selection/manifest.json"
        )
    selection_raw = members[selection_manifest_paths[0]]
    selection_manifest = _read_json_bytes(
        selection_raw, field="selection/manifest.json", canonical=False
    )
    selection = manifest["selection"]
    if (
        sha256_bytes(selection_raw) != selection["manifest_sha256"]
        or selection_manifest.get("generation_id") != selection["generation_id"]
        or selection_manifest.get("root_sha256") != selection["root_sha256"]
    ):
        raise InferenceError(
            "selection_manifest_mismatch", "frozen selection manifest identity is invalid"
        )
    chunks = selection_manifest.get("chunks")
    if not isinstance(chunks, list) or len(chunks) != EXPECTED_CHUNK_COUNT:
        raise InferenceError("selection_manifest_invalid", "selection manifest must have 200 chunks")
    expected_input_paths: list[str] = []
    expected_chunk_ids: list[str] = []
    for index, chunk in enumerate(chunks):
        if not isinstance(chunk, dict):
            raise InferenceError("selection_manifest_invalid", f"selection chunk {index} is invalid")
        chunk_id = _validate_identifier(chunk.get("chunk_id"), f"selection.chunks[{index}].chunk_id")
        input_relpath = _safe_relpath(
            chunk.get("input_relpath"), f"selection.chunks[{index}].input_relpath"
        )
        bundle_relpath = f"selection/{input_relpath}"
        expected_digest = _validate_sha256(
            chunk.get("input_sha256"), f"selection.chunks[{index}].input_sha256"
        )
        if bundle_relpath not in members or sha256_bytes(members[bundle_relpath]) != expected_digest:
            raise InferenceError(
                "selection_input_mismatch", f"selection input mismatch: {bundle_relpath}"
            )
        payload = _read_json_bytes(
            members[bundle_relpath], field=bundle_relpath, canonical=True
        )
        if payload.get("chunk_id") != chunk_id:
            raise InferenceError(
                "selection_input_mismatch", f"selection chunk identity mismatch: {chunk_id}"
            )
        expected_input_paths.append(bundle_relpath)
        expected_chunk_ids.append(chunk_id)
    if set(input_paths) != set(expected_input_paths) or len(expected_chunk_ids) != len(
        set(expected_chunk_ids)
    ):
        raise InferenceError(
            "selection_input_coverage_mismatch",
            "bundle inputs must exactly match the ordered frozen selection chunk set",
        )
    return {
        "path": bundle,
        "bundle_sha256": bundle_sha256,
        "manifest": manifest,
        "members": members,
        "prompt_path": prompt_paths[0],
        "schema_path": schema_paths[0],
        "input_paths": expected_input_paths,
        "expected_chunk_ids": expected_chunk_ids,
        "toolchain_lock_sha256": contracts["toolchain_lock"],
    }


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


def _write_nonreplace_bytes(path: Path, content: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)
        _fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)
    return sha256_bytes(content)


def _write_nonreplace_json(path: Path, payload: dict[str, Any]) -> str:
    return _write_nonreplace_bytes(path, _canonical_json(payload))


def _write_status(task_dir: Path, payload: dict[str, Any]) -> str:
    path = _status_path(task_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = _canonical_json(payload)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)
    return sha256_bytes(content)


@contextlib.contextmanager
def _submission_lock(task_dir: Path) -> Iterator[None]:
    if fcntl is None:
        raise InferenceError("linux_required", "flock is unavailable")
    path = task_dir / "control" / "submit.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _acquire_instance_lock() -> Any:
    if fcntl is None:
        raise InferenceError("linux_required", "flock is unavailable")
    path = REMOTE_ROOT / "locks" / "instance.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        handle.close()
        raise InferenceError("instance_busy", "another Model Factory phase is active") from error
    return handle


def _release_instance_lock(handle: Any) -> None:
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    handle.close()


def _command(argv: list[str], *, cwd: Path | None = None, timeout: int = 7200) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return {
            "argv": argv,
            "returncode": completed.returncode,
            "stdout": completed.stdout[-8000:],
            "stderr": completed.stderr[-8000:],
        }
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"argv": argv, "returncode": None, "stdout": "", "stderr": _safe_error(error)}


def _require_command(
    argv: list[str], *, cwd: Path | None = None, timeout: int = 7200
) -> dict[str, Any]:
    record = _command(argv, cwd=cwd, timeout=timeout)
    if record["returncode"] != 0:
        raise InferenceError("command_failed", f"fixed command failed: {Path(argv[0]).name}")
    return record


def _tmux_session(run_id: str, request_id: str) -> str:
    digest = hashlib.sha256(f"{run_id}:{request_id}".encode()).hexdigest()[:20]
    return f"nmf-inference-{digest}"


def _tmux_active(session: str) -> dict[str, Any]:
    record = _command(["tmux", "has-session", "-t", session], timeout=30)
    return {"session": session, "active": record["returncode"] == 0, "returncode": record["returncode"]}


def _phase_receipt_path(task_dir: Path) -> Path:
    return task_dir / "receipts" / "phases" / f"{PHASE}.json"


def _status_path(task_dir: Path) -> Path:
    return task_dir / "receipts" / "status.json"


def _output_generation_dir(task_dir: Path, run_id: str) -> Path:
    return task_dir / "outputs" / "base-inference" / run_id


def _output_manifest_path(task_dir: Path, run_id: str) -> Path:
    return _output_generation_dir(task_dir, run_id) / "output-manifest.json"


def _output_bundle_path(task_dir: Path, run_id: str) -> Path:
    return _output_generation_dir(task_dir, run_id) / "output-bundle.zip"


def _identity(
    *,
    task_dir: Path,
    plan_run_id: str,
    run_id: str,
    request_id: str,
    bundle_sha256: str,
    runtime_manifest_sha256: str,
    toolchain_lock_sha256: str,
    run_manifest_root_sha256: str,
) -> dict[str, Any]:
    return {
        "phase": PHASE,
        "task_dir": str(task_dir),
        "plan_run_id": plan_run_id,
        "run_id": run_id,
        "request_id": request_id,
        "runner_sha256": runner_sha256(),
        "bundle_sha256": bundle_sha256,
        "runtime_manifest_sha256": runtime_manifest_sha256,
        "toolchain_lock_sha256": toolchain_lock_sha256,
        "run_manifest_root_sha256": run_manifest_root_sha256,
        "tmux_session": _tmux_session(run_id, request_id),
    }


def _validate_runtime_manifest(
    path: Path, *, expected_sha256: str, toolchain_lock_sha256: str
) -> dict[str, Any]:
    digest = sha256_file(path)
    if digest != _validate_sha256(expected_sha256, "expected_runtime_manifest_sha256"):
        raise InferenceError("runtime_manifest_hash_mismatch", "runtime manifest hash mismatch")
    payload = _read_json(path, field="runtime_manifest", canonical=True)
    if payload.get("schema") != "model-factory-mf0-runtime-manifest/v1":
        raise InferenceError("runtime_manifest_invalid", "runtime manifest schema is invalid")
    if payload.get("toolchain_lock_sha256") != toolchain_lock_sha256:
        raise InferenceError("runtime_manifest_invalid", "runtime manifest toolchain mismatch")
    runtime = payload.get("runtime")
    if not isinstance(runtime, dict) or not isinstance(runtime.get("llama_cpp"), dict):
        raise InferenceError("runtime_manifest_invalid", "runtime manifest lacks llama.cpp")
    fixed = _runtime_paths_from_toolchain(toolchain_lock_sha256)
    llama_cpp = runtime["llama_cpp"]
    expected_paths = {
        "checkout": fixed["llama_cpp"],
        "llama_cli": fixed["cli"],
        "llama_server": fixed["server"],
        "llama_quantize": fixed["quantizer"],
    }
    for name, expected_path in expected_paths.items():
        if llama_cpp.get(name) != str(expected_path):
            raise InferenceError(
                "runtime_manifest_invalid", f"runtime manifest {name} path is not fixed"
            )
    if llama_cpp.get("cmake_targets") != [
        "llama-cli",
        "llama-server",
        "llama-quantize",
    ]:
        raise InferenceError("runtime_manifest_invalid", "runtime manifest targets are not fixed")
    binary_hashes = llama_cpp.get("binary_sha256")
    binary_paths = {
        "llama_cli": fixed["cli"],
        "llama_server": fixed["server"],
        "llama_quantize": fixed["quantizer"],
    }
    if not isinstance(binary_hashes, dict) or set(binary_hashes) != set(binary_paths):
        raise InferenceError("runtime_manifest_invalid", "runtime manifest binary hashes are invalid")
    for name, binary_path in binary_paths.items():
        if not binary_path.is_file():
            raise InferenceError(
                "runtime_manifest_invalid", f"runtime manifest binary is missing: {name}"
            )
        declared = _validate_sha256(binary_hashes.get(name), f"runtime.llama_cpp.{name}")
        if sha256_file(binary_path) != declared:
            raise InferenceError(
                "runtime_manifest_invalid", f"runtime manifest binary hash mismatch: {name}"
            )
    return payload


def _assert_identity(payload: dict[str, Any], expected: dict[str, Any]) -> None:
    for key, value in expected.items():
        if payload.get(key) != value:
            raise InferenceError("receipt_identity_mismatch", f"receipt mismatches {key}")


def _status_payload(state: str, identity: dict[str, Any], error: str | None = None) -> dict[str, Any]:
    payload = {"schema": STATUS_SCHEMA, "state": state, **identity, "updated_at": _now()}
    if error:
        payload["error"] = error
    return payload


def _submission_payload(state: str, identity: dict[str, Any]) -> dict[str, Any]:
    return {"schema": SUBMISSION_SCHEMA, "state": state, **identity, "created_at": _now()}


def _phase_payload(
    state: str,
    identity: dict[str, Any],
    *,
    started_at: str,
    command_records: list[dict[str, Any]],
    output_manifest_path: Path | None = None,
    output_manifest_sha256: str | None = None,
    output_bundle_path: Path | None = None,
    output_bundle_sha256: str | None = None,
    output_root_sha256: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema": PHASE_RECEIPT_SCHEMA,
        "state": state,
        **identity,
        "started_at": started_at,
        "finished_at": _now(),
        "exit_code": 0 if state == "succeeded" else 1,
        "completed_chunks": EXPECTED_CHUNK_COUNT if state == "succeeded" else 0,
        "status_path": str(_status_path(Path(identity["task_dir"]))),
        "output_manifest_path": str(output_manifest_path) if output_manifest_path else None,
        "output_manifest_sha256": output_manifest_sha256,
        "output_bundle_path": str(output_bundle_path) if output_bundle_path else None,
        "output_bundle_sha256": output_bundle_sha256,
        "output_root_sha256": output_root_sha256,
        "command_records": command_records,
    }
    if error:
        payload["error"] = error
    return payload


def _prompt_text(bundle: dict[str, Any]) -> str:
    raw = bundle["members"][bundle["prompt_path"]]
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return raw.decode("utf-8")
    if isinstance(payload, dict):
        for key in ("system", "prompt", "template", "text"):
            if isinstance(payload.get(key), str) and payload[key]:
                return payload[key]
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _chat_request(
    manifest: dict[str, Any], prompt: str, input_payload: dict[str, Any]
) -> dict[str, Any]:
    runtime = manifest["runtime"]
    sampling = runtime["sampling"]
    request: dict[str, Any] = {
        "model": manifest["candidate"]["id"],
        "messages": [
            {"role": "system", "content": prompt},
            {
                "role": "user",
                "content": json.dumps(
                    input_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ),
            },
        ],
        "temperature": sampling["temperature"],
        "top_p": sampling["top_p"],
        "seed": sampling["seed"],
        "max_tokens": runtime["max_output_tokens"],
        "stream": False,
    }
    kwargs = manifest["candidate"]["chat_template_kwargs"]
    if kwargs:
        request["chat_template_kwargs"] = kwargs
    return request


def _runtime_paths_from_toolchain(toolchain: str) -> dict[str, Path]:
    runtime = REMOTE_ROOT / "runtime" / "toolchains" / toolchain
    llama_cpp = runtime / "llama.cpp"
    python = REMOTE_ROOT / "runtime" / "envs" / toolchain / "bin" / "python"
    return {
        "python": python,
        "llama_cpp": llama_cpp,
        "converter": llama_cpp / "convert_hf_to_gguf.py",
        "cli": llama_cpp / "build" / "bin" / "llama-cli",
        "quantizer": llama_cpp / "build" / "bin" / "llama-quantize",
        "server": llama_cpp / "build" / "bin" / "llama-server",
    }


def _runtime_paths(manifest: dict[str, Any]) -> dict[str, Path]:
    toolchain = manifest["contracts"]["toolchain_lock"]
    paths = _runtime_paths_from_toolchain(toolchain)
    candidate = manifest["candidate"]
    repository_key = candidate["repository"].replace("/", "--")
    model_dir = REMOTE_ROOT / "cache" / "huggingface" / repository_key / candidate["revision"]
    return {**paths, "model_dir": model_dir}


def _require_runtime_file(path: Path, name: str) -> Path:
    if not path.is_file():
        raise InferenceError("runtime_missing", f"fixed runtime file is missing: {name}")
    return path


def _prepare_q4_model(
    manifest: dict[str, Any], task_dir: Path, command_records: list[dict[str, Any]]
) -> dict[str, Any]:
    paths = _runtime_paths(manifest)
    python = _require_runtime_file(paths["python"], "python")
    converter = _require_runtime_file(paths["converter"], "convert_hf_to_gguf.py")
    quantizer = _require_runtime_file(paths["quantizer"], "llama-quantize")
    server = _require_runtime_file(paths["server"], "llama-server")
    model_dir = paths["model_dir"]
    model_dir.parent.mkdir(parents=True, exist_ok=True)
    candidate = manifest["candidate"]
    snapshot_script = (
        "import os,sys;"
        "os.environ['HF_HOME']=sys.argv[4];"
        "from huggingface_hub import snapshot_download;"
        "snapshot_download(repo_id=sys.argv[1],revision=sys.argv[2],"
        "local_dir=sys.argv[3],local_dir_use_symlinks=False)"
    )
    snapshot = _require_command(
        [
            str(python),
            "-c",
            snapshot_script,
            candidate["repository"],
            candidate["revision"],
            str(model_dir),
            str(REMOTE_ROOT / "cache" / "huggingface"),
        ],
        timeout=14400,
    )
    command_records.append(snapshot)
    artifact_dir = task_dir / "work" / "base-inference-model"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    f16 = artifact_dir / f"{candidate['id']}-F16.gguf"
    q4 = artifact_dir / f"{candidate['id']}-Q4_K_M.gguf"
    convert = _require_command(
        [str(python), str(converter), str(model_dir), "--outfile", str(f16), "--outtype", "f16"],
        cwd=paths["llama_cpp"],
        timeout=14400,
    )
    command_records.append(convert)
    _require_runtime_file(f16, "converted F16 GGUF")
    quantize = _require_command([str(quantizer), str(f16), str(q4), "Q4_K_M"], timeout=14400)
    command_records.append(quantize)
    _require_runtime_file(q4, "Q4_K_M GGUF")
    return {
        "f16_path": f16,
        "f16_sha256": sha256_file(f16),
        "q4_path": q4,
        "q4_sha256": sha256_file(q4),
        "server": server,
        "model_snapshot": model_dir,
    }


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as handle:
        handle.bind(("127.0.0.1", 0))
        return int(handle.getsockname()[1])


def _wait_for_server(process: subprocess.Popen[Any], port: int, timeout: int = 180) -> None:
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{port}/health"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise InferenceError("llama_server_failed", "llama-server exited before health check")
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            time.sleep(1)
    raise InferenceError("llama_server_timeout", "llama-server health check timed out")


def _post_chat(port: int, payload: dict[str, Any]) -> tuple[int, bytes]:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        data=_canonical_payload(payload),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=900) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except (OSError, urllib.error.URLError) as error:
        raise InferenceError("inference_transport_failed", "loopback inference request failed") from error


def _validate_openai_response(raw: bytes) -> None:
    payload = _read_json_bytes(raw, field="llama-server response")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise InferenceError("inference_response_invalid", "OpenAI response has no choices")
    message = choices[0].get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        raise InferenceError("inference_response_invalid", "OpenAI response has no message content")


def _infer_chunks(
    bundle: dict[str, Any],
    model: dict[str, Any],
    output_dir: Path,
    command_records: list[dict[str, Any]],
    identity: dict[str, Any],
) -> None:
    manifest = bundle["manifest"]
    chunks_dir = output_dir / "chunks"
    chunks_dir.mkdir(parents=True)
    port = _free_port()
    task_dir = Path(identity["task_dir"])
    log_path = task_dir / "logs" / "llama-server.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    server_argv = [
        str(model["server"]),
        "--model",
        str(model["q4_path"]),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--ctx-size",
        str(manifest["runtime"]["context_size"]),
        "--n-gpu-layers",
        "999",
    ]
    with log_path.open("wb") as log:
        try:
            process = subprocess.Popen(server_argv, stdout=log, stderr=subprocess.STDOUT)
        except OSError as error:
            raise InferenceError("llama_server_failed", "cannot start fixed llama-server") from error
        command_records.append({"argv": server_argv, "pid": process.pid, "log_path": str(log_path)})
        try:
            _wait_for_server(process, port)
            prompt = _prompt_text(bundle)
            for relpath in bundle["input_paths"]:
                input_raw = bundle["members"][relpath]
                input_payload = _read_json_bytes(input_raw, field=relpath, canonical=True)
                chunk_id = input_payload["chunk_id"]
                chat = _chat_request(manifest, prompt, input_payload)
                request_bytes = _canonical_payload(chat)
                status, response_raw = _post_chat(port, chat)
                if status != 200:
                    raise InferenceError("inference_http_failed", f"chunk {chunk_id} returned HTTP {status}")
                _validate_openai_response(response_raw)
                response_text = response_raw.decode("utf-8")
                _write_nonreplace_json(
                    chunks_dir / f"{chunk_id}.json",
                    {
                        "schema": "model-factory-mf0-base-inference-chunk/v1",
                        "plan_run_id": manifest["run_id"],
                        "run_id": identity["run_id"],
                        "request_id": identity["request_id"],
                        "candidate_id": manifest["candidate"]["id"],
                        "chunk_id": chunk_id,
                        "input_relpath": relpath,
                        "input_sha256": sha256_bytes(input_raw),
                        "request_sha256": sha256_bytes(request_bytes),
                        "response_sha256": sha256_bytes(response_raw),
                        "raw_response_utf8": response_text,
                        "http_status": status,
                        "created_at": _now(),
                    },
                )
                _write_status(
                    task_dir,
                    {
                        **_status_payload("running", identity),
                        "completed_chunks": len(list(chunks_dir.glob("*.json"))),
                    },
                )
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=30)


def _chunk_member_entries(output_dir: Path, bundle: dict[str, Any]) -> list[dict[str, Any]]:
    expected_inputs = {
        _read_json_bytes(bundle["members"][relpath], field=relpath, canonical=True)["chunk_id"]: (
            relpath,
            sha256_bytes(bundle["members"][relpath]),
        )
        for relpath in bundle["input_paths"]
    }
    paths = sorted((output_dir / "chunks").glob("*.json"))
    if len(paths) != EXPECTED_CHUNK_COUNT:
        raise InferenceError("output_incomplete", "all 200 chunk outputs are required")
    members: list[dict[str, Any]] = []
    seen: set[str] = set()
    for path in paths:
        payload = _read_json(path, field=path.name, canonical=True)
        chunk_id = payload.get("chunk_id")
        if chunk_id not in expected_inputs or chunk_id in seen:
            raise InferenceError("output_coverage_invalid", "output chunk identity is invalid")
        raw = payload.get("raw_response_utf8")
        if not isinstance(raw, str) or sha256_bytes(raw.encode("utf-8")) != payload.get(
            "response_sha256"
        ):
            raise InferenceError("output_metadata_mismatch", f"raw response mismatch: {chunk_id}")
        input_relpath, input_sha256 = expected_inputs[chunk_id]
        if payload.get("input_relpath") != input_relpath or payload.get(
            "input_sha256"
        ) != input_sha256:
            raise InferenceError("output_metadata_mismatch", f"input metadata mismatch: {chunk_id}")
        relpath = path.relative_to(output_dir).as_posix()
        members.append(
            {
                "chunk_id": chunk_id,
                "input_relpath": input_relpath,
                "input_sha256": input_sha256,
                "relpath": relpath,
                "sha256": sha256_file(path),
                "size": path.stat().st_size,
            }
        )
        seen.add(chunk_id)
    if list(seen) and seen != set(bundle["expected_chunk_ids"]):
        raise InferenceError("output_coverage_invalid", "output does not match frozen chunks")
    return sorted(members, key=lambda item: bundle["expected_chunk_ids"].index(item["chunk_id"]))


def _build_output_manifest(
    bundle: dict[str, Any],
    model: dict[str, Any],
    output_dir: Path,
    identity: dict[str, Any],
) -> dict[str, Any]:
    manifest = bundle["manifest"]
    members = _chunk_member_entries(output_dir, bundle)
    without_root = {
        "schema": OUTPUT_MANIFEST_SCHEMA,
        "phase": PHASE,
        "plan_run_id": manifest["run_id"],
        "run_id": identity["run_id"],
        "request_id": identity["request_id"],
        "pair_id": manifest.get("pair_id"),
        "candidate_id": manifest["candidate"]["id"],
        "candidate_repository": manifest["candidate"]["repository"],
        "candidate_revision": manifest["candidate"]["revision"],
        "selection_generation_id": manifest["selection"]["generation_id"],
        "selection_root_sha256": manifest["selection"]["root_sha256"],
        "bundle_sha256": bundle["bundle_sha256"],
        "runtime_manifest_sha256": identity["runtime_manifest_sha256"],
        "run_manifest_root_sha256": manifest["root_sha256"],
        "runner_sha256": runner_sha256(),
        "toolchain_lock_sha256": manifest["contracts"]["toolchain_lock"],
        "candidate": manifest["candidate"],
        "selection": manifest["selection"],
        "contracts": manifest["contracts"],
        "runtime": manifest["runtime"],
        "artifacts": {
            "model_snapshot": str(model["model_snapshot"]),
            "f16_gguf": {"path": str(model["f16_path"]), "sha256": model["f16_sha256"]},
            "q4_k_m_gguf": {"path": str(model["q4_path"]), "sha256": model["q4_sha256"]},
        },
        "chunk_count": EXPECTED_CHUNK_COUNT,
        "members": members,
        "created_at": _now(),
        "root_algorithm": "sha256(canonical-json(manifest-without-root_sha256))",
    }
    return {**without_root, "root_sha256": sha256_bytes(_canonical_payload(without_root))}


def _deterministic_zip(files: dict[str, bytes]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for relpath, content in sorted(files.items()):
            info = zipfile.ZipInfo(relpath, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, content)
    return output.getvalue()


def validate_output_bundle(
    raw: bytes,
    *,
    expected_identity: dict[str, Any] | None = None,
    expected_plan_run_id: str | None = None,
) -> dict[str, Any]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as error:
        raise InferenceError("output_bundle_invalid", "output bundle is not a ZIP") from error
    with archive:
        names = archive.namelist()
        if len(names) != len(set(names)) or names != sorted(names):
            raise InferenceError("output_bundle_invalid", "output bundle members are invalid")
        if "output-manifest.json" not in names:
            raise InferenceError("output_manifest_invalid", "output manifest is missing")
        members = {name: archive.read(name) for name in names}
        manifest_raw = members["output-manifest.json"]
        payload = _read_json_bytes(manifest_raw, field="output_manifest", canonical=True)
    if payload.get("schema") != OUTPUT_MANIFEST_SCHEMA or payload.get("phase") != PHASE:
        raise InferenceError("output_manifest_invalid", "output manifest schema is invalid")
    expected_root = _validate_sha256(payload.get("root_sha256"), "output root_sha256")
    without_root = {key: value for key, value in payload.items() if key != "root_sha256"}
    if sha256_bytes(_canonical_payload(without_root)) != expected_root:
        raise InferenceError("output_manifest_root_mismatch", "output manifest root is invalid")
    if expected_identity is not None:
        for key in (
            "plan_run_id",
            "run_id",
            "request_id",
            "runner_sha256",
            "bundle_sha256",
            "runtime_manifest_sha256",
            "toolchain_lock_sha256",
            "run_manifest_root_sha256",
        ):
            if payload.get(key) != expected_identity[key]:
                raise InferenceError("output_manifest_identity_mismatch", f"output mismatches {key}")
    if expected_plan_run_id is not None and payload.get("plan_run_id") != expected_plan_run_id:
        raise InferenceError("output_manifest_identity_mismatch", "plan_run_id mismatch")
    files = payload.get("members")
    if not isinstance(files, list) or len(files) != EXPECTED_CHUNK_COUNT:
        raise InferenceError("output_incomplete", "output manifest must declare 200 members")
    declared: set[str] = set()
    chunk_ids: list[str] = []
    for entry in files:
        if not isinstance(entry, dict) or not {
            "chunk_id",
            "input_relpath",
            "input_sha256",
            "relpath",
            "sha256",
            "size",
        }.issubset(entry):
            raise InferenceError("output_manifest_invalid", "output file entry is invalid")
        relpath = _safe_relpath(entry["relpath"], "output relpath")
        if relpath in declared:
            raise InferenceError("output_manifest_invalid", "duplicate output member")
        declared.add(relpath)
        chunk_id = _validate_identifier(entry["chunk_id"], "output chunk_id")
        if chunk_id in chunk_ids or relpath not in members:
            raise InferenceError("output_manifest_invalid", "duplicate or missing output member")
        content = members[relpath]
        if sha256_bytes(content) != _validate_sha256(entry["sha256"], "output member hash"):
            raise InferenceError("output_member_hash_mismatch", f"output hash mismatch: {relpath}")
        if len(content) != entry["size"]:
            raise InferenceError("output_member_size_mismatch", f"output size mismatch: {relpath}")
        member_payload = _read_json_bytes(content, field=relpath, canonical=True)
        if member_payload.get("chunk_id") != chunk_id:
            raise InferenceError("output_metadata_mismatch", f"chunk metadata mismatch: {chunk_id}")
        chunk_ids.append(chunk_id)
    if set(names) != declared | {"output-manifest.json"}:
        raise InferenceError("output_closed_world_mismatch", "output generation is not closed-world")
    return payload


def validate_output_generation(
    manifest_path: Path,
    *,
    expected_identity: dict[str, Any] | None = None,
    verify_model_artifacts: bool = True,
) -> dict[str, Any]:
    del verify_model_artifacts
    bundle_path = manifest_path.with_name("output-bundle.zip")
    payload = validate_output_bundle(bundle_path.read_bytes(), expected_identity=expected_identity)
    if manifest_path.read_bytes() != _canonical_json(payload):
        raise InferenceError("output_manifest_mismatch", "standalone output manifest mismatch")
    return payload


def _validate_phase_receipt(
    payload: dict[str, Any], identity: dict[str, Any], *, verify_output: bool = True
) -> str:
    _assert_identity(payload, identity)
    state = payload.get("state")
    if payload.get("schema") != PHASE_RECEIPT_SCHEMA or state not in {"succeeded", "failed"}:
        raise InferenceError("phase_receipt_invalid", "phase receipt is invalid")
    if not isinstance(payload.get("started_at"), str) or not isinstance(payload.get("finished_at"), str):
        raise InferenceError("phase_receipt_invalid", "phase receipt timestamps are missing")
    if not isinstance(payload.get("command_records"), list):
        raise InferenceError("phase_receipt_invalid", "phase command records are invalid")
    if payload.get("exit_code") != (0 if state == "succeeded" else 1):
        raise InferenceError("phase_receipt_invalid", "phase exit code is invalid")
    if state == "failed":
        if not isinstance(payload.get("error"), str) or not payload["error"]:
            raise InferenceError("phase_receipt_invalid", "failed receipt has no error")
        if any(
            payload.get(key) is not None
            for key in (
                "output_manifest_path",
                "output_manifest_sha256",
                "output_bundle_path",
                "output_bundle_sha256",
                "output_root_sha256",
            )
        ):
            raise InferenceError("phase_receipt_invalid", "failed receipt binds an output manifest")
    else:
        if payload.get("error") is not None:
            raise InferenceError("phase_receipt_invalid", "successful receipt contains an error")
        expected_path = _output_manifest_path(Path(identity["task_dir"]), identity["run_id"])
        if payload.get("output_manifest_path") != str(expected_path):
            raise InferenceError("phase_receipt_invalid", "output manifest path mismatch")
        digest = _validate_sha256(payload.get("output_manifest_sha256"), "output manifest hash")
        if sha256_file(expected_path) != digest:
            raise InferenceError("phase_receipt_invalid", "output manifest hash mismatch")
        expected_bundle = _output_bundle_path(Path(identity["task_dir"]), identity["run_id"])
        if payload.get("output_bundle_path") != str(expected_bundle):
            raise InferenceError("phase_receipt_invalid", "output bundle path mismatch")
        bundle_digest = _validate_sha256(payload.get("output_bundle_sha256"), "output bundle hash")
        if sha256_file(expected_bundle) != bundle_digest:
            raise InferenceError("phase_receipt_invalid", "output bundle hash mismatch")
        if verify_output:
            output = validate_output_generation(expected_path, expected_identity=identity)
            if payload.get("output_root_sha256") != output["root_sha256"]:
                raise InferenceError("phase_receipt_invalid", "output root mismatch")
    return str(state)


def _write_terminal(
    state: str,
    identity: dict[str, Any],
    *,
    started_at: str,
    command_records: list[dict[str, Any]],
    output_manifest_path: Path | None = None,
    output_manifest_sha256: str | None = None,
    output_bundle_path: Path | None = None,
    output_bundle_sha256: str | None = None,
    output_root_sha256: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    path = _phase_receipt_path(Path(identity["task_dir"]))
    if path.exists():
        existing = _read_json(path, field="phase_receipt", canonical=True)
        _validate_phase_receipt(existing, identity)
        return existing
    payload = _phase_payload(
        state,
        identity,
        started_at=started_at,
        command_records=command_records,
        output_manifest_path=output_manifest_path,
        output_manifest_sha256=output_manifest_sha256,
        output_bundle_path=output_bundle_path,
        output_bundle_sha256=output_bundle_sha256,
        output_root_sha256=output_root_sha256,
        error=error,
    )
    _write_nonreplace_json(path, payload)
    return payload


def run_worker(
    *,
    workspace: Path,
    task_dir: Path,
    run_id: str,
    request_id: str,
    bundle_path: Path,
    expected_bundle_sha256: str,
    runtime_manifest: Path,
    expected_runtime_manifest_sha256: str,
    expected_toolchain_lock_sha256: str,
    expected_plan_run_id: str,
    expected_run_manifest_root_sha256: str,
    expected_runner_sha256: str,
) -> dict[str, Any]:
    """Execute real snapshot/convert/quantize/server inference and publish terminal evidence."""

    _require_linux()
    _, task = _validate_workspace_and_task(workspace, task_dir)
    task.mkdir(parents=True, exist_ok=True)
    run_id = _validate_identifier(run_id, "run_id")
    request_id = _validate_identifier(request_id, "request_id")
    plan_run_id = _validate_identifier(expected_plan_run_id, "expected_plan_run_id")
    bundle_sha256 = _validate_sha256(expected_bundle_sha256, "expected_bundle_sha256")
    runtime_sha256 = _validate_sha256(
        expected_runtime_manifest_sha256, "expected_runtime_manifest_sha256"
    )
    toolchain_sha256 = _validate_sha256(
        expected_toolchain_lock_sha256, "expected_toolchain_lock_sha256"
    )
    manifest_root = _validate_sha256(
        expected_run_manifest_root_sha256, "expected_run_manifest_root_sha256"
    )
    expected_runner = _validate_sha256(expected_runner_sha256, "expected_runner_sha256")
    if runner_sha256() != expected_runner:
        raise InferenceError("runner_hash_mismatch", "runner hash mismatch")
    identity = _identity(
        task_dir=task,
        plan_run_id=plan_run_id,
        run_id=run_id,
        request_id=request_id,
        bundle_sha256=bundle_sha256,
        runtime_manifest_sha256=runtime_sha256,
        toolchain_lock_sha256=toolchain_sha256,
        run_manifest_root_sha256=manifest_root,
    )
    started_at = _now()
    command_records: list[dict[str, Any]] = []
    lock = None
    partial: Path | None = None
    try:
        existing_path = _phase_receipt_path(task)
        if existing_path.exists():
            existing = _read_json(existing_path, field="phase_receipt", canonical=True)
            _validate_phase_receipt(existing, identity)
            return existing
        bundle = validate_inference_bundle(
            bundle_path,
            expected_bundle_sha256=bundle_sha256,
        )
        if bundle["manifest"]["run_id"] != plan_run_id:
            raise InferenceError("bundle_identity_mismatch", "bundle plan_run_id mismatch")
        if bundle["toolchain_lock_sha256"] != toolchain_sha256:
            raise InferenceError("toolchain_hash_mismatch", "bundle toolchain hash mismatch")
        if bundle["manifest"]["root_sha256"] != manifest_root:
            raise InferenceError("run_manifest_root_mismatch", "bundle manifest root mismatch")
        runtime_path = _ensure_within(
            runtime_manifest, task, field="runtime_manifest"
        )
        _validate_runtime_manifest(
            runtime_path,
            expected_sha256=runtime_sha256,
            toolchain_lock_sha256=toolchain_sha256,
        )
        lock = _acquire_instance_lock()
        _write_status(task, _status_payload("running", identity))
        final_manifest = _output_manifest_path(task, run_id)
        final_bundle = _output_bundle_path(task, run_id)
        if final_manifest.is_file() and final_bundle.is_file():
            recovered = validate_output_generation(final_manifest, expected_identity=identity)
            receipt = _write_terminal(
                "succeeded",
                identity,
                started_at=started_at,
                command_records=command_records,
                output_manifest_path=final_manifest,
                output_manifest_sha256=sha256_file(final_manifest),
                output_bundle_path=final_bundle,
                output_bundle_sha256=sha256_file(final_bundle),
                output_root_sha256=recovered["root_sha256"],
            )
            _write_status(task, _status_payload("succeeded", identity))
            return receipt
        model = _prepare_q4_model(bundle["manifest"], task, command_records)
        work_parent = task / "work" / "base-inference"
        work_parent.mkdir(parents=True, exist_ok=True)
        partial = work_parent / f".p-{uuid.uuid4().hex}"
        partial.mkdir()
        _infer_chunks(bundle, model, partial, command_records, identity)
        output_manifest = _build_output_manifest(bundle, model, partial, identity)
        manifest_bytes = _canonical_json(output_manifest)
        bundle_files = {
            path.relative_to(partial).as_posix(): path.read_bytes()
            for path in (partial / "chunks").glob("*.json")
        }
        bundle_files["output-manifest.json"] = manifest_bytes
        output_bundle = _deterministic_zip(bundle_files)
        validate_output_bundle(
            output_bundle,
            expected_identity=identity,
            expected_plan_run_id=bundle["manifest"]["run_id"],
        )
        if final_manifest.exists() or final_bundle.exists():
            raise InferenceError("output_exists", "nonreplace output already exists")
        output_manifest_sha256 = _write_nonreplace_bytes(final_manifest, manifest_bytes)
        output_bundle_sha256 = _write_nonreplace_bytes(final_bundle, output_bundle)
        receipt = _write_terminal(
            "succeeded",
            identity,
            started_at=started_at,
            command_records=command_records,
            output_manifest_path=final_manifest,
            output_manifest_sha256=output_manifest_sha256,
            output_bundle_path=final_bundle,
            output_bundle_sha256=output_bundle_sha256,
            output_root_sha256=output_manifest["root_sha256"],
        )
        _write_status(task, _status_payload("succeeded", identity))
        return receipt
    except Exception as error:  # noqa: BLE001 - every worker exit needs a terminal receipt.
        safe = _safe_error(error)
        receipt = _write_terminal(
            "failed",
            identity,
            started_at=started_at,
            command_records=command_records,
            error=safe,
        )
        _write_status(task, _status_payload("failed", identity, safe))
        return receipt
    finally:
        if partial is not None and partial.exists():
            shutil.rmtree(partial, ignore_errors=True)
        if lock is not None:
            _release_instance_lock(lock)


worker_inference = run_worker


def submit_inference(
    *,
    workspace: Path,
    task_dir: Path,
    run_id: str,
    request_id: str,
    bundle_path: Path,
    expected_bundle_sha256: str,
    runtime_manifest: Path,
    expected_runtime_manifest_sha256: str,
    expected_runner_sha256: str,
    expected_toolchain_lock_sha256: str,
    submission_receipt: Path,
) -> dict[str, Any]:
    """Strictly validate and idempotently start the fixed worker in one tmux session."""

    _require_linux()
    _, task = _validate_workspace_and_task(workspace, task_dir)
    task.mkdir(parents=True, exist_ok=True)
    run_id = _validate_identifier(run_id, "run_id")
    request_id = _validate_identifier(request_id, "request_id")
    expected_runner = _validate_sha256(expected_runner_sha256, "expected_runner_sha256")
    if runner_sha256() != expected_runner:
        raise InferenceError("runner_hash_mismatch", "runner hash mismatch")
    bundle = _ensure_within(bundle_path, task / "inputs", field="bundle_path")
    validated = validate_inference_bundle(
        bundle,
        expected_bundle_sha256=expected_bundle_sha256,
    )
    toolchain_sha256 = _validate_sha256(
        expected_toolchain_lock_sha256, "expected_toolchain_lock_sha256"
    )
    if validated["toolchain_lock_sha256"] != toolchain_sha256:
        raise InferenceError("toolchain_hash_mismatch", "bundle toolchain hash mismatch")
    runtime_path = _ensure_within(runtime_manifest, task, field="runtime_manifest")
    runtime_sha256 = _validate_sha256(
        expected_runtime_manifest_sha256, "expected_runtime_manifest_sha256"
    )
    _validate_runtime_manifest(
        runtime_path,
        expected_sha256=runtime_sha256,
        toolchain_lock_sha256=toolchain_sha256,
    )
    identity = _identity(
        task_dir=task,
        plan_run_id=validated["manifest"]["run_id"],
        run_id=run_id,
        request_id=request_id,
        bundle_sha256=validated["bundle_sha256"],
        runtime_manifest_sha256=runtime_sha256,
        toolchain_lock_sha256=toolchain_sha256,
        run_manifest_root_sha256=validated["manifest"]["root_sha256"],
    )
    receipt_path = _ensure_within(
        submission_receipt, task / "receipts", field="submission_receipt", allow_missing=True
    )
    session = identity["tmux_session"]
    worker_command = [
        "python3",
        str(runner_path()),
        "worker",
        "--workspace",
        str(REMOTE_ROOT),
        "--task-dir",
        str(task),
        "--run-id",
        run_id,
        "--request-id",
        request_id,
        "--bundle",
        str(bundle),
        "--expected-bundle-sha256",
        validated["bundle_sha256"],
        "--runtime-manifest",
        str(runtime_path),
        "--expected-runtime-manifest-sha256",
        runtime_sha256,
        "--expected-toolchain-lock-sha256",
        validated["toolchain_lock_sha256"],
        "--expected-plan-run-id",
        validated["manifest"]["run_id"],
        "--expected-run-manifest-root-sha256",
        validated["manifest"]["root_sha256"],
        "--expected-runner-sha256",
        expected_runner,
    ]
    with _submission_lock(task):
        terminal_path = _phase_receipt_path(task)
        if receipt_path.exists():
            existing = _read_json(receipt_path, field="submission_receipt", canonical=True)
            if existing.get("schema") != SUBMISSION_SCHEMA or existing.get("state") not in {
                "submitted",
                "running",
            }:
                raise InferenceError("submission_receipt_invalid", "submission receipt is invalid")
            _assert_identity(existing, identity)
            if terminal_path.exists():
                terminal = _read_json(terminal_path, field="phase_receipt", canonical=True)
                _validate_phase_receipt(terminal, identity)
                return existing
            tmux = _tmux_active(session)
            if not tmux["active"]:
                _require_command(
                    ["tmux", "new-session", "-d", "-s", session, shlex.join(worker_command)],
                    timeout=120,
                )
            _write_status(
                task,
                _status_payload("running", identity),
            )
            return existing
        if terminal_path.exists():
            terminal = _read_json(terminal_path, field="phase_receipt", canonical=True)
            _validate_phase_receipt(terminal, identity)
            payload = _submission_payload("running", identity)
            _write_nonreplace_json(receipt_path, payload)
            return payload
        if not _tmux_active(session)["active"]:
            _require_command(
                ["tmux", "new-session", "-d", "-s", session, shlex.join(worker_command)],
                timeout=120,
            )
        payload = _submission_payload("submitted", identity)
        _write_status(task, _status_payload("running", identity))
        _write_nonreplace_json(receipt_path, payload)
        return payload


def reconcile_inference(
    *,
    task_dir: Path,
    run_id: str,
    request_id: str,
    expected_bundle_sha256: str | None = None,
    expected_runtime_manifest_sha256: str | None = None,
    expected_runner_sha256: str | None = None,
    expected_toolchain_lock_sha256: str | None = None,
    expected_plan_run_id: str | None = None,
    expected_run_manifest_root_sha256: str | None = None,
) -> dict[str, Any]:
    """Project immutable terminal evidence or a conservative remote_unknown state."""

    _require_linux()
    remote_root = REMOTE_ROOT.expanduser().resolve()
    task = _ensure_within(task_dir, remote_root, field="task_dir", allow_missing=True)
    try:
        task.relative_to((remote_root / "jobs").resolve())
    except ValueError as error:
        raise InferenceError("task_dir_invalid", "task_dir must be under REMOTE_ROOT/jobs") from error
    run_id = _validate_identifier(run_id, "run_id")
    request_id = _validate_identifier(request_id, "request_id")
    submission_files = sorted((task / "receipts").glob("submission*.json"))
    if not submission_files:
        default = task / "receipts" / "submission.json"
        if default.is_file():
            submission_files = [default]
    if len(submission_files) != 1:
        raise InferenceError("submission_receipt_missing", "exactly one submission receipt is required")
    submission = _read_json(submission_files[0], field="submission_receipt", canonical=True)
    if submission.get("schema") != SUBMISSION_SCHEMA:
        raise InferenceError("submission_receipt_invalid", "submission receipt schema is invalid")
    identity = {
        key: submission.get(key)
        for key in (
            "phase",
            "task_dir",
            "plan_run_id",
            "run_id",
            "request_id",
            "runner_sha256",
            "bundle_sha256",
            "runtime_manifest_sha256",
            "toolchain_lock_sha256",
            "run_manifest_root_sha256",
            "tmux_session",
        )
    }
    if identity["run_id"] != run_id or identity["request_id"] != request_id:
        raise InferenceError("receipt_identity_mismatch", "submission identity mismatch")
    trusted = {
        "bundle_sha256": expected_bundle_sha256,
        "runtime_manifest_sha256": expected_runtime_manifest_sha256,
        "runner_sha256": expected_runner_sha256,
        "toolchain_lock_sha256": expected_toolchain_lock_sha256,
    }
    for key, value in trusted.items():
        if value is not None and identity[key] != _validate_sha256(value, key):
            raise InferenceError("receipt_identity_mismatch", f"submission mismatches {key}")
    if expected_plan_run_id is not None and identity["plan_run_id"] != _validate_identifier(
        expected_plan_run_id, "expected_plan_run_id"
    ):
        raise InferenceError("receipt_identity_mismatch", "submission mismatches plan_run_id")
    if expected_run_manifest_root_sha256 is not None and identity[
        "run_manifest_root_sha256"
    ] != _validate_sha256(
        expected_run_manifest_root_sha256, "expected_run_manifest_root_sha256"
    ):
        raise InferenceError(
            "receipt_identity_mismatch", "submission mismatches run_manifest_root_sha256"
        )
    expected = _identity(
        task_dir=task,
        plan_run_id=_validate_identifier(identity["plan_run_id"], "plan_run_id"),
        run_id=run_id,
        request_id=request_id,
        bundle_sha256=_validate_sha256(identity["bundle_sha256"], "bundle_sha256"),
        runtime_manifest_sha256=_validate_sha256(
            identity["runtime_manifest_sha256"], "runtime_manifest_sha256"
        ),
        toolchain_lock_sha256=_validate_sha256(
            identity["toolchain_lock_sha256"], "toolchain_lock_sha256"
        ),
        run_manifest_root_sha256=_validate_sha256(
            identity["run_manifest_root_sha256"], "run_manifest_root_sha256"
        ),
    )
    _assert_identity(submission, expected)
    status_path = _status_path(task)
    phase_path = _phase_receipt_path(task)
    status = _read_json(status_path, field="status", canonical=True) if status_path.is_file() else None
    if status is not None:
        if status.get("schema") != STATUS_SCHEMA:
            raise InferenceError("status_invalid", "status schema is invalid")
        _assert_identity(status, expected)
    phase_receipt = (
        _read_json(phase_path, field="phase_receipt", canonical=True) if phase_path.is_file() else None
    )
    tmux = _tmux_active(expected["tmux_session"])
    if phase_receipt is not None:
        state = _validate_phase_receipt(phase_receipt, expected)
    elif tmux["active"]:
        state = "running"
    else:
        state = "remote_unknown"
    completed = 0
    if status is not None and isinstance(status.get("completed_chunks"), int):
        completed = max(0, min(EXPECTED_CHUNK_COUNT, status["completed_chunks"]))
    if state == "succeeded":
        completed = EXPECTED_CHUNK_COUNT
    return {
        "schema": RECONCILE_SCHEMA,
        "phase": PHASE,
        "state": state,
        "run_id": run_id,
        "request_id": request_id,
        "completed_chunks": completed,
        "status": status,
        "phase_receipt": phase_receipt,
        "tmux": tmux,
    }


def _arguments() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="MF-0 fixed base inference Linux runner")
    actions = parser.add_subparsers(dest="action", required=True)
    submit = actions.add_parser("submit")
    worker = actions.add_parser("worker")
    reconcile = actions.add_parser("reconcile")
    for action in (submit, worker):
        action.add_argument("--workspace", type=Path, default=REMOTE_ROOT)
        action.add_argument("--task-dir", required=True, type=Path)
        action.add_argument("--run-id", required=True)
        action.add_argument("--request-id", required=True)
        action.add_argument("--bundle", required=True, type=Path)
        action.add_argument("--expected-bundle-sha256", required=True)
        action.add_argument("--runtime-manifest", required=True, type=Path)
        action.add_argument("--expected-runtime-manifest-sha256", required=True)
        action.add_argument("--expected-runner-sha256", required=True)
        action.add_argument("--expected-toolchain-lock-sha256", required=True)
    submit.add_argument("--submission-receipt", required=True, type=Path)
    worker.add_argument("--expected-run-manifest-root-sha256", required=True)
    worker.add_argument("--expected-plan-run-id", required=True)
    reconcile.add_argument("--task-dir", required=True, type=Path)
    reconcile.add_argument("--run-id", required=True)
    reconcile.add_argument("--request-id", required=True)
    reconcile.add_argument("--expected-bundle-sha256", required=True)
    reconcile.add_argument("--expected-runtime-manifest-sha256", required=True)
    reconcile.add_argument("--expected-runner-sha256", required=True)
    reconcile.add_argument("--expected-toolchain-lock-sha256", required=True)
    reconcile.add_argument("--expected-plan-run-id", required=True)
    reconcile.add_argument("--expected-run-manifest-root-sha256", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _arguments().parse_args(argv)
    try:
        if arguments.action == "submit":
            payload = submit_inference(
                workspace=arguments.workspace,
                task_dir=arguments.task_dir,
                run_id=arguments.run_id,
                request_id=arguments.request_id,
                bundle_path=arguments.bundle,
                expected_bundle_sha256=arguments.expected_bundle_sha256,
                runtime_manifest=arguments.runtime_manifest,
                expected_runtime_manifest_sha256=arguments.expected_runtime_manifest_sha256,
                expected_runner_sha256=arguments.expected_runner_sha256,
                expected_toolchain_lock_sha256=arguments.expected_toolchain_lock_sha256,
                submission_receipt=arguments.submission_receipt,
            )
            _print_json(payload)
            return 0
        if arguments.action == "worker":
            payload = run_worker(
                workspace=arguments.workspace,
                task_dir=arguments.task_dir,
                run_id=arguments.run_id,
                request_id=arguments.request_id,
                bundle_path=arguments.bundle,
                expected_bundle_sha256=arguments.expected_bundle_sha256,
                runtime_manifest=arguments.runtime_manifest,
                expected_runtime_manifest_sha256=arguments.expected_runtime_manifest_sha256,
                expected_toolchain_lock_sha256=arguments.expected_toolchain_lock_sha256,
                expected_plan_run_id=arguments.expected_plan_run_id,
                expected_run_manifest_root_sha256=arguments.expected_run_manifest_root_sha256,
                expected_runner_sha256=arguments.expected_runner_sha256,
            )
            _print_json(payload)
            return 0 if payload.get("state") == "succeeded" else 2
        payload = reconcile_inference(
            task_dir=arguments.task_dir,
            run_id=arguments.run_id,
            request_id=arguments.request_id,
            expected_bundle_sha256=arguments.expected_bundle_sha256,
            expected_runtime_manifest_sha256=arguments.expected_runtime_manifest_sha256,
            expected_runner_sha256=arguments.expected_runner_sha256,
            expected_toolchain_lock_sha256=arguments.expected_toolchain_lock_sha256,
            expected_plan_run_id=arguments.expected_plan_run_id,
            expected_run_manifest_root_sha256=arguments.expected_run_manifest_root_sha256,
        )
        _print_json(payload)
        return 0
    except InferenceError as error:
        _print_json(
            {"schema": "nmf-runner-error/v1", "error_code": error.code, "error": str(error)}
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
