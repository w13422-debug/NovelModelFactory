from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "remote" / "mf0_qlora_runtime.py"


def _module():
    spec = importlib.util.spec_from_file_location("mf0_qlora_runtime_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _plan(*, phase: str = "train_qlora", resume: str | None = None) -> dict:
    value = {
        "schema": "model-factory-mf0-qlora-phase-plan/v1",
        "request_id": "request-test-001",
        "run_id": "run-test-001",
        "experiment_id": "experiment-test-001",
        "phase": phase,
        "attempt_no": 1,
        "execution_mode": "stepwise",
        "dataset": {
            "schema": "training-dataset-manifest/v1",
            "id": "dataset-test-001",
            "root_sha256": "1" * 64,
            "manifest_sha256": "7" * 64,
            "split_root_sha256": "8" * 64,
            "manifest_relpath": "datasets/test/manifest.json",
            "engine_jsonl_relpath": "datasets/test/train.jsonl",
            "engine_jsonl_sha256": "9" * 64,
            "validation_jsonl_relpath": "datasets/test/validation.jsonl",
            "validation_jsonl_sha256": "c" * 64,
            "dataset_info_relpath": "datasets/test/dataset_info.json",
            "dataset_info_sha256": "a" * 64,
        },
        "training_spec": {
            "id": "spec-test-001",
            "config_sha256": "2" * 64,
            "yaml_sha256": "b" * 64,
            "yaml_relpath": "experiments/test/llamafactory.yaml",
        },
        "base_model": {
            "repository": "Qwen/Qwen2.5-7B-Instruct",
            "revision": "3" * 40,
            "local_relpath": "models/base/qwen25",
        },
        "toolchain": {
            "toolchain_lock_sha256": "4" * 64,
            "llamafactory_revision": "5" * 40,
            "llama_cpp_revision": "6" * 40,
        },
        "paths": {
            "checkpoint_root": "experiments/test/checkpoints",
            "adapter_output": "experiments/test/adapter",
            "merged_output": "experiments/test/merged",
            "base_gguf": "experiments/test/base-f16.gguf",
            "base_quantized_gguf": "experiments/test/base-q4_k_m.gguf",
            "merged_gguf": "experiments/test/merged-f16.gguf",
            "quantized_gguf": "experiments/test/merged-q4_k_m.gguf",
            "smoke_output": "experiments/test/smoke.json",
        },
        "runtime": {
            "seed": 20260812,
            "world_size": 1,
            "distributed_mode": "none",
            "gguf_outtype": "f16",
            "quantization": "Q4_K_M",
            "smoke_prompt": "请提取这段中文小说的原子事实。",
            "smoke_tokens": 64,
            "resume_checkpoint_relpath": resume,
            "resume_checkpoint_manifest_root_sha256": None if resume is None else "d" * 64,
            "distributed_config_sha256": None,
        },
    }
    value["resume_fingerprint_sha256"] = _module()._resume_fingerprint(value)
    value["root_sha256"] = hashlib.sha256(_canonical(value)).hexdigest()
    return value


def _stage_inputs(tmp_path: Path, plan: dict, yaml_raw: bytes = b"model: test\n") -> None:
    manifest = {
        "schema": "training-dataset-manifest/v1",
        "purpose": "training",
        "members": [],
        "files": [],
        "root_sha256": plan["dataset"]["root_sha256"],
    }
    values = {
        plan["dataset"]["manifest_relpath"]: _canonical(manifest),
        plan["dataset"]["engine_jsonl_relpath"]: b'{"messages":[]}\n',
        plan["dataset"]["validation_jsonl_relpath"]: b'{"messages":[{"role":"user"}]}\n',
        plan["dataset"]["dataset_info_relpath"]: b"{}\n",
        plan["training_spec"]["yaml_relpath"]: yaml_raw,
    }
    for relpath, raw in values.items():
        path = tmp_path / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    plan["dataset"]["manifest_sha256"] = hashlib.sha256(
        values[plan["dataset"]["manifest_relpath"]]
    ).hexdigest()
    plan["dataset"]["engine_jsonl_sha256"] = hashlib.sha256(
        values[plan["dataset"]["engine_jsonl_relpath"]]
    ).hexdigest()
    plan["dataset"]["validation_jsonl_sha256"] = hashlib.sha256(
        values[plan["dataset"]["validation_jsonl_relpath"]]
    ).hexdigest()
    plan["dataset"]["dataset_info_sha256"] = hashlib.sha256(
        values[plan["dataset"]["dataset_info_relpath"]]
    ).hexdigest()
    plan["training_spec"]["yaml_sha256"] = hashlib.sha256(yaml_raw).hexdigest()
    plan["root_sha256"] = hashlib.sha256(
        _canonical({key: value for key, value in plan.items() if key != "root_sha256"})
    ).hexdigest()


def test_plan_is_strict_and_content_addressed(tmp_path: Path) -> None:
    module = _module()
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(_plan(), ensure_ascii=False), encoding="utf-8")

    loaded = module.load_plan(path)

    assert loaded["phase"] == "train_qlora"
    loaded["runtime"]["seed"] += 1
    path.write_text(json.dumps(loaded, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(module.RuntimeErrorContract, match="root hash"):
        module.load_plan(path)


def test_plan_receipt_identity_binds_remote_and_resume_contract(tmp_path: Path) -> None:
    module = _module()
    plan = _plan()
    identity = module._identity(plan, tmp_path / "jobs" / "task", "c" * 64)
    assert identity["request_id"] == plan["request_id"]
    assert identity["run_id"] == plan["run_id"]
    assert identity["execution_mode"] == "stepwise"
    assert identity["dataset_manifest_sha256"] == plan["dataset"]["manifest_sha256"]
    assert identity["split_root_sha256"] == plan["dataset"]["split_root_sha256"]
    assert identity["resume_fingerprint_sha256"] == plan["resume_fingerprint_sha256"]


def test_event_writer_redacts_secrets_and_projects_metrics(tmp_path: Path) -> None:
    module = _module()
    path = tmp_path / "events.jsonl"
    writer = module._EventWriter(path, "train_qlora")
    metrics = module._projection_metrics("{'loss': 1e-05, 'step': 42, 'epoch': -2.3E-4}")
    writer.emit(
        kind="log",
        message=(
            "Authorization: Bearer secret-value hf_abcdefghijklmnop "
            "WANDB_API_KEY=wandb-secret AWS_SECRET_ACCESS_KEY=aws-secret HF_TOKEN=hf-secret"
        ),
        stream="stdout",
        **metrics,
    )
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["sequence"] == 1
    assert payload["step"] == 42
    assert payload["loss"] == 1e-05
    assert payload["epoch"] == -2.3e-4
    assert "secret-value" not in payload["message"]
    assert "hf_abcdefghijklmnop" not in payload["message"]
    assert "wandb-secret" not in payload["message"]
    assert "aws-secret" not in payload["message"]
    assert "hf-secret" not in payload["message"]


def test_command_rejects_replaced_staged_input(tmp_path: Path) -> None:
    module = _module()
    plan = _plan()
    _stage_inputs(tmp_path, plan)
    (tmp_path / plan["dataset"]["engine_jsonl_relpath"]).write_text("tampered\n")
    with pytest.raises(module.RuntimeErrorContract, match="engine JSONL hash mismatch"):
        module._command_for(tmp_path, plan)


def test_plan_requires_validation_asset_and_rejects_replaced_validation(tmp_path: Path) -> None:
    module = _module()
    plan = _plan()
    del plan["dataset"]["validation_jsonl_sha256"]
    plan["root_sha256"] = hashlib.sha256(
        _canonical({key: value for key, value in plan.items() if key != "root_sha256"})
    ).hexdigest()
    path = tmp_path / "plan.json"
    path.write_bytes(_canonical(plan))
    with pytest.raises(module.RuntimeErrorContract, match="dataset identity"):
        module.load_plan(path)

    plan = _plan()
    _stage_inputs(tmp_path, plan)
    (tmp_path / plan["dataset"]["validation_jsonl_relpath"]).write_text("tampered\n")
    with pytest.raises(module.RuntimeErrorContract, match="validation JSONL hash mismatch"):
        module._command_for(tmp_path, plan)


def test_command_rejects_missing_validation_asset(tmp_path: Path) -> None:
    module = _module()
    plan = _plan()
    _stage_inputs(tmp_path, plan)
    (tmp_path / plan["dataset"]["validation_jsonl_relpath"]).unlink()
    with pytest.raises(module.RuntimeErrorContract, match="validation JSONL hash mismatch"):
        module._command_for(tmp_path, plan)


def test_resume_fingerprint_rejects_identity_drift(tmp_path: Path) -> None:
    module = _module()
    plan = _plan()
    plan["runtime"]["world_size"] = 2
    plan["root_sha256"] = hashlib.sha256(
        _canonical({key: value for key, value in plan.items() if key != "root_sha256"})
    ).hexdigest()
    path = tmp_path / "plan.json"
    path.write_bytes(_canonical(plan))
    with pytest.raises(module.RuntimeErrorContract, match="resume fingerprint"):
        module.load_plan(path)


def test_acquire_uses_snapshot_download_without_cli_entrypoint(tmp_path: Path) -> None:
    module = _module()
    plan = _plan(phase="acquire_base_model")
    _stage_inputs(tmp_path, plan)
    command, _environment = module._command_for(tmp_path, plan)
    assert command[1] == "-c"
    assert "snapshot_download" in command[2]
    assert "huggingface_cli" not in " ".join(command)


@pytest.mark.parametrize("value", ["../escape", "/absolute", "C:/drive", "has\\slash"])
def test_plan_rejects_unsafe_paths(tmp_path: Path, value: str) -> None:
    module = _module()
    plan = _plan()
    plan["paths"]["checkpoint_root"] = value
    without_root = {key: item for key, item in plan.items() if key != "root_sha256"}
    plan["root_sha256"] = hashlib.sha256(_canonical(without_root)).hexdigest()
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(module.RuntimeErrorContract, match="safe relative path"):
        module.load_plan(path)


def test_resume_only_allowed_for_training(tmp_path: Path) -> None:
    module = _module()
    plan = _plan(phase="merge_lora", resume="experiments/test/checkpoints/checkpoint-10")
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(module.RuntimeErrorContract, match="only valid for training"):
        module.load_plan(path)


def test_latest_checkpoint_requires_full_trainer_state(tmp_path: Path) -> None:
    module = _module()
    workspace = tmp_path
    checkpoint = workspace / "experiments" / "test" / "checkpoints" / "checkpoint-12"
    checkpoint.mkdir(parents=True)
    for name in (
        "trainer_state.json",
        "optimizer.pt",
        "scheduler.pt",
        "rng_state.pth",
        "adapter_config.json",
    ):
        (checkpoint / name).write_bytes(name.encode())

    assert module.latest_complete_checkpoint(workspace, _plan()) is None
    (checkpoint / "adapter_model.safetensors").write_bytes(b"adapter")
    result = module.latest_complete_checkpoint(workspace, _plan())

    assert result is not None
    assert result["step"] == 12
    assert len(result["manifest"]["files"]) == 6
    assert len(result["manifest"]["root_sha256"]) == 64


def test_latest_checkpoint_skips_higher_incomplete_generation(tmp_path: Path) -> None:
    module = _module()
    root = tmp_path / "experiments" / "test" / "checkpoints"
    for step in (11, 12):
        checkpoint = root / f"checkpoint-{step}"
        checkpoint.mkdir(parents=True)
        names = [
            "trainer_state.json",
            "optimizer.pt",
            "scheduler.pt",
            "rng_state.pth",
            "adapter_config.json",
            "adapter_model.safetensors",
        ]
        if step == 12:
            names.remove("optimizer.pt")
        for name in names:
            (checkpoint / name).write_bytes(f"{step}:{name}".encode())

    result = module.latest_complete_checkpoint(tmp_path, _plan())

    assert result is not None
    assert result["step"] == 11


def test_resume_command_requires_checkpoint_in_derived_yaml(tmp_path: Path) -> None:
    module = _module()
    plan = _plan(resume="experiments/test/checkpoints/checkpoint-11")
    checkpoint = tmp_path / plan["runtime"]["resume_checkpoint_relpath"]
    checkpoint.mkdir(parents=True)
    for name in (
        "trainer_state.json",
        "optimizer.pt",
        "scheduler.pt",
        "rng_state.pth",
        "adapter_config.json",
        "adapter_model.safetensors",
    ):
        (checkpoint / name).write_bytes(name.encode())
    manifest = module._checkpoint_manifest(checkpoint)
    assert manifest is not None
    plan["runtime"]["resume_checkpoint_manifest_root_sha256"] = manifest["root_sha256"]
    plan["resume_fingerprint_sha256"] = module._resume_fingerprint(plan)
    plan["root_sha256"] = hashlib.sha256(
        _canonical({key: value for key, value in plan.items() if key != "root_sha256"})
    ).hexdigest()
    yaml = tmp_path / plan["training_spec"]["yaml_relpath"]
    _stage_inputs(tmp_path, plan, b"model_name_or_path: base\n")

    with pytest.raises(module.RuntimeErrorContract, match="explicitly bind"):
        module._command_for(tmp_path, plan)

    yaml.write_text(
        "model_name_or_path: base\nresume_from_checkpoint: "
        + json.dumps(str(checkpoint), ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
    plan["training_spec"]["yaml_sha256"] = hashlib.sha256(yaml.read_bytes()).hexdigest()
    command, _environment = module._command_for(tmp_path, plan)
    assert command[1] == "train"

    (checkpoint / "optimizer.pt").write_bytes(b"replaced after plan freeze")
    plan["training_spec"]["yaml_sha256"] = hashlib.sha256(yaml.read_bytes()).hexdigest()
    with pytest.raises(module.RuntimeErrorContract, match="frozen manifest root"):
        module._command_for(tmp_path, plan)


def test_commands_use_unquantized_merge_and_single_gguf_quantization(tmp_path: Path) -> None:
    module = _module()
    plans = {phase: _plan(phase=phase) for phase in ("merge_lora", "convert_gguf", "quantize_gguf")}
    for plan in plans.values():
        _stage_inputs(tmp_path, plan)
    merge, environment = module._command_for(tmp_path, plans["merge_lora"])
    convert, _ = module._command_for(tmp_path, plans["convert_gguf"])
    quantize, _ = module._command_for(tmp_path, plans["quantize_gguf"])

    assert Path(merge[0]).name == "llamafactory-cli"
    assert merge[1] == "export"
    assert environment == {"USE_V1": "0"}
    assert "models\\base\\qwen25" not in " ".join(quantize)
    assert "merged-f16.gguf" in " ".join(quantize)
    assert quantize[-1] == "Q4_K_M"
    assert quantize.count("Q4_K_M") == 2
    assert "base-q4_k_m.gguf" in " ".join(quantize)
    assert "merged" in " ".join(convert)
