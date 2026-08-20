from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import platform
import re
import shlex
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - production runner is Linux-only.
    fcntl = None


REMOTE_ROOT = Path("/root/autodl-tmp/novel-model-factory-v1")
PLAN_SCHEMA = "model-factory-mf0-qlora-phase-plan/v1"
TRAINING_DATASET_SCHEMA = "training-dataset-manifest/v1"
RESUME_FINGERPRINT_SCHEMA = "model-factory-mf0-resume-fingerprint/v1"
SUBMISSION_SCHEMA = "model-factory-autodl-submission/v1"
PHASE_RECEIPT_SCHEMA = "nmf-phase-receipt/v1"
STATUS_SCHEMA = "nmf-remote-status/v1"
RECONCILE_SCHEMA = "model-factory-mf0-qlora-reconcile/v1"
TRAINING_EVENT_SCHEMA = "nmf-training-event/v1"
PHASES = (
    "acquire_base_model",
    "prepare_base_gguf",
    "train_qlora",
    "merge_lora",
    "convert_gguf",
    "quantize_gguf",
    "gguf_smoke",
)
INTERRUPT_RETURN_CODES = {-2, -15, 130, 143}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
REVISION_RE = re.compile(r"^[0-9a-f]{40}$")
REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class RuntimeErrorContract(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _canonical_bytes(value: Any, *, newline: bool = False) -> bytes:
    raw = json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return raw + (b"\n" if newline else b"")


def _print_json(value: dict[str, Any]) -> None:
    sys.stdout.buffer.write(_canonical_bytes(value, newline=True))
    sys.stdout.buffer.flush()


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _validate_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise RuntimeErrorContract("plan_invalid", f"{field} is invalid")
    return value


def _validate_sha(value: Any, field: str) -> str:
    if not isinstance(value, str) or not SHA256_RE.fullmatch(value.lower()):
        raise RuntimeErrorContract("plan_invalid", f"{field} must be a SHA-256")
    return value.lower()


def _safe_relpath(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise RuntimeErrorContract("plan_invalid", f"{field} must be a safe relative path")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or path.as_posix() != value:
        raise RuntimeErrorContract("plan_invalid", f"{field} must be a safe relative path")
    if value.endswith("/") or path.parts[0].endswith(":"):
        raise RuntimeErrorContract("plan_invalid", f"{field} must be a safe relative path")
    return value


def _within(path: Path, root: Path, field: str, *, missing: bool = False) -> Path:
    try:
        resolved_root = root.expanduser().resolve(strict=not missing)
        resolved = path.expanduser().resolve(strict=not missing)
        resolved.relative_to(resolved_root)
    except (OSError, ValueError) as error:
        raise RuntimeErrorContract("path_outside_workspace", f"{field} escapes workspace") from error
    return resolved


def _read_json(path: Path, field: str) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeErrorContract("json_invalid", f"{field} is not valid UTF-8 JSON") from error
    if not isinstance(value, dict):
        raise RuntimeErrorContract("json_invalid", f"{field} must be a JSON object")
    return value


def _write_atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.partial")
    raw = _canonical_bytes(value, newline=True)
    with temporary.open("xb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _write_nonreplace_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = _canonical_bytes(value, newline=True)
    try:
        with path.open("xb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError:
        if path.read_bytes() != raw:
            raise RuntimeErrorContract("receipt_conflict", f"{path.name} already differs")


def _require_linux() -> None:
    if platform.system() != "Linux" or fcntl is None:
        raise RuntimeErrorContract("linux_required", "QLoRA remote runner only runs on Linux")


def _runner_sha() -> str:
    return _sha256_file(Path(__file__).resolve())


def _validate_plan(value: dict[str, Any]) -> dict[str, Any]:
    if value.get("schema") != PLAN_SCHEMA:
        raise RuntimeErrorContract("plan_invalid", "phase plan schema is invalid")
    required = {
        "schema",
        "request_id",
        "run_id",
        "experiment_id",
        "phase",
        "attempt_no",
        "execution_mode",
        "resume_fingerprint_sha256",
        "dataset",
        "training_spec",
        "base_model",
        "toolchain",
        "paths",
        "runtime",
        "root_sha256",
    }
    if set(value) != required:
        raise RuntimeErrorContract("plan_invalid", "phase plan fields are incomplete or unknown")
    for field in ("request_id", "run_id", "experiment_id"):
        _validate_id(value[field], field)
    if value["phase"] not in PHASES:
        raise RuntimeErrorContract("plan_invalid", "phase is unsupported")
    if not isinstance(value["attempt_no"], int) or isinstance(value["attempt_no"], bool):
        raise RuntimeErrorContract("plan_invalid", "attempt_no must be a positive integer")
    if value["attempt_no"] < 1:
        raise RuntimeErrorContract("plan_invalid", "attempt_no must be a positive integer")
    if value["execution_mode"] not in {"stepwise", "automatic"}:
        raise RuntimeErrorContract("plan_invalid", "execution_mode is invalid")
    _validate_sha(value["resume_fingerprint_sha256"], "resume_fingerprint_sha256")

    dataset = value["dataset"]
    if not isinstance(dataset, dict) or set(dataset) != {
        "schema",
        "id",
        "root_sha256",
        "manifest_sha256",
        "split_root_sha256",
        "manifest_relpath",
        "engine_jsonl_relpath",
        "engine_jsonl_sha256",
        "validation_jsonl_relpath",
        "validation_jsonl_sha256",
        "dataset_info_relpath",
        "dataset_info_sha256",
    }:
        raise RuntimeErrorContract("plan_invalid", "dataset identity is invalid")
    if dataset["schema"] != TRAINING_DATASET_SCHEMA:
        raise RuntimeErrorContract("plan_invalid", "dataset schema is invalid")
    _validate_id(dataset["id"], "dataset.id")
    for field in (
        "root_sha256", "manifest_sha256", "split_root_sha256", "engine_jsonl_sha256",
        "validation_jsonl_sha256", "dataset_info_sha256",
    ):
        _validate_sha(dataset[field], f"dataset.{field}")
    for field in (
        "manifest_relpath", "engine_jsonl_relpath", "validation_jsonl_relpath",
        "dataset_info_relpath",
    ):
        _safe_relpath(dataset[field], f"dataset.{field}")

    spec = value["training_spec"]
    if not isinstance(spec, dict) or set(spec) != {
        "id", "config_sha256", "yaml_sha256", "yaml_relpath"
    }:
        raise RuntimeErrorContract("plan_invalid", "training_spec identity is invalid")
    _validate_id(spec["id"], "training_spec.id")
    _validate_sha(spec["config_sha256"], "training_spec.config_sha256")
    _validate_sha(spec["yaml_sha256"], "training_spec.yaml_sha256")
    _safe_relpath(spec["yaml_relpath"], "training_spec.yaml_relpath")

    base = value["base_model"]
    if not isinstance(base, dict) or set(base) != {"repository", "revision", "local_relpath"}:
        raise RuntimeErrorContract("plan_invalid", "base_model identity is invalid")
    if not isinstance(base["repository"], str) or not REPOSITORY_RE.fullmatch(base["repository"]):
        raise RuntimeErrorContract("plan_invalid", "base_model.repository is invalid")
    if not isinstance(base["revision"], str) or not REVISION_RE.fullmatch(base["revision"].lower()):
        raise RuntimeErrorContract("plan_invalid", "base_model.revision must be a commit")
    _safe_relpath(base["local_relpath"], "base_model.local_relpath")

    toolchain = value["toolchain"]
    if not isinstance(toolchain, dict) or set(toolchain) != {
        "toolchain_lock_sha256",
        "llamafactory_revision",
        "llama_cpp_revision",
    }:
        raise RuntimeErrorContract("plan_invalid", "toolchain identity is invalid")
    _validate_sha(toolchain["toolchain_lock_sha256"], "toolchain.toolchain_lock_sha256")
    for field in ("llamafactory_revision", "llama_cpp_revision"):
        if not isinstance(toolchain[field], str) or not REVISION_RE.fullmatch(toolchain[field].lower()):
            raise RuntimeErrorContract("plan_invalid", f"toolchain.{field} must be a commit")

    paths = value["paths"]
    allowed_paths = {
        "checkpoint_root",
        "adapter_output",
        "merged_output",
        "base_gguf",
        "base_quantized_gguf",
        "merged_gguf",
        "quantized_gguf",
        "smoke_output",
    }
    if not isinstance(paths, dict) or set(paths) != allowed_paths:
        raise RuntimeErrorContract("plan_invalid", "paths are incomplete or unknown")
    for field, relpath in paths.items():
        _safe_relpath(relpath, f"paths.{field}")

    runtime = value["runtime"]
    if not isinstance(runtime, dict) or set(runtime) != {
        "seed",
        "world_size",
        "distributed_mode",
        "gguf_outtype",
        "quantization",
        "smoke_prompt",
        "smoke_tokens",
        "resume_checkpoint_relpath",
        "resume_checkpoint_manifest_root_sha256",
        "distributed_config_sha256",
    }:
        raise RuntimeErrorContract("plan_invalid", "runtime fields are incomplete or unknown")
    if not isinstance(runtime["seed"], int) or isinstance(runtime["seed"], bool):
        raise RuntimeErrorContract("plan_invalid", "runtime.seed must be an integer")
    if not isinstance(runtime["world_size"], int) or isinstance(runtime["world_size"], bool):
        raise RuntimeErrorContract("plan_invalid", "runtime.world_size must be an integer")
    if runtime["world_size"] < 1:
        raise RuntimeErrorContract("plan_invalid", "runtime.world_size must be positive")
    if runtime["distributed_mode"] not in {"none", "deepspeed", "fsdp"}:
        raise RuntimeErrorContract("plan_invalid", "runtime.distributed_mode is invalid")
    distributed_hash = runtime["distributed_config_sha256"]
    if runtime["distributed_mode"] == "none":
        if distributed_hash is not None:
            raise RuntimeErrorContract("plan_invalid", "non-distributed run cannot bind a config")
    else:
        _validate_sha(distributed_hash, "runtime.distributed_config_sha256")
    if runtime["gguf_outtype"] not in {"f16", "bf16"}:
        raise RuntimeErrorContract("plan_invalid", "runtime.gguf_outtype is invalid")
    if runtime["quantization"] != "Q4_K_M":
        raise RuntimeErrorContract("plan_invalid", "only Q4_K_M is supported")
    if not isinstance(runtime["smoke_prompt"], str) or not runtime["smoke_prompt"].strip():
        raise RuntimeErrorContract("plan_invalid", "runtime.smoke_prompt is invalid")
    if (
        not isinstance(runtime["smoke_tokens"], int)
        or isinstance(runtime["smoke_tokens"], bool)
        or not 1 <= runtime["smoke_tokens"] <= 256
    ):
        raise RuntimeErrorContract("plan_invalid", "runtime.smoke_tokens is invalid")
    resume = runtime["resume_checkpoint_relpath"]
    resume_manifest_root = runtime["resume_checkpoint_manifest_root_sha256"]
    if resume is not None:
        _safe_relpath(resume, "runtime.resume_checkpoint_relpath")
        if value["phase"] != "train_qlora":
            raise RuntimeErrorContract("plan_invalid", "resume checkpoint is only valid for training")
        _validate_sha(
            resume_manifest_root,
            "runtime.resume_checkpoint_manifest_root_sha256",
        )
    elif resume_manifest_root is not None:
        raise RuntimeErrorContract(
            "plan_invalid", "checkpoint manifest root requires a resume checkpoint"
        )

    expected = _validate_sha(value["root_sha256"], "root_sha256")
    without_root = {key: item for key, item in value.items() if key != "root_sha256"}
    if _sha256_bytes(_canonical_bytes(without_root)) != expected:
        raise RuntimeErrorContract("plan_root_mismatch", "phase plan root hash is invalid")
    if _resume_fingerprint(value) != value["resume_fingerprint_sha256"]:
        raise RuntimeErrorContract("resume_fingerprint_mismatch", "resume fingerprint is invalid")
    return value


def _resume_fingerprint(value: dict[str, Any]) -> str:
    payload = {
        "schema": RESUME_FINGERPRINT_SCHEMA,
        "dataset_schema": value["dataset"]["schema"],
        "dataset_root_sha256": value["dataset"]["root_sha256"],
        "split_root_sha256": value["dataset"]["split_root_sha256"],
        "training_config_sha256": value["training_spec"]["config_sha256"],
        "base_revision": value["base_model"]["revision"],
        "llamafactory_revision": value["toolchain"]["llamafactory_revision"],
        "toolchain_lock_sha256": value["toolchain"]["toolchain_lock_sha256"],
        "seed": value["runtime"]["seed"],
        "world_size": value["runtime"]["world_size"],
        "distributed_mode": value["runtime"]["distributed_mode"],
        "distributed_config_sha256": value["runtime"]["distributed_config_sha256"],
        "resume_checkpoint_manifest_root_sha256": value["runtime"][
            "resume_checkpoint_manifest_root_sha256"
        ],
    }
    return _sha256_bytes(_canonical_bytes(payload))


def load_plan(path: Path, expected_sha256: str | None = None) -> dict[str, Any]:
    if expected_sha256 is not None and _sha256_file(path) != _validate_sha(
        expected_sha256, "expected_plan_sha256"
    ):
        raise RuntimeErrorContract("plan_hash_mismatch", "phase plan file hash mismatch")
    return _validate_plan(_read_json(path, "phase plan"))


def _verify_staged_inputs(workspace: Path, plan: dict[str, Any]) -> None:
    dataset = plan["dataset"]
    manifest_path = _resolve(
        workspace, dataset["manifest_relpath"], "dataset manifest", missing=True
    )
    engine_path = _resolve(
        workspace, dataset["engine_jsonl_relpath"], "engine JSONL", missing=True
    )
    validation_path = _resolve(
        workspace, dataset["validation_jsonl_relpath"], "validation JSONL", missing=True
    )
    dataset_info_path = _resolve(
        workspace, dataset["dataset_info_relpath"], "dataset_info", missing=True
    )
    yaml_path = _resolve(
        workspace, plan["training_spec"]["yaml_relpath"], "training yaml", missing=True
    )
    expected_files = (
        (manifest_path, dataset["manifest_sha256"], "dataset manifest"),
        (engine_path, dataset["engine_jsonl_sha256"], "engine JSONL"),
        (validation_path, dataset["validation_jsonl_sha256"], "validation JSONL"),
        (dataset_info_path, dataset["dataset_info_sha256"], "dataset_info"),
        (yaml_path, plan["training_spec"]["yaml_sha256"], "training YAML"),
    )
    for path, expected, field in expected_files:
        if not path.is_file() or _sha256_file(path) != expected:
            raise RuntimeErrorContract("staged_input_hash_mismatch", f"{field} hash mismatch")
    manifest = _read_json(manifest_path, "dataset manifest")
    if (
        manifest.get("schema") != TRAINING_DATASET_SCHEMA
        or manifest.get("root_sha256") != dataset["root_sha256"]
    ):
        raise RuntimeErrorContract("dataset_manifest_identity_mismatch", "dataset identity mismatch")


def _resolve(workspace: Path, relpath: str, field: str, *, missing: bool = False) -> Path:
    return _within(workspace / PurePosixPath(relpath), workspace, field, missing=missing)


def _checkpoint_manifest(path: Path) -> dict[str, Any] | None:
    required_exact = (
        "trainer_state.json",
        "optimizer.pt",
        "scheduler.pt",
        "adapter_config.json",
        "adapter_model.safetensors",
    )
    if not path.is_dir() or any(not (path / name).is_file() for name in required_exact):
        return None
    rng = sorted(path.glob("rng_state*.pth"))
    if not rng:
        return None
    members = sorted([*(path / name for name in required_exact), *rng], key=lambda item: item.name)
    files = [
        {"path": item.name, "size": item.stat().st_size, "sha256": _sha256_file(item)}
        for item in members
    ]
    payload = {"schema": "model-factory-mf0-checkpoint-manifest/v1", "files": files}
    payload["root_sha256"] = _sha256_bytes(_canonical_bytes(payload))
    return payload


def latest_complete_checkpoint(workspace: Path, plan: dict[str, Any]) -> dict[str, Any] | None:
    root = _resolve(workspace, plan["paths"]["checkpoint_root"], "checkpoint_root", missing=True)
    candidates: list[tuple[int, Path]] = []
    if root.is_dir():
        for path in root.glob("checkpoint-*"):
            with contextlib.suppress(ValueError):
                candidates.append((int(path.name.removeprefix("checkpoint-")), path))
    for step, path in sorted(candidates, reverse=True):
        manifest = _checkpoint_manifest(path)
        if manifest is not None:
            return {
                "step": step,
                "relpath": path.relative_to(workspace).as_posix(),
                "manifest": manifest,
            }
    return None


def _command_for(workspace: Path, plan: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
    _verify_staged_inputs(workspace, plan)
    phase = plan["phase"]
    base = _resolve(workspace, plan["base_model"]["local_relpath"], "base_model", missing=True)
    paths = {key: _resolve(workspace, value, f"paths.{key}", missing=True) for key, value in plan["paths"].items()}
    yaml = _resolve(workspace, plan["training_spec"]["yaml_relpath"], "training yaml")
    toolchain_hash = plan["toolchain"]["toolchain_lock_sha256"]
    tools = workspace / "runtime" / "toolchains" / toolchain_hash
    environment_root = workspace / "runtime" / "envs" / toolchain_hash
    llamafactory_cli = environment_root / "bin" / "llamafactory-cli"
    python = environment_root / "bin" / "python"
    llama_cpp = tools / "llama.cpp"
    environment = {"USE_V1": "0"}
    if phase == "acquire_base_model":
        download_code = (
            "from huggingface_hub import snapshot_download;"
            "import sys;"
            "snapshot_download(repo_id=sys.argv[1],revision=sys.argv[2],local_dir=sys.argv[3])"
        )
        return (
            [
                str(python),
                "-c",
                download_code,
                plan["base_model"]["repository"],
                plan["base_model"]["revision"],
                str(base),
            ],
            environment,
        )
    if phase == "prepare_base_gguf":
        return ([
            str(python),
            str(llama_cpp / "convert_hf_to_gguf.py"),
            str(base),
            "--outfile",
            str(paths["base_gguf"]),
            "--outtype",
            plan["runtime"]["gguf_outtype"],
        ], environment)
    if phase == "train_qlora":
        if plan["runtime"]["resume_checkpoint_relpath"] is not None:
            checkpoint = _resolve(
                workspace,
                plan["runtime"]["resume_checkpoint_relpath"],
                "resume checkpoint",
            )
            checkpoint_manifest = _checkpoint_manifest(checkpoint)
            if checkpoint_manifest is None:
                raise RuntimeErrorContract("checkpoint_incomplete", "resume checkpoint is incomplete")
            if (
                checkpoint_manifest["root_sha256"]
                != plan["runtime"]["resume_checkpoint_manifest_root_sha256"]
            ):
                raise RuntimeErrorContract(
                    "checkpoint_manifest_mismatch",
                    "resume checkpoint contents differ from the frozen manifest root",
                )
            # The Windows controller emits YAML strings as JSON-compatible quoted scalars.
            # Bind the exact scalar representation instead of comparing against an invalid
            # unquoted rendering of the same path.
            expected_line = (
                "resume_from_checkpoint: "
                + json.dumps(str(checkpoint), ensure_ascii=False)
            )
            if expected_line not in yaml.read_text(encoding="utf-8").splitlines():
                raise RuntimeErrorContract(
                    "resume_yaml_mismatch",
                    "training YAML must explicitly bind the complete resume checkpoint",
                )
        return ([str(llamafactory_cli), "train", str(yaml)], environment)
    if phase == "merge_lora":
        return ([str(llamafactory_cli), "export", str(yaml)], environment)
    if phase == "convert_gguf":
        return ([
            str(python),
            str(llama_cpp / "convert_hf_to_gguf.py"),
            str(paths["merged_output"]),
            "--outfile",
            str(paths["merged_gguf"]),
            "--outtype",
            plan["runtime"]["gguf_outtype"],
        ], environment)
    if phase == "quantize_gguf":
        quantize = str(llama_cpp / "build" / "bin" / "llama-quantize")
        return (
            [
                quantize,
                str(paths["base_gguf"]),
                str(paths["base_quantized_gguf"]),
                "Q4_K_M",
                "&&",
                quantize,
                str(paths["merged_gguf"]),
                str(paths["quantized_gguf"]),
                "Q4_K_M",
            ],
            environment,
        )
    if phase == "gguf_smoke":
        return ([
            str(llama_cpp / "build" / "bin" / "llama-cli"),
            "-m",
            str(paths["quantized_gguf"]),
            "-p",
            plan["runtime"]["smoke_prompt"],
            "-n",
            str(plan["runtime"]["smoke_tokens"]),
            "--seed",
            str(plan["runtime"]["seed"]),
        ], environment)
    raise RuntimeErrorContract("phase_unsupported", "phase is unsupported")


def _tmux_session(experiment_id: str, phase: str, attempt_no: int) -> str:
    digest = hashlib.sha256(f"{experiment_id}:{phase}:{attempt_no}".encode()).hexdigest()[:20]
    return f"nmf-qlora-{digest}"


def _tmux_active(name: str) -> bool:
    result = subprocess.run(
        ["tmux", "has-session", "-t", name], capture_output=True, check=False, timeout=15
    )
    return result.returncode == 0


def _identity(plan: dict[str, Any], task_dir: Path, plan_sha: str) -> dict[str, Any]:
    return {
        "request_id": plan["request_id"],
        "run_id": plan["run_id"],
        "experiment_id": plan["experiment_id"],
        "phase": plan["phase"],
        "attempt_no": plan["attempt_no"],
        "execution_mode": plan["execution_mode"],
        "task_dir": str(task_dir),
        "plan_sha256": plan_sha,
        "plan_root_sha256": plan["root_sha256"],
        "runner_sha256": _runner_sha(),
        "toolchain_lock_sha256": plan["toolchain"]["toolchain_lock_sha256"],
        "dataset_manifest_sha256": plan["dataset"]["manifest_sha256"],
        "dataset_root_sha256": plan["dataset"]["root_sha256"],
        "split_root_sha256": plan["dataset"]["split_root_sha256"],
        "training_config_sha256": plan["training_spec"]["config_sha256"],
        "training_yaml_sha256": plan["training_spec"]["yaml_sha256"],
        "resume_fingerprint_sha256": plan["resume_fingerprint_sha256"],
        "tmux_session": _tmux_session(plan["experiment_id"], plan["phase"], plan["attempt_no"]),
    }


def _receipt_paths(task_dir: Path) -> dict[str, Path]:
    return {
        "submission": task_dir / "receipts" / "submission.json",
        "phase": task_dir / "receipts" / "phase.json",
        "status": task_dir / "receipts" / "status.json",
        "stdout": task_dir / "logs" / "stdout.log",
        "stderr": task_dir / "logs" / "stderr.log",
        "events": task_dir / "logs" / "events.jsonl",
    }


def _redact_event_message(value: str) -> str:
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


class _EventWriter:
    def __init__(self, path: Path, phase: str) -> None:
        self.path = path
        self.phase = phase
        self.sequence = 0
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")

    def emit(
        self,
        *,
        kind: str,
        message: str,
        stream: str | None = None,
        level: str = "info",
        step: int | None = None,
        epoch: float | None = None,
        loss: float | None = None,
        peak_vram_bytes: int | None = None,
        checkpoint_step: int | None = None,
    ) -> None:
        with self._lock:
            self.sequence += 1
            payload = {
                "schema": TRAINING_EVENT_SCHEMA,
                "sequence": self.sequence,
                "emitted_at": _now(),
                "kind": kind,
                "phase": self.phase,
                "stream": stream,
                "level": level,
                "message": _redact_event_message(message),
                "step": step,
                "epoch": epoch,
                "loss": loss,
                "peak_vram_bytes": peak_vram_bytes,
                "checkpoint_step": checkpoint_step,
            }
            with self.path.open("ab") as handle:
                handle.write(_canonical_bytes(payload) + b"\n")
                handle.flush()
                os.fsync(handle.fileno())


def _projection_metrics(line: str) -> dict[str, Any]:
    number = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
    step = None
    for pattern in (r"['\"]step['\"]\s*:\s*(\d+)", r"\bstep\s*[=:]\s*(\d+)"):
        match = re.search(pattern, line, re.IGNORECASE)
        if match:
            step = int(match.group(1))
            break
    epoch = None
    match = re.search(rf"['\"]epoch['\"]\s*:\s*({number})", line, re.IGNORECASE)
    if match:
        epoch = float(match.group(1))
    loss = None
    match = re.search(rf"['\"]loss['\"]\s*:\s*({number})", line, re.IGNORECASE)
    if match:
        loss = float(match.group(1))
    peak_vram = None
    match = re.search(r"\bpeak_vram_bytes\s*[=:]\s*(\d+)", line, re.IGNORECASE)
    if match:
        peak_vram = int(match.group(1))
    return {"step": step, "epoch": epoch, "loss": loss, "peak_vram_bytes": peak_vram}


def _pump_stream(source: Any, sink: Any, events: _EventWriter, stream: str) -> None:
    try:
        for raw in iter(source.readline, b""):
            line = _redact_event_message(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
            sink.write(line.encode("utf-8") + b"\n")
            sink.flush()
            metrics = _projection_metrics(line)
            events.emit(
                kind="log",
                message=line,
                stream=stream,
                level="error" if stream == "stderr" else "info",
                **metrics,
            )
    finally:
        source.close()


def _peak_vram_loop(
    stop: threading.Event, process_pid: int, events: _EventWriter, peak: list[int]
) -> None:
    while not stop.wait(5.0):
        try:
            sampled = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-compute-apps=pid,used_gpu_memory",
                    "--format=csv,noheader,nounits",
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=4.0,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if sampled.returncode != 0:
            continue
        current = 0
        for line in sampled.stdout.splitlines():
            fields = [field.strip() for field in line.split(",")]
            if len(fields) != 2:
                continue
            try:
                pid, memory_mib = int(fields[0]), int(fields[1])
            except ValueError:
                continue
            if pid == process_pid:
                current += memory_mib * 1024**2
        if current > peak[0]:
            peak[0] = current
            events.emit(
                kind="log",
                message="training process peak VRAM updated",
                peak_vram_bytes=current,
            )


def _split_commands(command: list[str]) -> list[list[str]]:
    commands: list[list[str]] = [[]]
    for item in command:
        if item == "&&":
            if not commands[-1]:
                raise RuntimeErrorContract("command_invalid", "empty chained command")
            commands.append([])
        else:
            commands[-1].append(item)
    if not commands[-1]:
        raise RuntimeErrorContract("command_invalid", "empty chained command")
    return commands


def _artifact_files(workspace: Path, plan: dict[str, Any]) -> list[tuple[str, Path]]:
    paths = {
        key: _resolve(workspace, value, f"paths.{key}", missing=True)
        for key, value in plan["paths"].items()
    }
    by_phase: dict[str, list[tuple[str, Path]]] = {
        "acquire_base_model": [("base_hf", _resolve(workspace, plan["base_model"]["local_relpath"], "base_model", missing=True))],
        "prepare_base_gguf": [("base_gguf_f16_bf16", paths["base_gguf"])],
        "train_qlora": [("adapter", paths["adapter_output"])],
        "merge_lora": [("merged_hf", paths["merged_output"])],
        "convert_gguf": [("merged_gguf_f16_bf16", paths["merged_gguf"])],
        "quantize_gguf": [
            ("base_gguf_q4_k_m", paths["base_quantized_gguf"]),
            ("merged_gguf_q4_k_m", paths["quantized_gguf"]),
        ],
        "gguf_smoke": [("smoke_output", paths["smoke_output"])],
    }
    return by_phase[plan["phase"]]


def _file_manifest(path: Path) -> dict[str, Any]:
    if path.is_file():
        return {
            "kind": "file",
            "size": path.stat().st_size,
            "sha256": _sha256_file(path),
            "files": None,
        }
    if not path.is_dir():
        raise RuntimeErrorContract("artifact_missing", f"expected artifact is missing: {path}")
    files = []
    for member in sorted(item for item in path.rglob("*") if item.is_file()):
        files.append(
            {
                "path": member.relative_to(path).as_posix(),
                "size": member.stat().st_size,
                "sha256": _sha256_file(member),
            }
        )
    if not files:
        raise RuntimeErrorContract("artifact_empty", f"artifact directory is empty: {path}")
    root = _sha256_bytes(_canonical_bytes({"files": files}))
    return {"kind": "directory", "size": sum(item["size"] for item in files), "sha256": root, "files": files}


def _output_manifest(workspace: Path, plan: dict[str, Any]) -> dict[str, Any]:
    artifacts = []
    for role, path in _artifact_files(workspace, plan):
        details = _file_manifest(path)
        artifacts.append(
            {
                "role": role,
                "relpath": path.relative_to(workspace).as_posix(),
                **details,
            }
        )
    manifest = {
        "schema": "model-factory-mf0-runtime-artifact-manifest/v1",
        "experiment_id": plan["experiment_id"],
        "phase": plan["phase"],
        "plan_root_sha256": plan["root_sha256"],
        "artifacts": artifacts,
    }
    manifest["root_sha256"] = _sha256_bytes(_canonical_bytes(manifest))
    return manifest


def _heartbeat_loop(
    stop: threading.Event,
    status_path: Path,
    identity: dict[str, Any],
    command: list[str],
) -> None:
    while not stop.wait(15.0):
        _write_atomic_json(
            status_path,
            {
                "schema": STATUS_SCHEMA,
                **identity,
                "state": "running",
                "worker_pid": os.getpid(),
                "worker_command": command,
                "heartbeat_at": _now(),
                "updated_at": _now(),
            },
        )


def run_worker(*, workspace: Path, task_dir: Path, plan_path: Path, expected_plan_sha256: str) -> dict[str, Any]:
    _require_linux()
    workspace = workspace.expanduser().resolve(strict=True)
    task_dir = _within(task_dir, workspace / "jobs", "task_dir", missing=True)
    plan_path = _within(plan_path, task_dir, "plan_path")
    plan = load_plan(plan_path, expected_plan_sha256)
    identity = _identity(plan, task_dir, expected_plan_sha256)
    paths = _receipt_paths(task_dir)
    started = _now()
    command: list[str] | None = None
    command_records: list[dict[str, Any]] = []
    stop_heartbeat = threading.Event()
    heartbeat: threading.Thread | None = None
    instance_lock = workspace / "locks" / "instance.lock"
    instance_lock.parent.mkdir(parents=True, exist_ok=True)
    lock_handle = instance_lock.open("a+b")
    events = _EventWriter(paths["events"], plan["phase"])
    events.emit(kind="lifecycle", message="phase worker started")
    try:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeErrorContract("instance_busy", "another Model Factory phase is active") from error
        command, extra_env = _command_for(workspace, plan)
        _write_atomic_json(
            paths["status"],
            {
                "schema": STATUS_SCHEMA,
                **identity,
                "state": "running",
                "worker_pid": os.getpid(),
                "worker_command": command,
                "heartbeat_at": started,
                "updated_at": started,
            },
        )
        heartbeat = threading.Thread(
            target=_heartbeat_loop,
            args=(stop_heartbeat, paths["status"], identity, command),
            name="nmf-qlora-heartbeat",
            daemon=True,
        )
        heartbeat.start()
        for destination in (paths["stdout"], paths["stderr"]):
            destination.parent.mkdir(parents=True, exist_ok=True)
        with paths["stdout"].open("ab") as stdout, paths["stderr"].open("ab") as stderr:
            return_code = 0
            for argv in _split_commands(command):
                command_started = _now()
                process = subprocess.Popen(
                    argv,
                    cwd=workspace,
                    env={**os.environ, **extra_env},
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                assert process.stdout is not None and process.stderr is not None
                stop_vram = threading.Event()
                peak_vram = [0]
                vram_sampler = threading.Thread(
                    target=_peak_vram_loop,
                    args=(stop_vram, process.pid, events, peak_vram),
                    daemon=True,
                )
                pumps = [
                    threading.Thread(
                        target=_pump_stream,
                        args=(process.stdout, stdout, events, "stdout"),
                        daemon=True,
                    ),
                    threading.Thread(
                        target=_pump_stream,
                        args=(process.stderr, stderr, events, "stderr"),
                        daemon=True,
                    ),
                ]
                for pump in pumps:
                    pump.start()
                vram_sampler.start()
                return_code = process.wait()
                stop_vram.set()
                vram_sampler.join(timeout=5.0)
                for pump in pumps:
                    pump.join()
                command_records.append(
                    {
                        "argv": argv,
                        "started_at": command_started,
                        "finished_at": _now(),
                        "exit_code": return_code,
                    }
                )
                if return_code != 0:
                    break
        checkpoint = latest_complete_checkpoint(workspace, plan) if plan["phase"] == "train_qlora" else None
        if checkpoint is not None:
            events.emit(
                kind="checkpoint",
                message=f"complete checkpoint step {checkpoint['step']}",
                checkpoint_step=checkpoint["step"],
                step=checkpoint["step"],
            )
        if return_code in INTERRUPT_RETURN_CODES:
            interrupted = {
                "schema": STATUS_SCHEMA,
                **identity,
                "state": "interrupted",
                "worker_pid": os.getpid(),
                "worker_command": command,
                "heartbeat_at": _now(),
                "updated_at": _now(),
                "checkpoint": checkpoint,
                "command_records": command_records,
            }
            _write_atomic_json(paths["status"], interrupted)
            return interrupted
        state = "succeeded" if return_code == 0 else "failed"
        output_manifest = None
        if state == "succeeded" and plan["phase"] == "gguf_smoke":
            smoke = _resolve(
                workspace,
                plan["paths"]["smoke_output"],
                "paths.smoke_output",
                missing=True,
            )
            _write_nonreplace_json(
                smoke,
                {
                    "schema": "model-factory-mf0-gguf-smoke/v1",
                    "experiment_id": plan["experiment_id"],
                    "model_relpath": plan["paths"]["quantized_gguf"],
                    "prompt_sha256": _sha256_bytes(plan["runtime"]["smoke_prompt"].encode()),
                    "exit_code": 0,
                },
            )
        if state == "succeeded":
            output_manifest = _output_manifest(workspace, plan)
        receipt = {
            "schema": PHASE_RECEIPT_SCHEMA,
            **identity,
            "state": state,
            "exit_code": return_code,
            "started_at": started,
            "finished_at": _now(),
            "command_records": command_records,
            "checkpoint": checkpoint,
            "output_manifest": output_manifest,
            "error": None if state == "succeeded" else "phase_command_failed",
        }
        events.emit(
            kind="lifecycle",
            message=f"phase worker finished with exit code {return_code}",
            level="info" if state == "succeeded" else "error",
        )
    except BaseException as error:  # noqa: BLE001 - every worker exit needs a terminal receipt.
        events.emit(
            kind="lifecycle",
            message=f"phase worker failed: {type(error).__name__}: {error}",
            level="error",
        )
        receipt = {
            "schema": PHASE_RECEIPT_SCHEMA,
            **identity,
            "state": "failed",
            "exit_code": 2,
            "started_at": started,
            "finished_at": _now(),
            "command_records": command_records,
            "checkpoint": latest_complete_checkpoint(workspace, plan) if plan["phase"] == "train_qlora" else None,
            "output_manifest": None,
            "error": f"{type(error).__name__}: {error}"[-4000:],
        }
    finally:
        stop_heartbeat.set()
        if heartbeat is not None:
            heartbeat.join(timeout=2.0)
        with contextlib.suppress(OSError):
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        lock_handle.close()
    _write_nonreplace_json(paths["phase"], receipt)
    _write_atomic_json(
        paths["status"],
        {
            "schema": STATUS_SCHEMA,
            **identity,
            "state": receipt["state"],
            "worker_pid": os.getpid(),
            "worker_command": command,
            "heartbeat_at": receipt["finished_at"],
            "updated_at": receipt["finished_at"],
        },
    )
    return receipt


def submit(*, workspace: Path, task_dir: Path, plan_path: Path, expected_plan_sha256: str, expected_runner_sha256: str) -> dict[str, Any]:
    _require_linux()
    workspace = workspace.expanduser().resolve(strict=True)
    task_dir = _within(task_dir, workspace / "jobs", "task_dir", missing=True)
    task_dir.mkdir(parents=True, exist_ok=True)
    plan_path = _within(plan_path, task_dir, "plan_path")
    runner_sha = _validate_sha(expected_runner_sha256, "expected_runner_sha256")
    if _runner_sha() != runner_sha:
        raise RuntimeErrorContract("runner_hash_mismatch", "runner hash mismatch")
    plan = load_plan(plan_path, expected_plan_sha256)
    identity = _identity(plan, task_dir, expected_plan_sha256)
    paths = _receipt_paths(task_dir)
    worker = [
        "python3", str(Path(__file__).resolve()), "worker",
        "--workspace", str(workspace), "--task-dir", str(task_dir),
        "--plan", str(plan_path), "--expected-plan-sha256", expected_plan_sha256,
    ]
    lock_path = task_dir / "control" / "submit.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if paths["submission"].exists():
            existing = _read_json(paths["submission"], "submission receipt")
            for key, value in identity.items():
                if existing.get(key) != value:
                    raise RuntimeErrorContract("receipt_identity_mismatch", f"submission differs at {key}")
            if not paths["phase"].exists() and not _tmux_active(identity["tmux_session"]):
                subprocess.run(["tmux", "new-session", "-d", "-s", identity["tmux_session"], shlex.join(worker)], check=True, timeout=30)
            return existing
        if not paths["phase"].exists() and not _tmux_active(identity["tmux_session"]):
            subprocess.run(["tmux", "new-session", "-d", "-s", identity["tmux_session"], shlex.join(worker)], check=True, timeout=30)
        receipt = {"schema": SUBMISSION_SCHEMA, **identity, "state": "submitted", "created_at": _now()}
        _write_nonreplace_json(paths["submission"], receipt)
        _write_atomic_json(paths["status"], {"schema": STATUS_SCHEMA, **identity, "state": "running", "updated_at": _now()})
        return receipt


def reconcile(*, workspace: Path, task_dir: Path, plan_path: Path, expected_plan_sha256: str, expected_runner_sha256: str) -> dict[str, Any]:
    _require_linux()
    workspace = workspace.expanduser().resolve(strict=True)
    task_dir = _within(task_dir, workspace / "jobs", "task_dir", missing=True)
    runner_sha = _validate_sha(expected_runner_sha256, "expected_runner_sha256")
    if _runner_sha() != runner_sha:
        raise RuntimeErrorContract("runner_hash_mismatch", "runner hash mismatch")
    if not task_dir.is_dir():
        return {"schema": RECONCILE_SCHEMA, "state": "remote_lost", "phase_receipt": None, "checkpoint": None}
    plan_path = _within(plan_path, task_dir, "plan_path")
    plan = load_plan(plan_path, expected_plan_sha256)
    identity = _identity(plan, task_dir, expected_plan_sha256)
    paths = _receipt_paths(task_dir)
    phase_receipt = _read_json(paths["phase"], "phase receipt") if paths["phase"].is_file() else None
    if phase_receipt is not None:
        for key, value in identity.items():
            if phase_receipt.get(key) != value:
                raise RuntimeErrorContract("receipt_identity_mismatch", f"phase receipt differs at {key}")
        state = phase_receipt.get("state")
        if state not in {"succeeded", "failed"} or not isinstance(phase_receipt.get("exit_code"), int):
            raise RuntimeErrorContract("phase_receipt_invalid", "terminal receipt is invalid")
        return {"schema": RECONCILE_SCHEMA, **identity, "state": state, "phase_receipt": phase_receipt, "checkpoint": phase_receipt.get("checkpoint")}
    if _tmux_active(identity["tmux_session"]):
        return {"schema": RECONCILE_SCHEMA, **identity, "state": "running", "phase_receipt": None, "checkpoint": None}
    checkpoint = latest_complete_checkpoint(workspace, plan) if plan["phase"] == "train_qlora" else None
    if checkpoint is not None:
        state = "resume_available"
    elif plan["phase"] == "train_qlora":
        state = "interrupted"
    else:
        state = "remote_lost"
    return {"schema": RECONCILE_SCHEMA, **identity, "state": state, "phase_receipt": None, "checkpoint": checkpoint}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Novel Model Factory MF-5/MF-6A remote runtime")
    actions = parser.add_subparsers(dest="action", required=True)
    validate = actions.add_parser("validate-plan")
    validate.add_argument("--plan", required=True, type=Path)
    for name in ("submit", "worker", "reconcile"):
        action = actions.add_parser(name)
        action.add_argument("--workspace", type=Path, default=REMOTE_ROOT)
        action.add_argument("--task-dir", required=True, type=Path)
        action.add_argument("--plan", required=True, type=Path)
        action.add_argument("--expected-plan-sha256", required=True)
        if name != "worker":
            action.add_argument("--expected-runner-sha256", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.action == "validate-plan":
            plan = load_plan(args.plan)
            _print_json({"ok": True, "phase": plan["phase"], "root_sha256": plan["root_sha256"]})
            return 0
        if args.action == "worker":
            value = run_worker(workspace=args.workspace, task_dir=args.task_dir, plan_path=args.plan, expected_plan_sha256=args.expected_plan_sha256)
            _print_json(value)
            return 0 if value["state"] == "succeeded" else 2
        function = submit if args.action == "submit" else reconcile
        value = function(workspace=args.workspace, task_dir=args.task_dir, plan_path=args.plan, expected_plan_sha256=args.expected_plan_sha256, expected_runner_sha256=args.expected_runner_sha256)
        _print_json(value)
        return 0
    except RuntimeErrorContract as error:
        _print_json({"schema": "nmf-runner-error/v1", "error_code": error.code, "error": str(error)})
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
