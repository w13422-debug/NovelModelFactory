from __future__ import annotations

import hashlib
import json
import shlex
from pathlib import Path

import paramiko

from model_factory.autodl.profiles import AutoDLError, RemoteProfile
from model_factory.autodl.remote_tasks import remote_runtime_paths
from model_factory.autodl.ssh import ExecResult, HostKeyProbe, verify_known_host
from model_factory.autodl.preflight import _canonical_sha256, _expected_network_scope
from model_factory.mf0.contracts import load_toolchain_lock


class FakeCredentialStore:
    def __init__(self) -> None:
        self.secrets: dict[str, str] = {}
        self.get_calls = 0

    def put(self, profile_id: str, secret: str) -> str:
        reference = f"fake:{profile_id}"
        self.secrets[reference] = secret
        return reference

    def get(self, credential_ref: str) -> str:
        self.get_calls += 1
        try:
            return self.secrets[credential_ref]
        except KeyError as error:
            raise AutoDLError("credential_missing", "fake credential missing") from error

    def delete(self, credential_ref: str) -> None:
        self.secrets.pop(credential_ref, None)


class FakeRemoteSession:
    def __init__(self, backend: "FakeSshBackend") -> None:
        self.backend = backend
        self.closed = False

    def read_bytes(self, path: str) -> bytes:
        if path not in self.backend.remote_files:
            raise AutoDLError("remote_unknown", "fixture file missing")
        data = self.backend.remote_files[path]
        if self.backend.remote_read_mutation:
            return self.backend.remote_read_mutation(path, data)
        return data

    def stat_size(self, path: str) -> int:
        if path not in self.backend.remote_files:
            raise AutoDLError("remote_unknown", "fixture file missing")
        return len(self.backend.remote_files[path])

    def read_range(self, path: str, offset: int, length: int) -> bytes:
        if path not in self.backend.remote_files:
            raise AutoDLError("remote_unknown", "fixture file missing")
        return self.backend.remote_files[path][offset : offset + length]

    def exists(self, path: str, *, after_launch: bool = False) -> bool:
        del after_launch
        if self.backend.disconnect_on_exists_after_submit and self.backend.bootstrap_tasks:
            raise OSError("fixture SFTP disconnected after submit")
        return path in self.backend.remote_files or path in self.backend.remote_dirs

    def mkdir_p(self, path: str) -> None:
        self.backend.remote_dirs.add(path)

    def write_exclusive(self, path: str, data: bytes) -> None:
        if path in self.backend.remote_files:
            raise AutoDLError("remote_write_conflict", "fixture remote file exists")
        if self.backend.remote_write_mutation:
            data = self.backend.remote_write_mutation(path, data)
        self.backend.remote_files[path] = data

    def run(self, command: str, *, timeout: float) -> ExecResult:
        del timeout
        self.backend.commands.append(command)
        arguments = shlex.split(command)
        if len(arguments) >= 3 and arguments[2] == "submit":
            if Path(arguments[1]).name == "mf0_qlora_runtime.py":
                return self._run_qlora_submit(arguments)
            if self.backend.disconnect_before_bootstrap_submit:
                raise AutoDLError(
                    "remote_unknown", "fixture transport lost before remote submit execution"
                )
            return self._run_bootstrap_submit(arguments)
        if len(arguments) >= 3 and arguments[2] == "reconcile":
            if Path(arguments[1]).name == "mf0_qlora_runtime.py":
                return self._run_qlora_reconcile(arguments)
            return self._run_bootstrap_reconcile(arguments)
        if self.backend.disconnect_after_launch:
            raise AutoDLError("remote_unknown", "fixture disconnected")
        run_id = arguments[arguments.index("--run-id") + 1]
        phase = arguments[arguments.index("--phase") + 1]
        output = arguments[arguments.index("--output") + 1]
        runner = arguments[1]
        receipt = {
            "schema": "model-factory-autodl-preflight/v1",
            "run_id": run_id,
            "phase": phase,
            "status": "pass" if self.backend.preflight_passes else "fail",
            "generated_at": "2026-08-12T00:00:00+00:00",
            "runner_sha256": hashlib.sha256(self.backend.remote_files[runner]).hexdigest(),
            "failures": [] if self.backend.preflight_passes else ["fixture_environment_failure"],
        }
        scope, required_by_id = _expected_network_scope(phase)
        presentations = {
            "git.llama_factory.revision": (
                "git_revision",
                "https://github.com",
                "/hiyouga/LLaMA-Factory.git/info/refs?service=git-upload-pack",
            ),
            "git.llama_cpp.revision": (
                "git_revision",
                "https://github.com",
                "/ggml-org/llama.cpp.git/info/refs?service=git-upload-pack",
            ),
            "pypi.cmake.version": (
                "pypi_wheel_download",
                "https://pypi.org",
                "/pypi/{package}/{version}/json -> files.pythonhosted.org/{wheel}",
            ),
            "hf.qwen25_7b.revision": (
                "hf_revision",
                "https://huggingface.co",
                "/Qwen/Qwen2.5-7B-Instruct/resolve/{revision}/config.json",
            ),
            "hf.qwen3_8b.revision": (
                "hf_revision",
                "https://huggingface.co",
                "/Qwen/Qwen3-8B/resolve/{revision}/config.json",
            ),
        }
        checks = []
        for resource in scope["resources"]:
            check_id = resource["id"]
            kind, origin, path_template = presentations[check_id]
            checks.append(
                {
                    "id": check_id,
                    "kind": kind,
                    "required": required_by_id[check_id],
                    "origin": origin,
                    "path_template": path_template,
                    "resource_sha256": resource["resource_sha256"],
                    "status": "pass",
                    "failed_stage": None,
                    "stages": {
                        name: {"status": "pass", "error_code": None}
                        for name in ("configuration", "dns", "tcp", "tls", "http_semantic")
                    },
                }
            )
        receipt["network"] = {
            "schema": "model-factory-network-preflight/v1",
            "phase": phase,
            "scope": scope,
            "scope_sha256": _canonical_sha256(scope),
            "status": "pass",
            "checks": checks,
            "error_code": None,
        }
        if phase == "training":
            lock_path = arguments[arguments.index("--toolchain-lock") + 1]
            lock = json.loads(self.backend.remote_files[lock_path].decode("utf-8"))
            requirements_path = arguments[arguments.index("--requirements-lock") + 1]
            expected_requirements_hash = arguments[
                arguments.index("--expected-requirements-lock-sha256") + 1
            ]
            workspace = arguments[arguments.index("--workspace") + 1]
            factory_dir = arguments[arguments.index("--llama-factory-dir") + 1]
            cpp_dir = arguments[arguments.index("--llama-cpp-dir") + 1]
            factory_cli = arguments[arguments.index("--llamafactory-cli") + 1]
            llama_cli = arguments[arguments.index("--llama-cli") + 1]
            python = arguments[0]
            required_versions = {
                **lock["runtime"]["required_packages"],
                "safetensors": "0.8.0",
            }
            cmake = f"{Path(python).parent.as_posix()}/cmake"

            def command(executable: str, argv: list[str], stdout: str = "fixture") -> dict:
                return {
                    "available": True,
                    "executable": executable,
                    "argv": argv,
                    "exit_code": 0,
                    "stdout": stdout,
                    "stderr": "",
                }

            receipt.update(
                {
                    "platform": {
                        "system": "Linux",
                        "release": "fixture-linux",
                        "machine": "x86_64",
                        "python": "3.11.11",
                    },
                    "workspace": {
                        "path": workspace,
                        "free_bytes": 200 * 1024**3,
                        "total_bytes": 400 * 1024**3,
                    },
                    "environment": {
                        "cuda_visible_devices": "0",
                        "virtual_env": None,
                        "conda_prefix": None,
                    },
                    "nvidia_smi": command(
                        "/usr/bin/nvidia-smi",
                        ["nvidia-smi", "--query-gpu=fixture"],
                        "0, Fixture GPU, GPU-fixture, 570.0, 24576",
                    ),
                    "tools": {
                        name: command(
                            cmake if name == "cmake" else f"/usr/bin/{name}",
                            [cmake if name == "cmake" else name, "--version"],
                        )
                        for name in ("git", "tmux", "nvcc", "gcc", "cmake")
                    },
                    "python_packages": {
                        name: {
                            "version": version,
                            "importable": True,
                            "module_version": version,
                        }
                        for name, version in required_versions.items()
                    },
                    "torch_runtime": {
                        "importable": True,
                        "version": "2.6.0",
                        "cuda_version": "12.4",
                        "cuda_available": True,
                        "devices": [
                            {
                                "index": 0,
                                "name": "Fixture GPU",
                                "total_memory_bytes": 24 * 1024**3,
                                "compute_capability": "8.9",
                            }
                        ],
                    },
                    "pip_freeze": command(
                        python,
                        [python, "-m", "pip", "freeze"],
                        "\n".join(
                            f"{name}=={version}" for name, version in required_versions.items()
                        ),
                    ),
                }
            )
            receipt["tools"]["nvcc"]["toolkit_major_minor"] = self.backend.nvcc_toolkit_major_minor
            receipt["toolchain"] = {
                "lock_sha256": hashlib.sha256(self.backend.remote_files[lock_path]).hexdigest(),
                "expected_lock_sha256": hashlib.sha256(
                    self.backend.remote_files[lock_path]
                ).hexdigest(),
                "runner_embedded_lock_sha256": hashlib.sha256(
                    self.backend.remote_files[lock_path]
                ).hexdigest(),
                "status": "pass" if self.backend.preflight_passes else "fail",
                "requirements_lock": {
                    "status": "pass",
                    "path": requirements_path,
                    "sha256": hashlib.sha256(
                        self.backend.remote_files[requirements_path]
                    ).hexdigest(),
                    "expected_sha256": expected_requirements_hash,
                    "runner_embedded_sha256": expected_requirements_hash,
                },
                "checkouts": {
                    "llama_factory": {
                        "path": factory_dir,
                        "expected_revision": lock["components"]["llama_factory"]["revision"],
                        "actual_revision": lock["components"]["llama_factory"]["revision"],
                        "clean": True,
                        "status": "pass",
                    },
                    "llama_cpp": {
                        "path": cpp_dir,
                        "expected_revision": lock["components"]["llama_cpp"]["revision"],
                        "actual_revision": lock["components"]["llama_cpp"]["revision"],
                        "clean": True,
                        "status": "pass",
                    },
                    "ms_swift_fallback": {"status": "not_requested"},
                    "lighteval_sidecar": {"status": "not_requested"},
                },
            }
            receipt["training_clis"] = {
                "status": "pass" if self.backend.preflight_passes else "fail",
                "checks": {
                    "llamafactory_cli": command(factory_cli, [factory_cli, "--help"]),
                    "llamafactory_train": command(factory_cli, [factory_cli, "train", "--help"]),
                    "llamafactory_export": command(factory_cli, [factory_cli, "export", "--help"]),
                    "llamafactory_import": command(
                        python,
                        [python, "-c", "import llamafactory"],
                        f"{factory_dir}/src/llamafactory/__init__.py",
                    ),
                    "llama_cli": {
                        **command(llama_cli, [llama_cli, "--version"]),
                        "expected_revision": lock["components"]["llama_cpp"]["revision"],
                        "reported_revision_tokens": [
                            lock["components"]["llama_cpp"]["revision"][:12]
                        ],
                    },
                },
            }
        if self.backend.receipt_mutation:
            self.backend.receipt_mutation(receipt)
        self.backend.remote_files[output] = (
            json.dumps(receipt, ensure_ascii=False, sort_keys=True) + "\n"
        ).encode("utf-8")
        return ExecResult(
            exit_code=0 if self.backend.preflight_passes else 2,
            stdout=(output + "\n").encode(),
            stderr=b"",
        )

    @staticmethod
    def _canonical(payload: dict) -> bytes:
        return (
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode("utf-8")

    @staticmethod
    def _canonical_object(payload: dict) -> bytes:
        return json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")

    def _qlora_identity(self, arguments: list[str]) -> tuple[dict, dict, str]:
        task_dir = arguments[arguments.index("--task-dir") + 1]
        plan_path = arguments[arguments.index("--plan") + 1]
        expected_plan_sha = arguments[arguments.index("--expected-plan-sha256") + 1]
        expected_runner_sha = arguments[arguments.index("--expected-runner-sha256") + 1]
        plan_raw = self.backend.remote_files[plan_path]
        assert hashlib.sha256(plan_raw).hexdigest() == expected_plan_sha
        runner_path = arguments[1]
        assert (
            hashlib.sha256(self.backend.remote_files[runner_path]).hexdigest()
            == expected_runner_sha
        )
        plan = json.loads(plan_raw.decode("utf-8"))
        tmux_session = (
            "nmf-qlora-"
            + hashlib.sha256(
                f"{plan['experiment_id']}:{plan['phase']}:{plan['attempt_no']}".encode()
            ).hexdigest()[:20]
        )
        identity = {
            "request_id": plan["request_id"],
            "run_id": plan["run_id"],
            "experiment_id": plan["experiment_id"],
            "phase": plan["phase"],
            "attempt_no": plan["attempt_no"],
            "execution_mode": plan["execution_mode"],
            "task_dir": task_dir,
            "plan_sha256": expected_plan_sha,
            "plan_root_sha256": plan["root_sha256"],
            "runner_sha256": expected_runner_sha,
            "toolchain_lock_sha256": plan["toolchain"]["toolchain_lock_sha256"],
            "dataset_manifest_sha256": plan["dataset"]["manifest_sha256"],
            "dataset_root_sha256": plan["dataset"]["root_sha256"],
            "split_root_sha256": plan["dataset"]["split_root_sha256"],
            "training_config_sha256": plan["training_spec"]["config_sha256"],
            "training_yaml_sha256": plan["training_spec"]["yaml_sha256"],
            "resume_fingerprint_sha256": plan["resume_fingerprint_sha256"],
            "tmux_session": tmux_session,
        }
        return plan, identity, task_dir

    def _run_qlora_submit(self, arguments: list[str]) -> ExecResult:
        plan, identity, task_dir = self._qlora_identity(arguments)
        state = self.backend.qlora_submit_state
        receipt = {
            "schema": "model-factory-autodl-submission/v1",
            **identity,
            "state": state,
            "created_at": "2026-08-12T00:00:00Z",
        }
        if state == "failed":
            receipt["error"] = "fixture_qlora_submit_failed"
        if self.backend.qlora_submission_mutation:
            self.backend.qlora_submission_mutation(receipt)
        raw = self._canonical(receipt)
        if not self.backend.qlora_omit_submission_receipt:
            self.backend.remote_files[f"{task_dir}/receipts/submission.json"] = raw
        if state != "failed":
            self.backend.qlora_tasks[task_dir] = {"plan": plan, "identity": identity}
        return ExecResult(exit_code=2 if state == "failed" else 0, stdout=raw, stderr=b"")

    def _qlora_artifact_manifest(self, plan: dict) -> dict:
        roles_by_phase = {
            "acquire_base_model": ["base_hf"],
            "prepare_base_gguf": ["base_gguf_f16_bf16"],
            "train_qlora": ["adapter"],
            "merge_lora": ["merged_hf"],
            "convert_gguf": ["merged_gguf_f16_bf16"],
            "quantize_gguf": ["base_gguf_q4_k_m", "merged_gguf_q4_k_m"],
            "gguf_smoke": ["smoke_output"],
        }
        file_roles = {
            "base_gguf_f16_bf16",
            "merged_gguf_f16_bf16",
            "base_gguf_q4_k_m",
            "merged_gguf_q4_k_m",
            "smoke_output",
        }
        artifacts = []
        for role in roles_by_phase[plan["phase"]]:
            relpath = f"experiments/{plan['experiment_id']}/outputs/{role}"
            content = f"fixture:{plan['phase']}:{role}".encode("utf-8")
            if role in file_roles:
                digest = hashlib.sha256(content).hexdigest()
                artifacts.append(
                    {
                        "role": role,
                        "relpath": relpath,
                        "kind": "file",
                        "size": len(content),
                        "sha256": digest,
                        "files": None,
                    }
                )
                self.backend.remote_files[f"/root/.novel-model-factory/{relpath}"] = content
            else:
                member = {
                    "path": "model.safetensors",
                    "size": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
                digest = hashlib.sha256(self._canonical_object({"files": [member]})).hexdigest()
                artifacts.append(
                    {
                        "role": role,
                        "relpath": relpath,
                        "kind": "directory",
                        "size": len(content),
                        "sha256": digest,
                        "files": [member],
                    }
                )
        manifest = {
            "schema": "model-factory-mf0-runtime-artifact-manifest/v1",
            "experiment_id": plan["experiment_id"],
            "phase": plan["phase"],
            "plan_root_sha256": plan["root_sha256"],
            "artifacts": artifacts,
        }
        manifest["root_sha256"] = hashlib.sha256(self._canonical_object(manifest)).hexdigest()
        return manifest

    def _run_qlora_reconcile(self, arguments: list[str]) -> ExecResult:
        _plan, identity, task_dir = self._qlora_identity(arguments)
        task = self.backend.qlora_tasks.get(task_dir)
        if task is None:
            payload = {
                "schema": "model-factory-mf0-qlora-reconcile/v1",
                "state": "remote_lost",
                "phase_receipt": None,
                "checkpoint": None,
            }
            return ExecResult(exit_code=0, stdout=self._canonical(payload), stderr=b"")
        state = self.backend.qlora_reconcile_state
        phase_receipt = None
        if state in {"succeeded", "failed"}:
            phase_receipt = {
                "schema": "nmf-phase-receipt/v1",
                **identity,
                "state": state,
                "exit_code": 0 if state == "succeeded" else 2,
                "started_at": "2026-08-12T00:00:00Z",
                "finished_at": "2026-08-12T00:00:01Z",
                "command_records": [],
                "checkpoint": None,
                "output_manifest": (
                    self._qlora_artifact_manifest(task["plan"]) if state == "succeeded" else None
                ),
                "error": None if state == "succeeded" else "fixture_qlora_failed",
            }
        payload = {
            "schema": "model-factory-mf0-qlora-reconcile/v1",
            **identity,
            "state": state,
            "phase_receipt": phase_receipt,
            "checkpoint": None,
        }
        if self.backend.qlora_reconcile_mutation:
            self.backend.qlora_reconcile_mutation(payload)
        if phase_receipt is not None:
            self.backend.remote_files[f"{task_dir}/receipts/phase.json"] = self._canonical(
                phase_receipt
            )
        return ExecResult(exit_code=0, stdout=self._canonical(payload), stderr=b"")

    def _run_bootstrap_submit(self, arguments: list[str]) -> ExecResult:
        task_dir = arguments[arguments.index("--task-dir") + 1]
        run_id = arguments[arguments.index("--run-id") + 1]
        request_id = arguments[arguments.index("--request-id") + 1]
        lock_path = arguments[arguments.index("--toolchain-lock") + 1]
        expected_lock_hash = arguments[arguments.index("--expected-toolchain-lock-sha256") + 1]
        requirements_path = arguments[arguments.index("--requirements-lock") + 1]
        expected_requirements_hash = arguments[
            arguments.index("--expected-requirements-lock-sha256") + 1
        ]
        expected_runner_hash = arguments[arguments.index("--expected-runner-sha256") + 1]
        submission_path = arguments[arguments.index("--submission-receipt") + 1]
        runner_path = arguments[1]
        submit_state = self.backend.bootstrap_submit_state
        tmux_session = (
            "nmf-bootstrap-" + hashlib.sha256(f"{run_id}:{request_id}".encode()).hexdigest()[:20]
        )
        receipt = {
            "schema": "model-factory-autodl-submission/v1",
            "request_id": request_id,
            "run_id": run_id,
            "phase": "bootstrap_toolchain",
            "state": submit_state,
            "runner_sha256": hashlib.sha256(self.backend.remote_files[runner_path]).hexdigest(),
            "toolchain_lock_sha256": hashlib.sha256(
                self.backend.remote_files[lock_path]
            ).hexdigest(),
            "requirements_lock_path": requirements_path,
            "requirements_lock_sha256": expected_requirements_hash,
            "task_dir": task_dir,
            "tmux_session": tmux_session,
            "created_at": "2026-08-12T00:00:00Z",
        }
        if submit_state == "failed":
            receipt["error"] = "fixture_submit_failed"
        assert receipt["runner_sha256"] == expected_runner_hash
        assert receipt["toolchain_lock_sha256"] == expected_lock_hash
        assert (
            hashlib.sha256(self.backend.remote_files[requirements_path]).hexdigest()
            == expected_requirements_hash
        )
        if self.backend.bootstrap_submission_mutation:
            self.backend.bootstrap_submission_mutation(receipt)
        raw = self._canonical(receipt)
        self.backend.remote_files[submission_path] = raw
        if submit_state == "failed":
            phase = {
                "schema": "nmf-phase-receipt/v1",
                "request_id": request_id,
                "run_id": run_id,
                "phase": "bootstrap_toolchain",
                "state": "failed",
                "runner_sha256": expected_runner_hash,
                "toolchain_lock_sha256": expected_lock_hash,
                "requirements_lock_path": requirements_path,
                "requirements_lock_sha256": expected_requirements_hash,
                "task_dir": task_dir,
                "tmux_session": tmux_session,
                "status_path": f"{task_dir}/receipts/status.json",
                "runtime_manifest_path": None,
                "runtime_manifest_sha256": None,
                "started_at": "2026-08-12T00:00:00Z",
                "finished_at": "2026-08-12T00:00:01Z",
                "command_records": [],
                "error": "fixture_submit_failed",
            }
            if self.backend.bootstrap_phase_mutation:
                self.backend.bootstrap_phase_mutation(phase)
            self.backend.remote_files[f"{task_dir}/receipts/phases/bootstrap_toolchain.json"] = (
                self._canonical(phase)
            )
        if submit_state != "failed":
            self.backend.bootstrap_tasks[task_dir] = {
                "request_id": request_id,
                "run_id": run_id,
                "runner_sha256": expected_runner_hash,
                "toolchain_lock_sha256": expected_lock_hash,
                "python_requirements_lock_sha256": expected_requirements_hash,
                "tmux_session": receipt["tmux_session"],
            }
        if self.backend.disconnect_after_submit:
            raise AutoDLError("remote_unknown", "fixture disconnected after submit")
        return ExecResult(exit_code=2 if submit_state == "failed" else 0, stdout=raw, stderr=b"")

    def _run_bootstrap_reconcile(self, arguments: list[str]) -> ExecResult:
        task_dir = arguments[arguments.index("--task-dir") + 1]
        run_id = arguments[arguments.index("--run-id") + 1]
        request_id = arguments[arguments.index("--request-id") + 1]
        task = self.backend.bootstrap_tasks.get(task_dir)
        if task is None or task["run_id"] != run_id or task["request_id"] != request_id:
            return ExecResult(exit_code=2, stdout=b"", stderr=b"unknown fixture task")
        state = self.backend.bootstrap_reconcile_state
        phase_receipt = None
        status = {"state": state}
        if state in {"succeeded", "failed"}:
            phase_receipt = {
                "schema": "nmf-phase-receipt/v1",
                "request_id": request_id,
                "run_id": run_id,
                "phase": "bootstrap_toolchain",
                "state": state,
                "runner_sha256": task["runner_sha256"],
                "toolchain_lock_sha256": task["toolchain_lock_sha256"],
                "requirements_lock_path": (f"{task_dir}/python-requirements.lock.txt"),
                "requirements_lock_sha256": task["python_requirements_lock_sha256"],
                "task_dir": task_dir,
                "tmux_session": task["tmux_session"],
                "status_path": f"{task_dir}/receipts/status.json",
                "runtime_manifest_path": None,
                "runtime_manifest_sha256": None,
                "error": "fixture_bootstrap_failed" if state == "failed" else None,
                "started_at": "2026-08-12T00:00:00Z",
                "finished_at": "2026-08-12T00:00:01Z",
                "command_records": [],
            }
            if state == "succeeded":
                manifest_path = f"{task_dir}/receipts/runtime-manifest.json"
                runtime_paths = remote_runtime_paths(task["toolchain_lock_sha256"])
                toolchain_lock = load_toolchain_lock()
                required_packages = toolchain_lock["runtime"]["required_packages"]
                requirements_hash = task["python_requirements_lock_sha256"]
                manifest = self._canonical(
                    {
                        "schema": "model-factory-mf0-runtime-manifest/v1",
                        "phase": "bootstrap_toolchain",
                        "run_id": run_id,
                        "request_id": request_id,
                        "runner_sha256": task["runner_sha256"],
                        "toolchain_lock_sha256": task["toolchain_lock_sha256"],
                        "python_requirements_lock_sha256": requirements_hash,
                        "language": "zh-CN",
                        "capability": "book_atom_extraction",
                        "task_dir": task_dir,
                        "created_at": "2026-08-12T00:00:00Z",
                        "runtime": {
                            "venv": runtime_paths["venv_dir"],
                            "cuda": {
                                "executable": "nvcc",
                                "toolkit_major_minor": toolchain_lock["runtime"]["cuda"][
                                    "toolkit_major_minor"
                                ],
                            },
                            "python": {
                                "executable": runtime_paths["python"],
                                "version": "Python 3.11.11",
                                "python_major_minor": "3.11",
                                "torch_cuda_major_minor": "12.4",
                                "requirements_lock_sha256": requirements_hash,
                                "required_packages": required_packages,
                                "pip_freeze_sha256": "a" * 64,
                                "pip_freeze_line_count": 1,
                            },
                            "llama_factory": {
                                "repository": "hiyouga/LLaMA-Factory",
                                "revision": "0bbe481e6e621527284d37f1e13a6b9556c303ec",
                                "checkout": runtime_paths["llama_factory_dir"],
                                "install": "editable",
                            },
                            "llama_cpp": {
                                "repository": "ggml-org/llama.cpp",
                                "revision": "153d324bcf86d220b235ca010eeb11213f32b5d1",
                                "checkout": runtime_paths["llama_cpp_dir"],
                                "llama_cli": runtime_paths["llama_cli"],
                                "llama_server": runtime_paths["llama_server"],
                                "llama_quantize": runtime_paths["llama_quantize"],
                                "binary_sha256": {
                                    "llama_cli": "b" * 64,
                                    "llama_server": "c" * 64,
                                    "llama_quantize": "d" * 64,
                                },
                                "cmake_configure_arguments": [
                                    "-DGGML_CUDA=ON",
                                    "-DCMAKE_BUILD_TYPE=Release",
                                ],
                                "cmake_targets": [
                                    "llama-cli",
                                    "llama-server",
                                    "llama-quantize",
                                ],
                            },
                        },
                        "record_only_not_installed": {
                            "ms_swift_fallback": {
                                "repository": "modelscope/ms-swift",
                                "revision": "c1da149fff8cf3f33c1904f61089e9fa22abc92e",
                            },
                            "lighteval_sidecar": {
                                "repository": "huggingface/lighteval",
                                "revision": "64f4f5ae173626509fad6e477ca4ee56ebb26129",
                            },
                        },
                    }
                )
                if self.backend.bootstrap_manifest_mutation:
                    manifest_payload = json.loads(manifest.decode("utf-8"))
                    self.backend.bootstrap_manifest_mutation(manifest_payload)
                    manifest = self._canonical(manifest_payload)
                self.backend.remote_files[manifest_path] = manifest
                phase_receipt["runtime_manifest_path"] = manifest_path
                phase_receipt["runtime_manifest_sha256"] = hashlib.sha256(manifest).hexdigest()
            if self.backend.bootstrap_phase_mutation:
                self.backend.bootstrap_phase_mutation(phase_receipt)
            self.backend.remote_files[f"{task_dir}/receipts/phases/bootstrap_toolchain.json"] = (
                self._canonical(phase_receipt)
            )
        payload = {
            "schema": "model-factory-autodl-reconcile/v1",
            "request_id": request_id,
            "run_id": run_id,
            "phase": "bootstrap_toolchain",
            "state": state,
            "status": status,
            "phase_receipt": phase_receipt,
            "tmux": {
                "session": task["tmux_session"],
                "active": state == "running",
                "returncode": None if state in {"running", "remote_unknown"} else 0,
            },
        }
        if self.backend.bootstrap_reconcile_mutation:
            self.backend.bootstrap_reconcile_mutation(payload)
        return ExecResult(exit_code=0, stdout=self._canonical(payload), stderr=b"")

    def close(self) -> None:
        self.closed = True


class FakeSshBackend:
    def __init__(self) -> None:
        self.key = paramiko.RSAKey.generate(1024)
        self.remote_files: dict[str, bytes] = {}
        self.remote_dirs: set[str] = set()
        self.commands: list[str] = []
        self.probe_calls = 0
        self.connect_calls = 0
        self.connect_secrets: list[str | None] = []
        self.preflight_passes = True
        self.nvcc_toolkit_major_minor = "12.4"
        self.disconnect_after_launch = False
        self.receipt_mutation = None
        self.disconnect_after_submit = False
        self.disconnect_before_bootstrap_submit = False
        self.disconnect_on_exists_after_submit = False
        self.remote_read_mutation = None
        self.remote_write_mutation = None
        self.bootstrap_submission_mutation = None
        self.bootstrap_submit_state = "submitted"
        self.bootstrap_phase_mutation = None
        self.bootstrap_manifest_mutation = None
        self.bootstrap_reconcile_mutation = None
        self.bootstrap_reconcile_state = "succeeded"
        self.bootstrap_tasks: dict[str, dict[str, str]] = {}
        self.qlora_submit_state = "submitted"
        self.qlora_omit_submission_receipt = False
        self.qlora_reconcile_state = "succeeded"
        self.qlora_submission_mutation = None
        self.qlora_reconcile_mutation = None
        self.qlora_tasks: dict[str, dict] = {}

    def replace_host_key(self) -> None:
        self.key = paramiko.RSAKey.generate(1024)

    def probe_host_key(self, profile: RemoteProfile) -> HostKeyProbe:
        del profile
        self.probe_calls += 1
        return HostKeyProbe.from_key(self.key)

    def connect(
        self,
        profile: RemoteProfile,
        *,
        secret: str | None,
        known_hosts_path: Path,
    ) -> FakeRemoteSession:
        verify_known_host(profile, known_hosts_path)
        current = HostKeyProbe.from_key(self.key)
        if (
            profile.hostkey_algorithm != current.algorithm
            or profile.hostkey_sha256 != current.fingerprint
        ):
            raise AutoDLError("host_key_changed", "fixture changed", status_code=409)
        self.connect_calls += 1
        self.connect_secrets.append(secret)
        return FakeRemoteSession(self)
