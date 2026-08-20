from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import zipfile
from pathlib import Path
from types import ModuleType

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "remote" / "mf0_base_inference.py"


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("mf0_base_inference_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeFcntl:
    LOCK_EX = 1
    LOCK_UN = 2
    LOCK_NB = 4

    @staticmethod
    def flock(_descriptor: int, _operation: int) -> None:
        return None


def _candidate(*, qwen3: bool = False, thinking_enabled: bool = False) -> dict:
    if not qwen3:
        return {
            "id": "qwen25-7b-instruct",
            "repository": "Qwen/Qwen2.5-7B-Instruct",
            "revision": "a09a35458c702b33eeacc393d103063234e8bc28",
            "thinking": "not_applicable",
            "chat_template_kwargs": {},
        }
    return {
        "id": "qwen3-8b-nonthinking",
        "repository": "Qwen/Qwen3-8B",
        "revision": "b968826d9c46dd6066d109eabc6255188de91218",
        "thinking": "disabled" if not thinking_enabled else "enabled",
        "chat_template_kwargs": {"enable_thinking": thinking_enabled},
    }


def _bundle_bytes(module: ModuleType, *, qwen3: bool = False, thinking_enabled: bool = False):
    candidate = _candidate(qwen3=qwen3, thinking_enabled=thinking_enabled)
    prompt = b"Extract book atoms and quote verbatim.\n"
    response_schema = module._canonical_json(
        {"schema": "book-atom-candidate/v1", "type": "object"}
    )
    model_lock = module._canonical_json(
        {
            "schema": "model-factory-mf0-model-lock/v1",
            "candidates": [candidate],
        }
    )
    selection_gate = module._canonical_json(
        {"schema": "model-factory-mf0-selection-gate/v1", "gates": []}
    )
    inputs: dict[str, bytes] = {}
    chunks = []
    for index in range(module.EXPECTED_CHUNK_COUNT):
        chunk_id = f"chunk-{index:03d}"
        relpath = f"inputs/{chunk_id}.json"
        raw = module._canonical_json(
            {
                "schema": "model-factory-mf0-selection-input/v1",
                "chunk_id": chunk_id,
                "work_id": f"work-{index // 40:02d}",
                "paragraphs": [{"paragraph_id": f"p-{index:03d}", "text": "中文片段"}],
            }
        )
        inputs[f"selection/{relpath}"] = raw
        chunks.append(
            {
                "chunk_id": chunk_id,
                "work_id": f"work-{index // 40:02d}",
                "input_relpath": relpath,
                "input_sha256": hashlib.sha256(raw).hexdigest(),
            }
        )
    selection = {
        "schema": "model-factory-mf0-selection-generation/v1",
        "generation_id": "mf0-selection-fixture-001",
        "root_sha256": "a" * 64,
        "chunk_count": module.EXPECTED_CHUNK_COUNT,
        "chunks": chunks,
    }
    selection_raw = module._canonical_json(selection)
    files = {
        "contracts/model-lock.json": model_lock,
        "contracts/prompt.txt": prompt,
        "contracts/response-schema.json": response_schema,
        "contracts/selection-gate.json": selection_gate,
        "selection/manifest.json": selection_raw,
        **inputs,
    }
    toolchain_sha256 = "b" * 64
    file_members = [
        {"relpath": path, "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}
        for path, raw in sorted(files.items())
    ]
    without_root = {
        "schema": module.RUN_MANIFEST_SCHEMA,
        "pair_id": "mf0-inference-pair-fixture-001",
        "run_id": "mf0-inference-plan-fixture-001",
        "phase": module.PHASE,
        "language": "zh-CN",
        "capability": "book_atom_extraction",
        "candidate": candidate,
        "selection": {
            "generation_id": selection["generation_id"],
            "root_sha256": selection["root_sha256"],
            "manifest_sha256": hashlib.sha256(selection_raw).hexdigest(),
            "chunk_count": module.EXPECTED_CHUNK_COUNT,
            "partition": "model_selection",
            "training_eligibility": "never",
        },
        "contracts": {
            "model_lock": hashlib.sha256(model_lock).hexdigest(),
            "prompt": hashlib.sha256(prompt).hexdigest(),
            "response_schema": hashlib.sha256(response_schema).hexdigest(),
            "selection_gate": hashlib.sha256(selection_gate).hexdigest(),
            "toolchain_lock": toolchain_sha256,
            "base_inference_runner": module.runner_sha256(),
        },
        "runtime": {
            "engine": "llama.cpp",
            "quantization": "Q4_K_M",
            "context_size": 8192,
            "max_output_tokens": 2048,
            "sampling": {"temperature": 0, "top_p": 1, "seed": 20260811},
        },
        "files": file_members,
        "root_algorithm": "sha256(jcs(manifest_without_root_sha256))",
    }
    manifest = {
        **without_root,
        "root_sha256": hashlib.sha256(module._canonical_payload(without_root)).hexdigest(),
    }
    files["run-manifest.json"] = module._canonical_json(manifest)
    return module._deterministic_zip(files), manifest


def _write_bundle(module: ModuleType, task_dir: Path, **kwargs):
    raw, manifest = _bundle_bytes(module, **kwargs)
    path = task_dir / "inputs" / "run-bundle.zip"
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)
    return path, raw, manifest


def _runtime_manifest(module: ModuleType, task_dir: Path, toolchain_sha256: str) -> Path:
    path = task_dir / "runtime-manifest.json"
    runtime_paths = module._runtime_paths_from_toolchain(toolchain_sha256)
    binary_paths = {
        "llama_cli": runtime_paths["cli"],
        "llama_server": runtime_paths["server"],
        "llama_quantize": runtime_paths["quantizer"],
    }
    for name, binary_path in binary_paths.items():
        binary_path.parent.mkdir(parents=True, exist_ok=True)
        binary_path.write_bytes(f"fixture-{name}\n".encode())
    payload = {
        "schema": "model-factory-mf0-runtime-manifest/v1",
        "phase": "bootstrap_toolchain",
        "toolchain_lock_sha256": toolchain_sha256,
        "runtime": {
            "llama_cpp": {
                "checkout": str(runtime_paths["llama_cpp"]),
                "llama_cli": str(binary_paths["llama_cli"]),
                "llama_server": str(binary_paths["llama_server"]),
                "llama_quantize": str(binary_paths["llama_quantize"]),
                "binary_sha256": {
                    name: module.sha256_file(binary_path)
                    for name, binary_path in sorted(binary_paths.items())
                },
                "cmake_targets": ["llama-cli", "llama-server", "llama-quantize"],
            }
        },
    }
    path.write_bytes(module._canonical_json(payload))
    return path


@pytest.fixture
def runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    module = _module()
    remote_root = tmp_path / "remote"
    remote_root.mkdir()
    monkeypatch.setattr(module, "REMOTE_ROOT", remote_root)
    monkeypatch.setattr(module.platform, "system", lambda: "Linux")
    monkeypatch.setattr(module, "fcntl", _FakeFcntl)
    return module, remote_root


def _rewrite_zip(module: ModuleType, raw: bytes, mutate) -> bytes:
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    mutate(files)
    return module._deterministic_zip(files)


def test_runtime_manifest_binds_fixed_llama_binary_paths_and_hashes(runner, tmp_path: Path) -> None:
    module, _remote_root = runner
    toolchain = "b" * 64
    task = tmp_path / "runtime-task"
    task.mkdir()
    runtime = _runtime_manifest(module, task, toolchain)
    runtime_sha256 = module.sha256_file(runtime)

    module._validate_runtime_manifest(
        runtime,
        expected_sha256=runtime_sha256,
        toolchain_lock_sha256=toolchain,
    )

    payload = json.loads(runtime.read_text(encoding="utf-8"))
    payload["runtime"]["llama_cpp"]["llama_server"] += ".tampered"
    runtime.write_bytes(module._canonical_json(payload))
    with pytest.raises(module.InferenceError, match="path is not fixed"):
        module._validate_runtime_manifest(
            runtime,
            expected_sha256=module.sha256_file(runtime),
            toolchain_lock_sha256=toolchain,
        )

    runtime = _runtime_manifest(module, task, toolchain)
    payload = json.loads(runtime.read_text(encoding="utf-8"))
    Path(payload["runtime"]["llama_cpp"]["llama_server"]).write_bytes(b"tampered")
    with pytest.raises(module.InferenceError, match="binary hash mismatch"):
        module._validate_runtime_manifest(
            runtime,
            expected_sha256=module.sha256_file(runtime),
            toolchain_lock_sha256=toolchain,
        )


def test_bundle_strictly_binds_closed_world_selection_members(runner, tmp_path: Path) -> None:
    module, _remote_root = runner
    raw, manifest = _bundle_bytes(module)
    path = tmp_path / "valid.zip"
    path.write_bytes(raw)
    validated = module.validate_inference_bundle(path)
    assert validated["manifest"]["run_id"] == manifest["run_id"]
    assert validated["expected_chunk_ids"] == [f"chunk-{index:03d}" for index in range(200)]

    missing = _rewrite_zip(module, raw, lambda files: files.pop("selection/inputs/chunk-199.json"))
    missing_path = tmp_path / "missing.zip"
    missing_path.write_bytes(missing)
    with pytest.raises(module.InferenceError, match="missing"):
        module.validate_inference_bundle(missing_path)

    tampered = _rewrite_zip(
        module,
        raw,
        lambda files: files.__setitem__(
            "selection/inputs/chunk-000.json", files["selection/inputs/chunk-000.json"] + b"x"
        ),
    )
    tampered_path = tmp_path / "tampered.zip"
    tampered_path.write_bytes(tampered)
    with pytest.raises(module.InferenceError, match="hash mismatch"):
        module.validate_inference_bundle(tampered_path)

    extra = _rewrite_zip(
        module, raw, lambda files: files.__setitem__("selection/extra.json", b"{}\n")
    )
    extra_path = tmp_path / "extra.zip"
    extra_path.write_bytes(extra)
    with pytest.raises(module.InferenceError, match="closed world"):
        module.validate_inference_bundle(extra_path)


def test_qwen3_requires_boolean_false_and_request_propagates_it(runner, tmp_path: Path) -> None:
    module, _remote_root = runner
    raw, manifest = _bundle_bytes(module, qwen3=True)
    path = tmp_path / "qwen3.zip"
    path.write_bytes(raw)
    validated = module.validate_inference_bundle(path)
    request = module._chat_request(
        validated["manifest"], "prompt", {"chunk_id": "chunk-000"}
    )
    assert request["chat_template_kwargs"] == {"enable_thinking": False}
    assert request["stream"] is False

    invalid, _ = _bundle_bytes(module, qwen3=True, thinking_enabled=True)
    invalid_path = tmp_path / "qwen3-thinking.zip"
    invalid_path.write_bytes(invalid)
    with pytest.raises(module.InferenceError) as raised:
        module.validate_inference_bundle(invalid_path)
    assert raised.value.code == "qwen3_thinking_not_disabled"


def test_submit_restarts_dead_same_request_when_terminal_receipt_is_missing(
    runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, remote_root = runner
    task = remote_root / "jobs" / "inference-task"
    bundle_path, raw, manifest = _write_bundle(module, task)
    toolchain = manifest["contracts"]["toolchain_lock"]
    runtime = _runtime_manifest(module, task, toolchain)
    state = {"active": False, "launches": 0}

    def command(argv, **_kwargs):
        if argv[:2] == ["tmux", "has-session"]:
            return {
                "argv": argv,
                "returncode": 0 if state["active"] else 1,
                "stdout": "",
                "stderr": "",
            }
        if argv[:3] == ["tmux", "new-session", "-d"]:
            state["active"] = True
            state["launches"] += 1
            return {"argv": argv, "returncode": 0, "stdout": "", "stderr": ""}
        raise AssertionError(argv)

    monkeypatch.setattr(module, "_command", command)
    arguments = module._arguments().parse_args(
        [
            "submit",
            "--task-dir",
            str(task),
            "--run-id",
            "execution-run-001",
            "--request-id",
            "execution-request-001",
            "--bundle",
            str(bundle_path),
            "--expected-bundle-sha256",
            hashlib.sha256(raw).hexdigest(),
            "--runtime-manifest",
            str(runtime),
            "--expected-runtime-manifest-sha256",
            module.sha256_file(runtime),
            "--expected-runner-sha256",
            module.runner_sha256(),
            "--expected-toolchain-lock-sha256",
            toolchain,
            "--submission-receipt",
            str(task / "receipts" / "submission.json"),
        ]
    )
    assert arguments.action == "submit"
    values = {
        "workspace": remote_root,
        "task_dir": task,
        "run_id": "execution-run-001",
        "request_id": "execution-request-001",
        "bundle_path": bundle_path,
        "expected_bundle_sha256": hashlib.sha256(raw).hexdigest(),
        "runtime_manifest": runtime,
        "expected_runtime_manifest_sha256": module.sha256_file(runtime),
        "expected_runner_sha256": module.runner_sha256(),
        "expected_toolchain_lock_sha256": toolchain,
        "submission_receipt": task / "receipts" / "submission.json",
    }
    first = module.submit_inference(**values)
    assert first["plan_run_id"] == manifest["run_id"]
    assert first["runtime_manifest_sha256"] == module.sha256_file(runtime)
    assert state["launches"] == 1
    state["active"] = False
    replay = module.submit_inference(**values)
    assert replay == first
    assert state["launches"] == 2


def _fake_model(module: ModuleType, task: Path) -> dict:
    model_dir = task / "work" / "model"
    model_dir.mkdir(parents=True, exist_ok=True)
    f16 = model_dir / "model-F16.gguf"
    q4 = model_dir / "model-Q4_K_M.gguf"
    server = model_dir / "llama-server"
    for path, content in ((f16, b"f16"), (q4, b"q4"), (server, b"server")):
        path.write_bytes(content)
    return {
        "f16_path": f16,
        "f16_sha256": module.sha256_file(f16),
        "q4_path": q4,
        "q4_sha256": module.sha256_file(q4),
        "server": server,
        "model_snapshot": model_dir,
    }


def _write_fake_outputs(module: ModuleType, count: int):
    def fake(bundle, _model, output_dir, _commands, identity):
        chunks_dir = output_dir / "chunks"
        chunks_dir.mkdir(parents=True)
        response = module._canonical_json(
            {"choices": [{"message": {"content": "[]"}}]}
        )
        for relpath in bundle["input_paths"][:count]:
            input_raw = bundle["members"][relpath]
            payload = json.loads(input_raw)
            chunk_id = payload["chunk_id"]
            module._write_nonreplace_json(
                chunks_dir / f"{chunk_id}.json",
                {
                    "schema": "model-factory-mf0-base-inference-chunk/v1",
                    "plan_run_id": bundle["manifest"]["run_id"],
                    "run_id": identity["run_id"],
                    "request_id": identity["request_id"],
                    "candidate_id": bundle["manifest"]["candidate"]["id"],
                    "chunk_id": chunk_id,
                    "input_relpath": relpath,
                    "input_sha256": hashlib.sha256(input_raw).hexdigest(),
                    "request_sha256": "d" * 64,
                    "response_sha256": hashlib.sha256(response).hexdigest(),
                    "raw_response_utf8": response.decode("utf-8"),
                    "http_status": 200,
                    "created_at": "2026-08-12T00:00:00+00:00",
                },
            )

    return fake


def _worker_values(module: ModuleType, remote_root: Path):
    task = remote_root / "jobs" / "worker-task"
    bundle, raw, manifest = _write_bundle(module, task)
    toolchain = manifest["contracts"]["toolchain_lock"]
    runtime = _runtime_manifest(module, task, toolchain)
    return {
        "workspace": remote_root,
        "task_dir": task,
        "run_id": "execution-run-001",
        "request_id": "execution-request-001",
        "bundle_path": bundle,
        "expected_bundle_sha256": hashlib.sha256(raw).hexdigest(),
        "runtime_manifest": runtime,
        "expected_runtime_manifest_sha256": module.sha256_file(runtime),
        "expected_toolchain_lock_sha256": toolchain,
        "expected_plan_run_id": manifest["run_id"],
        "expected_run_manifest_root_sha256": manifest["root_sha256"],
        "expected_runner_sha256": module.runner_sha256(),
    }


def test_partial_outputs_write_failed_receipt_and_never_publish(
    runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, remote_root = runner
    values = _worker_values(module, remote_root)
    monkeypatch.setattr(
        module,
        "_prepare_q4_model",
        lambda _manifest, task, _records: _fake_model(module, task),
    )
    monkeypatch.setattr(module, "_infer_chunks", _write_fake_outputs(module, 199))
    receipt = module.run_worker(**values)
    assert receipt["state"] == "failed"
    assert receipt["output_bundle_sha256"] is None
    assert not module._output_bundle_path(values["task_dir"], values["run_id"]).exists()


def test_complete_worker_publishes_canonical_bundle_and_hash_bound_receipt(
    runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, remote_root = runner
    values = _worker_values(module, remote_root)
    monkeypatch.setattr(
        module,
        "_prepare_q4_model",
        lambda _manifest, task, _records: _fake_model(module, task),
    )
    monkeypatch.setattr(module, "_infer_chunks", _write_fake_outputs(module, 200))
    receipt = module.run_worker(**values)
    assert receipt["state"] == "succeeded"
    assert receipt["exit_code"] == 0
    assert receipt["plan_run_id"] == values["expected_plan_run_id"]
    assert receipt["runtime_manifest_sha256"] == values["expected_runtime_manifest_sha256"]
    output_bundle = module._output_bundle_path(values["task_dir"], values["run_id"])
    output_manifest = module._output_manifest_path(values["task_dir"], values["run_id"])
    assert module.sha256_file(output_bundle) == receipt["output_bundle_sha256"]
    assert module.sha256_file(output_manifest) == receipt["output_manifest_sha256"]
    payload = module.validate_output_bundle(
        output_bundle.read_bytes(), expected_plan_run_id=values["expected_plan_run_id"]
    )
    assert len(payload["members"]) == 200
    assert payload["run_id"] == values["run_id"]
    assert payload["request_id"] == values["request_id"]

    monkeypatch.setattr(
        module,
        "_tmux_active",
        lambda session: {"session": session, "active": False, "returncode": 1},
    )
    submission = module._submission_payload(
        "submitted",
        {
            key: receipt[key]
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
        },
    )
    module._write_nonreplace_json(values["task_dir"] / "receipts" / "submission.json", submission)
    reconciled = module.reconcile_inference(
        task_dir=values["task_dir"],
        run_id=values["run_id"],
        request_id=values["request_id"],
        expected_bundle_sha256=values["expected_bundle_sha256"],
        expected_runtime_manifest_sha256=values["expected_runtime_manifest_sha256"],
        expected_runner_sha256=values["expected_runner_sha256"],
        expected_toolchain_lock_sha256=values["expected_toolchain_lock_sha256"],
        expected_plan_run_id=values["expected_plan_run_id"],
        expected_run_manifest_root_sha256=values["expected_run_manifest_root_sha256"],
    )
    assert reconciled["state"] == "succeeded"
    assert reconciled["completed_chunks"] == 200


def test_worker_recovers_published_output_after_crash_before_receipt(
    runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, remote_root = runner
    values = _worker_values(module, remote_root)
    monkeypatch.setattr(
        module,
        "_prepare_q4_model",
        lambda _manifest, task, _records: _fake_model(module, task),
    )
    monkeypatch.setattr(module, "_infer_chunks", _write_fake_outputs(module, 200))
    write_terminal = module._write_terminal

    def crash_before_receipt(*_args, **_kwargs):
        raise SystemExit("fixture crash after output publish")

    monkeypatch.setattr(module, "_write_terminal", crash_before_receipt)
    with pytest.raises(SystemExit, match="fixture crash"):
        module.run_worker(**values)
    assert module._output_bundle_path(values["task_dir"], values["run_id"]).is_file()
    assert module._output_manifest_path(values["task_dir"], values["run_id"]).is_file()
    assert not module._phase_receipt_path(values["task_dir"]).exists()

    monkeypatch.setattr(module, "_write_terminal", write_terminal)
    recovered = module.run_worker(**values)
    assert recovered["state"] == "succeeded"
    assert recovered["output_root_sha256"]
