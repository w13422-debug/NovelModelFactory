from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any


CONFIG_DIR = Path(__file__).resolve().parent / "config"
PROMPT_DIR = Path(__file__).resolve().parent / "prompts"
RESPONSE_SCHEMA_PATH = CONFIG_DIR / "book-atom-candidate.v1.schema.json"
STRUCTURE_POLICY_PATH = CONFIG_DIR / "selection-structure-policy.v1.json"
PROMPT_PATH = PROMPT_DIR / "book-atom-extraction.v2.txt"
GOLD_POLICY_PATH = CONFIG_DIR / "model-selection-gold-policy.v1.json"
TRAINING_DATASET_SCHEMA = "training-dataset-manifest/v1"
TRAINING_DATASET_SPLIT_ROOT_SCHEMA = "training-dataset-split-root/v1"
QLORA_PHASES = (
    "acquire_base_model",
    "prepare_base_gguf",
    "train_qlora",
    "merge_lora",
    "convert_gguf",
    "quantize_gguf",
    "gguf_smoke",
)


class Mf0ContractError(RuntimeError):
    """Raised when a frozen MF-0 contract is missing or internally inconsistent."""


def _load_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise Mf0ContractError(f"cannot load MF-0 contract {path.name}: {error}") from error
    if not isinstance(payload, dict):
        raise Mf0ContractError(f"MF-0 contract must be an object: {path.name}")
    return payload


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_structure_policy() -> dict[str, Any]:
    payload = _load_json(STRUCTURE_POLICY_PATH)
    if payload.get("schema") != "model-factory-mf0-selection-structure-policy/v1":
        raise Mf0ContractError("selection structure policy schema mismatch")
    algorithm_id = payload.get("algorithm_id")
    if not isinstance(algorithm_id, str) or not algorithm_id:
        raise Mf0ContractError("selection structure policy algorithm_id is missing")
    return payload


def preflight_runner_path() -> Path:
    frozen_root = getattr(sys, "_MEIPASS", None)
    candidates = []
    if frozen_root:
        candidates.append(Path(frozen_root) / "remote" / "mf0_preflight.py")
    candidates.append(
        Path(__file__).resolve().parents[3] / "scripts" / "remote" / "mf0_preflight.py"
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise Mf0ContractError("packaged AutoDL preflight runner is missing")


def toolchain_lock_path() -> Path:
    """Locate the immutable Linux bootstrap lock in source or a frozen bundle."""

    frozen_root = getattr(sys, "_MEIPASS", None)
    candidates = []
    if frozen_root:
        candidates.append(Path(frozen_root) / "mf0" / "config" / "toolchain-lock.v1.json")
    candidates.append(CONFIG_DIR / "toolchain-lock.v1.json")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise Mf0ContractError("packaged MF-0 toolchain lock is missing")


def python_requirements_lock_path() -> Path:
    """Locate the hash-locked Linux Python dependency closure."""

    frozen_root = getattr(sys, "_MEIPASS", None)
    candidates = []
    if frozen_root:
        candidates.append(
            Path(frozen_root) / "model_factory" / "mf0" / "config" / "python-requirements.lock.txt"
        )
    candidates.append(CONFIG_DIR / "python-requirements.lock.txt")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise Mf0ContractError("packaged MF-0 Python requirements lock is missing")


def toolchain_bootstrap_runner_path() -> Path:
    """Locate the fixed, Linux-only toolchain bootstrap runner."""

    frozen_root = getattr(sys, "_MEIPASS", None)
    candidates = []
    if frozen_root:
        candidates.append(Path(frozen_root) / "remote" / "mf0_toolchain_bootstrap.py")
    candidates.append(
        Path(__file__).resolve().parents[3] / "scripts" / "remote" / "mf0_toolchain_bootstrap.py"
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise Mf0ContractError("packaged MF-0 toolchain bootstrap runner is missing")


def base_inference_runner_path() -> Path:
    """Locate the fixed Linux runner used for the one-time MF-0 base A/B."""

    frozen_root = getattr(sys, "_MEIPASS", None)
    candidates = []
    if frozen_root:
        candidates.append(Path(frozen_root) / "remote" / "mf0_base_inference.py")
    candidates.append(
        Path(__file__).resolve().parents[3] / "scripts" / "remote" / "mf0_base_inference.py"
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise Mf0ContractError("packaged MF-0 base inference runner is missing")


def qlora_runtime_runner_path() -> Path:
    """Locate the fixed Linux MF-5/MF-6A QLoRA runtime runner.

    The runner is an immutable input to every remote phase receipt; callers
    must hash this exact file rather than accepting a runner supplied by a
    remote host or API client.
    """

    frozen_root = getattr(sys, "_MEIPASS", None)
    candidates = []
    if frozen_root:
        candidates.append(Path(frozen_root) / "remote" / "mf0_qlora_runtime.py")
    candidates.append(
        Path(__file__).resolve().parents[3] / "scripts" / "remote" / "mf0_qlora_runtime.py"
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise Mf0ContractError("packaged MF-0 QLoRA runtime runner is missing")


def load_model_lock() -> dict[str, Any]:
    payload = _load_json(CONFIG_DIR / "model-candidates.lock.json")
    if payload.get("schema") != "model-factory-mf0-model-lock/v1":
        raise Mf0ContractError("unsupported model lock schema")
    if payload.get("language") != "zh-CN":
        raise Mf0ContractError("MF-0 is permanently Chinese-novel-only")
    if payload.get("capability") != "book_atom_extraction":
        raise Mf0ContractError("unexpected MF-0 capability")
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or len(candidates) != 2:
        raise Mf0ContractError("MF-0 requires exactly two one-time selection candidates")
    ids = {item.get("id") for item in candidates if isinstance(item, dict)}
    required = {payload.get("default_candidate_id"), payload.get("challenger_candidate_id")}
    if ids != required or None in ids:
        raise Mf0ContractError("model candidate ids do not match the frozen roles")
    for item in candidates:
        revision = item.get("revision")
        if not isinstance(revision, str) or len(revision) != 40:
            raise Mf0ContractError(
                f"candidate revision is not an immutable commit: {item.get('id')}"
            )
    return payload


def load_toolchain_lock() -> dict[str, Any]:
    """Load the fixed Linux bootstrap toolchain and bind it to the model lock."""

    payload = _load_json(toolchain_lock_path())
    if payload.get("schema") != "model-factory-mf0-toolchain-lock/v1":
        raise Mf0ContractError("unsupported toolchain lock schema")
    if payload.get("language") != "zh-CN" or payload.get("capability") != "book_atom_extraction":
        raise Mf0ContractError("toolchain lock is outside the permanent MF-0 scope")
    if payload.get("platform") != "linux":
        raise Mf0ContractError("MF-0 toolchain bootstrap is Linux-only")
    runtime = payload.get("runtime")
    if not isinstance(runtime, dict):
        raise Mf0ContractError("toolchain runtime lock is missing")
    python_runtime = runtime.get("python")
    cuda_runtime = runtime.get("cuda")
    requirements = runtime.get("requirements_lock")
    required_packages = runtime.get("required_packages")
    if python_runtime != {"implementation": "CPython", "major_minor": "3.11"}:
        raise Mf0ContractError("toolchain Python runtime is not frozen")
    if cuda_runtime != {
        "toolkit_major_minor": "12.4",
        "torch_runtime_major_minor": "12.4",
    }:
        raise Mf0ContractError("toolchain CUDA runtime is not frozen")
    if (
        not isinstance(requirements, dict)
        or requirements.get("filename") != "python-requirements.lock.txt"
        or requirements.get("sha256") != sha256_file(python_requirements_lock_path())
        or requirements.get("install_arguments") != ["--require-hashes"]
        or requirements.get("python_platform") != "x86_64-manylinux_2_28"
    ):
        raise Mf0ContractError("toolchain Python requirements lock is invalid")
    expected_packages = {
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
    if required_packages != expected_packages:
        raise Mf0ContractError("toolchain required package versions are not frozen")
    components = payload.get("components")
    if not isinstance(components, dict):
        raise Mf0ContractError("toolchain lock components must be an object")
    model_toolchain = load_model_lock()["toolchain"]
    expected_actions = {
        "llama_factory": "clone_clean_checkout_and_editable_install",
        "llama_cpp": "clone_clean_checkout_and_cmake_build",
        "ms_swift_fallback": "record_only_not_installed",
        "lighteval_sidecar": "record_only_not_installed",
    }
    if set(components) != set(expected_actions):
        raise Mf0ContractError("toolchain lock has an unexpected component set")
    for name, expected_action in expected_actions.items():
        component = components.get(name)
        model_component = model_toolchain.get(name)
        if not isinstance(component, dict) or not isinstance(model_component, dict):
            raise Mf0ContractError(f"toolchain component is invalid: {name}")
        if component.get("repository") != model_component.get("repository"):
            raise Mf0ContractError(f"toolchain repository differs from model lock: {name}")
        if component.get("revision") != model_component.get("revision"):
            raise Mf0ContractError(f"toolchain revision differs from model lock: {name}")
        clone_url = component.get("clone_url")
        revision = component.get("revision")
        if not isinstance(clone_url, str) or not clone_url.startswith("https://"):
            raise Mf0ContractError(f"toolchain clone URL is invalid: {name}")
        if not isinstance(revision, str) or len(revision) != 40:
            raise Mf0ContractError(f"toolchain revision is not immutable: {name}")
        if component.get("action") != expected_action:
            raise Mf0ContractError(f"toolchain action is invalid: {name}")
    return payload


def load_selection_gate() -> dict[str, Any]:
    payload = _load_json(CONFIG_DIR / "model-selection-gate.v1.json")
    if payload.get("schema") != "model-factory-mf0-selection-gate/v1":
        raise Mf0ContractError("unsupported selection gate schema")
    if payload.get("state") != "preregistered":
        raise Mf0ContractError("model selection gate must be preregistered")
    if payload.get("partition") != "model_selection":
        raise Mf0ContractError("model selection gate has the wrong partition")
    if payload.get("training_eligibility") != "never":
        raise Mf0ContractError("model-selection works must never become training data")
    if payload.get("raw_output_contract") != "book-atom-candidate/v1":
        raise Mf0ContractError("model-selection gate has the wrong raw output contract")
    return payload


def load_gold_policy() -> dict[str, Any]:
    payload = _load_json(GOLD_POLICY_PATH)
    if payload.get("schema") != "model-factory-mf0-selection-gold-policy/v1":
        raise Mf0ContractError("unsupported model-selection Gold policy schema")
    if payload.get("state") != "preregistered":
        raise Mf0ContractError("model-selection Gold policy must be preregistered")
    if (
        payload.get("language") != "zh-CN"
        or payload.get("capability") != "book_atom_extraction"
        or payload.get("partition") != "model_selection"
        or payload.get("training_eligibility") != "never"
        or payload.get("authority_kind") != "human_local"
        or payload.get("record_contract") != "book-atom-candidate/v1"
        or payload.get("record_items") != "0..N"
        or payload.get("empty_record_requires_explicit_approval") is not True
    ):
        raise Mf0ContractError("model-selection Gold policy scope is invalid")
    binder = payload.get("binder")
    if (
        not isinstance(binder, dict)
        or binder.get("version") != "mf0-selection-gold-binder/v1"
        or binder.get("allowed_methods") != ["exact_unique", "manual"]
        or binder.get("required_state") != "resolved"
        or binder.get("coordinate_space") != "decoded_source_unicode_codepoint_v1"
        or binder.get("quote_scope") != "one_frozen_input_paragraph"
    ):
        raise Mf0ContractError("model-selection Gold binder policy is invalid")
    importance = payload.get("importance")
    if (
        not isinstance(importance, dict)
        or importance.get("values") != ["critical", "normal"]
        or importance.get("default_critical_kinds")
        != [
            "decision",
            "promise",
            "concealment",
            "setup",
            "foreshadow",
            "payoff",
            "relationship_change",
            "hook",
            "climax",
        ]
        or importance.get("normal_override_requires_reason") is not True
    ):
        raise Mf0ContractError("model-selection Gold importance policy is invalid")
    return payload


def current_selection_contract_hashes() -> dict[str, str]:
    return {
        "model_lock": sha256_file(CONFIG_DIR / "model-candidates.lock.json"),
        "selection_gate": sha256_file(CONFIG_DIR / "model-selection-gate.v1.json"),
        "response_schema": sha256_file(RESPONSE_SCHEMA_PATH),
        "prompt": sha256_file(PROMPT_PATH),
        "structure_policy": sha256_file(STRUCTURE_POLICY_PATH),
    }


def current_base_inference_contract_hashes() -> dict[str, str]:
    """Return every immutable input that a formal base-model run must bind."""

    return {
        **current_selection_contract_hashes(),
        "toolchain_lock": sha256_file(toolchain_lock_path()),
        "base_inference_runner": sha256_file(base_inference_runner_path()),
    }


def current_qlora_runtime_contract_hashes() -> dict[str, str]:
    """Return the immutable inputs required by MF-5/MF-6A remote phases."""

    return {
        "model_lock": sha256_file(CONFIG_DIR / "model-candidates.lock.json"),
        "toolchain_lock": sha256_file(toolchain_lock_path()),
        "qlora_runtime_runner": sha256_file(qlora_runtime_runner_path()),
    }


def mf0_plan_summary() -> dict[str, Any]:
    lock = load_model_lock()
    gate = load_selection_gate()
    toolchain_lock = load_toolchain_lock()
    gold_policy = load_gold_policy()
    return {
        "stage": "MF-0F",
        "status": "preparing_real_validation",
        "language": lock["language"],
        "capability": lock["capability"],
        "default_candidate_id": lock["default_candidate_id"],
        "challenger_candidate_id": lock["challenger_candidate_id"],
        "candidates": [
            {
                "id": item["id"],
                "role": item["role"],
                "repository": item["repository"],
                "revision": item["revision"],
                "thinking": item["thinking"],
            }
            for item in lock["candidates"]
        ],
        "toolchain": lock["toolchain"],
        "toolchain_bootstrap": {
            "platform": toolchain_lock["platform"],
            "remote_root": toolchain_lock["remote_root"],
            "runtime": toolchain_lock["runtime"],
            "components": {
                name: {
                    "repository": component["repository"],
                    "revision": component["revision"],
                    "action": component["action"],
                }
                for name, component in toolchain_lock["components"].items()
            },
        },
        "selection_policy": {
            "policy_id": gate["policy_id"],
            "state": gate["state"],
            "raw_output_contract": gate["raw_output_contract"],
            "minimum_works": gate["minimum_works"],
            "minimum_chunks": gate["minimum_chunks"],
            "maximum_chunks": gate["maximum_chunks"],
            "training_eligibility": gate["training_eligibility"],
        },
        "gold_policy": {
            "state": gold_policy["state"],
            "record_contract": gold_policy["record_contract"],
            "authority_kind": gold_policy["authority_kind"],
            "binder_version": gold_policy["binder"]["version"],
            "training_eligibility": gold_policy["training_eligibility"],
        },
        "contract_hashes": {
            "model_lock_sha256": sha256_file(CONFIG_DIR / "model-candidates.lock.json"),
            "selection_gate_sha256": sha256_file(CONFIG_DIR / "model-selection-gate.v1.json"),
            "response_schema_sha256": sha256_file(RESPONSE_SCHEMA_PATH),
            "prompt_sha256": sha256_file(PROMPT_PATH),
            "gold_policy_sha256": sha256_file(GOLD_POLICY_PATH),
            "preflight_runner_sha256": sha256_file(preflight_runner_path()),
            "toolchain_lock_sha256": sha256_file(toolchain_lock_path()),
            "python_requirements_lock_sha256": sha256_file(python_requirements_lock_path()),
            "toolchain_bootstrap_runner_sha256": sha256_file(toolchain_bootstrap_runner_path()),
            "base_inference_runner_sha256": sha256_file(base_inference_runner_path()),
            "qlora_runtime_runner_sha256": sha256_file(qlora_runtime_runner_path()),
        },
    }
