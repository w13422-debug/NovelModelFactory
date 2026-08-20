from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "remote" / "mf0_preflight.py"
TOOLCHAIN_LOCK = ROOT / "backend" / "model_factory" / "mf0" / "config" / "toolchain-lock.v1.json"
MODEL_LOCK = ROOT / "backend" / "model_factory" / "mf0" / "config" / "model-candidates.lock.json"


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("mf0_preflight_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git_repo(path: Path) -> str:
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "test"], check=True)
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "test@example.invalid"],
        check=True,
    )
    (path / "README.md").write_text("fixture\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "fixture"], check=True)
    return subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()


def test_runner_embeds_the_packaged_toolchain_lock_hash() -> None:
    module = _module()
    assert (
        module.EXPECTED_TOOLCHAIN_LOCK_SHA256
        == hashlib.sha256(TOOLCHAIN_LOCK.read_bytes()).hexdigest()
    )


def test_runner_compares_torch_cuda_local_builds_by_public_release() -> None:
    module = _module()
    assert module._public_distribution_version("2.6.0+cu124") == "2.6.0"
    assert module._public_distribution_version("0.21.0+cu124") == "0.21.0"
    assert module._public_distribution_version("2.7.0+cu124") != "2.6.0"


def test_runner_redacts_direct_url_credentials_tokens_and_argv(monkeypatch) -> None:
    module = _module()
    secret = "hf_abcdefghijklmnopqrstuvwxyz"
    direct_url = f"package @ https://user:{secret}@example.invalid/model.whl?token={secret}"

    class Completed:
        returncode = 0
        stdout = direct_url
        stderr = f"diagnostic {secret}"

    monkeypatch.setattr(module.shutil, "which", lambda _name: sys.executable)
    monkeypatch.setattr(module.subprocess, "run", lambda *_args, **_kwargs: Completed())
    receipt = module.command(["tool", direct_url])

    rendered = json.dumps(receipt, ensure_ascii=False)
    assert secret not in rendered
    assert "user:" not in rendered
    assert "***@example.invalid" in rendered
    assert "token=%2A%2A%2A" in rendered


def test_runner_redacts_password_and_signed_url_query_and_fragment(monkeypatch) -> None:
    module = _module()
    secrets = ["plain-password", "security-token", "signed-value", "fragment-secret"]
    direct_url = (
        "https://example.invalid/model.whl?password=plain-password"
        "&X-Amz-Security-Token=security-token&X-Amz-Signature=signed-value"
        "#access_token=fragment-secret"
    )

    class Completed:
        returncode = 0
        stdout = direct_url
        stderr = ""

    monkeypatch.setattr(module.shutil, "which", lambda _name: sys.executable)
    monkeypatch.setattr(module.subprocess, "run", lambda *_args, **_kwargs: Completed())
    rendered = json.dumps(module.command(["tool", direct_url]), ensure_ascii=False)

    assert all(secret not in rendered for secret in secrets)
    assert rendered.count("%2A%2A%2A") >= 4


def test_toolchain_check_requires_exact_clean_primary_checkouts(tmp_path) -> None:
    module = _module()
    factory = tmp_path / "LLaMA-Factory"
    llama_cpp = tmp_path / "llama.cpp"
    factory_head = _git_repo(factory)
    llama_head = _git_repo(llama_cpp)
    lock = tmp_path / "model-lock.json"
    lock.write_text(
        json.dumps(
            {
                "schema": "model-factory-mf0-toolchain-lock/v1",
                "language": "zh-CN",
                "capability": "book_atom_extraction",
                "platform": "linux",
                "components": {
                    "llama_factory": {"revision": factory_head},
                    "llama_cpp": {"revision": llama_head},
                    "ms_swift_fallback": {"revision": "0" * 40},
                    "lighteval_sidecar": {"revision": "1" * 40},
                },
            }
        ),
        encoding="utf-8",
    )
    lock_hash = hashlib.sha256(lock.read_bytes()).hexdigest()
    module.EXPECTED_TOOLCHAIN_LOCK_SHA256 = lock_hash
    receipt, failures = module.toolchain_checks(lock, lock_hash, factory, llama_cpp, None, None)
    assert failures == []
    assert receipt["status"] == "pass"

    (factory / "dirty.txt").write_text("dirty", encoding="utf-8")
    receipt, failures = module.toolchain_checks(lock, lock_hash, factory, llama_cpp, None, None)
    assert "toolchain_checkout_invalid:llama_factory" in failures
    assert receipt["status"] == "fail"

    receipt, failures = module.toolchain_checks(lock, "f" * 64, factory, llama_cpp, None, None)
    assert failures == ["toolchain_lock_sha256_mismatch"]
    assert receipt["status"] == "fail"


def test_training_cli_gate_binds_commands_import_and_llama_revision(tmp_path, monkeypatch) -> None:
    module = _module()
    factory = tmp_path / "LLaMA-Factory"
    imported_factory = factory / "src" / "llamafactory" / "__init__.py"
    imported_factory.parent.mkdir(parents=True)
    imported_factory.write_text("", encoding="utf-8")
    llama_cpp = tmp_path / "llama.cpp"
    llama_cli = llama_cpp / "build" / "bin" / "llama-cli"
    llama_cli.parent.mkdir(parents=True)
    llama_cli.write_text("fixture", encoding="utf-8")
    expected_revision = "153d324bcf86d220b235ca010eeb11213f32b5d1"
    state = {
        "reported_revision": expected_revision[:8],
        "import_path": imported_factory,
        "missing_subcommand": None,
    }

    def fake_command(arguments, *, timeout=20):
        del timeout
        if arguments[0] == sys.executable:
            return {
                "available": True,
                "executable": sys.executable,
                "exit_code": 0,
                "stdout": str(state["import_path"]),
                "stderr": "",
            }
        if arguments[0] == "llamafactory-cli":
            subcommand = arguments[1] if len(arguments) == 3 else None
            failed = (
                state["missing_subcommand"] is not None
                and subcommand == state["missing_subcommand"]
            )
            return {
                "available": True,
                "executable": str(Path(sys.executable).resolve().parent / "llamafactory-cli"),
                "exit_code": 1 if failed else 0,
                "stdout": "",
                "stderr": "missing" if failed else "",
            }
        if Path(arguments[0]).name == "llama-cli":
            return {
                "available": True,
                "executable": str(Path(arguments[0]).resolve()),
                "exit_code": 0,
                "stdout": f"version: 9999 ({state['reported_revision']})",
                "stderr": "",
            }
        raise AssertionError(arguments)

    monkeypatch.setattr(module, "command", fake_command)
    receipt, failures = module.training_cli_checks(
        factory, llama_cpp, "llamafactory-cli", llama_cli, expected_revision
    )
    assert failures == []
    assert receipt["status"] == "pass"

    state["reported_revision"] = "deadbeef"
    _, failures = module.training_cli_checks(
        factory, llama_cpp, "llamafactory-cli", llama_cli, expected_revision
    )
    assert "llama_cli_revision_mismatch" in failures

    state["reported_revision"] = expected_revision[:8]
    state["import_path"] = tmp_path / "wrong" / "llamafactory" / "__init__.py"
    _, failures = module.training_cli_checks(
        factory, llama_cpp, "llamafactory-cli", llama_cli, expected_revision
    )
    assert "llamafactory_import_not_from_locked_checkout" in failures

    state["import_path"] = imported_factory
    state["missing_subcommand"] = "export"
    _, failures = module.training_cli_checks(
        factory, llama_cpp, "llamafactory-cli", llama_cli, expected_revision
    )
    assert "llamafactory_export_unavailable" in failures

    state["missing_subcommand"] = None
    outside_cli = tmp_path / "outside" / "llama-cli"
    outside_cli.parent.mkdir()
    outside_cli.write_text("fixture", encoding="utf-8")
    _, failures = module.training_cli_checks(
        factory, llama_cpp, "llamafactory-cli", outside_cli, expected_revision
    )
    assert "llama_cli_not_from_locked_checkout" in failures


def test_preflight_receipt_is_nonreplace_and_bound_to_runner(tmp_path) -> None:
    output = tmp_path / "receipt.json"
    invalid_toolchain_lock = tmp_path / "toolchain-lock.json"
    invalid_model_lock = tmp_path / "model-lock.json"
    invalid_toolchain_lock.write_text("{}", encoding="utf-8")
    invalid_model_lock.write_text("{}", encoding="utf-8")
    arguments = [
        sys.executable,
        str(SCRIPT),
        "--phase",
        "host",
        "--run-id",
        "host-unit-001",
        "--workspace",
        str(tmp_path / "workspace"),
        "--toolchain-lock",
        str(invalid_toolchain_lock),
        "--model-lock",
        str(invalid_model_lock),
        "--output",
        str(output),
    ]
    first = subprocess.run(arguments, check=False, capture_output=True, text=True)
    assert first.returncode == 2  # Windows is the expected negative-control host.
    receipt = json.loads(output.read_text(encoding="utf-8"))
    assert receipt["run_id"] == "host-unit-001"
    assert receipt["runner_sha256"] == hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    original_hash = hashlib.sha256(output.read_bytes()).hexdigest()

    second = subprocess.run(arguments, check=False, capture_output=True, text=True)
    assert second.returncode == 2
    assert "already exists" in second.stderr
    assert hashlib.sha256(output.read_bytes()).hexdigest() == original_hash


@pytest.mark.skipif(os.name == "nt", reason="fcntl flock contract is Linux-only")
def test_preflight_instance_lock_is_nonblocking_and_released(tmp_path, monkeypatch) -> None:
    module = _module()
    monkeypatch.setattr(module, "REMOTE_ROOT", tmp_path / "remote-root")

    with module._instance_lock():
        with pytest.raises(module.InstanceBusyError, match="instance_busy"):
            with module._instance_lock():
                pass

    with module._instance_lock():
        assert (tmp_path / "remote-root" / "locks" / "instance.lock").is_file()


def test_instance_busy_failure_receipt_is_minimal_and_schema_bound() -> None:
    module = _module()
    receipt, failures = module._failure_receipt(
        phase="training",
        run_id="preflight-busy-001",
        error_code="instance_busy",
    )

    assert failures == ["instance_busy"]
    assert receipt["schema"] == "model-factory-autodl-preflight/v1"
    assert receipt["status"] == "fail"
    assert receipt["network"]["schema"] == module.NETWORK_SCHEMA
    assert receipt["network"]["phase"] == "training"
    assert receipt["network"]["error_code"] == "instance_busy"
    assert receipt["failures"] == ["instance_busy"]
    assert len(receipt["runner_sha256"]) == 64


def test_main_converts_instance_busy_to_nonreplace_failure_receipt(
    tmp_path: Path, monkeypatch
) -> None:
    module = _module()
    output = tmp_path / "busy.json"
    monkeypatch.setattr(
        module,
        "_instance_lock",
        lambda: (_ for _ in ()).throw(module.InstanceBusyError("instance_busy")),
    )
    monkeypatch.setattr(
        module.sys,
        "argv",
        [
            "mf0_preflight.py",
            "--workspace",
            str(tmp_path),
            "--output",
            str(output),
            "--run-id",
            "busy-main-001",
            "--phase",
            "host",
            "--model-lock",
            str(MODEL_LOCK),
        ],
    )
    assert module.main() == 2
    receipt = json.loads(output.read_text(encoding="utf-8"))
    assert receipt["status"] == "fail"
    assert receipt["failures"] == ["instance_busy"]
    assert receipt["network"]["error_code"] == "instance_busy"


class _ContextManager:
    def __init__(self, value=None) -> None:
        self.value = self if value is None else value

    def __enter__(self):
        return self.value

    def __exit__(self, *_args) -> None:
        return None


class _Response(_ContextManager):
    def __init__(self, status: int, body: bytes, url: str = "https://example.invalid/") -> None:
        super().__init__()
        self.status = status
        self.body = body
        self.url = url

    def read(self, _limit: int) -> bytes:
        return self.body

    def geturl(self) -> str:
        return self.url


def _network_resource(module, check_id: str = "hf.qwen25_7b.revision") -> dict:
    _scope, resources = module._load_network_resources("host", TOOLCHAIN_LOCK, MODEL_LOCK)
    return next(item for item in resources if item["id"] == check_id)


def _mock_network_success(
    module, monkeypatch, responses: list[tuple[bytes, str]]
) -> list[str]:
    requested_urls: list[str] = []
    monkeypatch.setattr(
        module.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(module.socket.AF_INET, 1, 6, "", ("127.0.0.1", 443))],
    )
    monkeypatch.setattr(
        module.socket, "create_connection", lambda *_args, **_kwargs: _ContextManager()
    )

    class Context:
        def wrap_socket(self, *_args, **_kwargs):
            return _ContextManager()

    monkeypatch.setattr(module.ssl, "create_default_context", lambda: Context())

    def fake_urlopen(request, *, timeout):
        del timeout
        requested_urls.append(request.full_url)
        body, final_url = responses.pop(0)
        return _Response(200, body, final_url)

    monkeypatch.setattr(module, "urlopen", fake_urlopen)
    return requested_urls


def test_network_resources_are_derived_from_both_frozen_locks() -> None:
    module = _module()
    host_scope, host_resources = module._load_network_resources("host", TOOLCHAIN_LOCK, MODEL_LOCK)
    training_scope, training_resources = module._load_network_resources(
        "training", TOOLCHAIN_LOCK, MODEL_LOCK
    )

    assert [item["id"] for item in host_resources] == list(module.NETWORK_CHECK_IDS)
    assert all(item["required"] for item in host_resources)
    assert [item["required"] for item in training_resources] == [False, False, False, True, True]
    assert (
        host_scope["toolchain_lock_sha256"]
        == hashlib.sha256(TOOLCHAIN_LOCK.read_bytes()).hexdigest()
    )
    assert host_scope["model_lock_sha256"] == hashlib.sha256(MODEL_LOCK.read_bytes()).hexdigest()
    assert training_scope["model_candidate_scope"] == [
        "qwen25-7b-instruct",
        "qwen3-8b-nonthinking",
    ]
    resources = {item["id"]: item for item in host_resources}
    assert resources["git.llama_factory.revision"]["origin"] == "https://github.com"
    assert resources["git.llama_factory.revision"]["path"].endswith(
        ".git/info/refs?service=git-upload-pack"
    )
    assert resources["pypi.cmake.version"]["kind"] == "pypi_wheel_download"
    assert resources["pypi.cmake.version"]["path"] == "/pypi/cmake/3.31.6/json"
    assert resources["hf.qwen25_7b.revision"]["path"].endswith(
        "/resolve/a09a35458c702b33eeacc393d103063234e8bc28/config.json"
    )


def test_network_probe_records_four_layer_success_without_raw_path(monkeypatch) -> None:
    module = _module()
    resource = _network_resource(module)
    requested_urls = _mock_network_success(
        module,
        monkeypatch,
        [
            (
                json.dumps({"model_type": "qwen2"}).encode(),
                resource["origin"] + resource["path"],
            )
        ],
    )

    check = module._probe_resource(resource)

    assert check["status"] == "pass"
    assert [check["stages"][name]["status"] for name in module.NETWORK_STAGES] == [
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
    ]
    assert "path" not in check and "expected" not in check
    assert requested_urls == [resource["origin"] + resource["path"]]


def test_hf_probe_rejects_redirect_outside_huggingface(monkeypatch) -> None:
    module = _module()
    resource = _network_resource(module)
    _mock_network_success(
        module,
        monkeypatch,
        [(b'{"model_type":"qwen2"}', "https://example.invalid/config.json")],
    )

    check = module._probe_resource(resource)

    assert check["status"] == "fail"
    assert check["stages"]["http_semantic"]["error_code"] == "semantic_mismatch"


def test_pypi_probe_requires_files_pythonhosted_wheel_chain(monkeypatch) -> None:
    module = _module()
    resource = _network_resource(module, "pypi.cmake.version")
    _mock_network_success(
        module,
        monkeypatch,
        [
            (
                json.dumps(
                    {
                        "info": {"version": resource["expected"]},
                        "urls": [
                            {
                                "packagetype": "bdist_wheel",
                                "filename": "cmake.whl",
                                "url": "https://example.invalid/cmake.whl",
                            }
                        ],
                    }
                ).encode(),
                resource["origin"] + resource["path"],
            )
        ],
    )

    check = module._probe_resource(resource)

    assert check["status"] == "fail"
    assert check["stages"]["http_semantic"]["error_code"] == "semantic_mismatch"


@pytest.mark.parametrize(
    ("check_id", "body"),
    [
        ("git.llama_factory.revision", "git"),
        ("pypi.cmake.version", "pypi"),
    ],
)
def test_network_probe_semantically_confirms_git_and_pypi_resources(
    monkeypatch, check_id, body
) -> None:
    module = _module()
    resource = _network_resource(module, check_id)
    if body == "git":
        monkeypatch.setattr(
            module,
            "command",
            lambda *_args, **_kwargs: {
                "available": True,
                "exit_code": 0,
                "stdout": f"{resource['expected']}\tHEAD",
            },
        )
        responses = [
            (
                b"001e# service=git-upload-pack\n" + resource["expected"].encode(),
                resource["origin"] + resource["path"],
            )
        ]
    else:
        wheel_url = "https://files.pythonhosted.org/packages/fixture/cmake.whl"
        responses = [
            (
                json.dumps(
                    {
                        "info": {"version": resource["expected"]},
                        "urls": [
                            {
                                "packagetype": "bdist_wheel",
                                "filename": "cmake.whl",
                                "url": wheel_url,
                            }
                        ],
                    }
                ).encode(),
                resource["origin"] + resource["path"],
            ),
            (b"PK\x03\x04", wheel_url),
        ]
    _mock_network_success(module, monkeypatch, responses)
    assert module._probe_resource(resource)["status"] == "pass"

    if body == "git":
        monkeypatch.setattr(
            module,
            "command",
            lambda *_args, **_kwargs: {
                "available": True,
                "exit_code": 0,
                "stdout": f"{resource['expected']}\tHEAD",
            },
        )
    _mock_network_success(
        module,
        monkeypatch,
        [(b"unrelated response", resource["origin"] + resource["path"])],
    )
    rejected = module._probe_resource(resource)
    assert rejected["failed_stage"] == "http_semantic"
    assert rejected["stages"]["http_semantic"]["error_code"] == "semantic_mismatch"


def test_network_probe_stops_at_dns_tcp_and_tls_failures(monkeypatch) -> None:
    module = _module()
    resource = _network_resource(module)
    monkeypatch.setattr(
        module.socket, "getaddrinfo", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError())
    )
    dns = module._probe_resource(resource)
    assert dns["failed_stage"] == "dns"
    assert dns["stages"]["tcp"]["status"] == "not_run"

    monkeypatch.setattr(module.socket, "getaddrinfo", lambda *_args, **_kwargs: [(1, 2, 3, "", ())])
    monkeypatch.setattr(
        module.socket,
        "create_connection",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError()),
    )
    tcp = module._probe_resource(resource)
    assert tcp["failed_stage"] == "tcp"
    assert tcp["stages"]["tls"]["status"] == "not_run"

    calls = {"count": 0}

    def connections(*_args, **_kwargs):
        calls["count"] += 1
        return _ContextManager()

    class BrokenTls:
        def wrap_socket(self, *_args, **_kwargs):
            raise module.ssl.SSLError("fixture")

    monkeypatch.setattr(module.socket, "create_connection", connections)
    monkeypatch.setattr(module.ssl, "create_default_context", lambda: BrokenTls())
    tls = module._probe_resource(resource)
    assert tls["failed_stage"] == "tls"
    assert tls["stages"]["http_semantic"]["status"] == "not_run"
    assert calls["count"] == 2


@pytest.mark.parametrize("status", [401, 403, 404, 405, 429])
def test_network_probe_rejects_named_http_semantic_statuses(monkeypatch, status: int) -> None:
    module = _module()
    resource = _network_resource(module)
    _mock_network_success(
        module, monkeypatch, [(b"", resource["origin"] + resource["path"])]
    )
    monkeypatch.setattr(
        module,
        "urlopen",
        lambda request, *, timeout: (_ for _ in ()).throw(
            module.HTTPError(request.full_url, status, "fixture", {}, None)
        ),
    )
    check = module._probe_resource(resource)
    assert check["failed_stage"] == "http_semantic"
    assert check["stages"]["http_semantic"]["status"] == "fail"
    assert check["stages"]["http_semantic"]["error_code"].startswith("http_")


def test_network_configuration_never_persists_or_requests_secret(monkeypatch) -> None:
    module = _module()
    secret = "hf_abcdefghijklmnopqrstuvwxyz"
    resource = _network_resource(module)
    resource["origin"] = f"https://user:{secret}@example.invalid?token={secret}"
    monkeypatch.setattr(
        module, "urlopen", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError())
    )

    check = module._probe_resource(resource)
    rendered = json.dumps(check, ensure_ascii=False)

    assert check["failed_stage"] == "configuration"
    assert secret not in rendered
    assert "user:" not in rendered


def test_training_phase_rejects_metadata_only_broken_packages_and_failed_freeze(
    tmp_path, monkeypatch
) -> None:
    module = _module()
    monkeypatch.setattr(
        module,
        "package_checks",
        lambda: {
            name: {"version": "1.0", "importable": name != "bitsandbytes"}
            for name in module.PACKAGES
        },
    )
    monkeypatch.setattr(
        module,
        "torch_runtime",
        lambda: {"importable": True, "cuda_available": True, "devices": []},
    )
    monkeypatch.setattr(
        module,
        "toolchain_checks",
        lambda *_args, **_kwargs: ({"status": "pass"}, []),
    )
    monkeypatch.setattr(
        module,
        "training_cli_checks",
        lambda *_args, **_kwargs: ({"status": "pass"}, []),
    )

    def fake_command(arguments, *, timeout=20):
        del timeout
        if arguments[:3] == [sys.executable, "-m", "pip"]:
            return {"available": True, "exit_code": 1, "stdout": "", "stderr": "broken"}
        if arguments[0] == "nvidia-smi":
            return {
                "available": True,
                "exit_code": 0,
                "stdout": "0, GPU, UUID, 999.0, 24576",
                "stderr": "",
            }
        return {"available": True, "exit_code": 0, "stdout": "ok", "stderr": ""}

    monkeypatch.setattr(module, "command", fake_command)
    receipt, failures = module.build_receipt(
        tmp_path / "workspace",
        "training",
        "training-unit-001",
    )
    assert receipt["status"] == "fail"
    assert "python_package_not_importable:bitsandbytes" in failures
    assert "pip_freeze_failed" in failures


def test_training_receipt_records_and_rejects_system_nvcc_toolkit(monkeypatch, tmp_path) -> None:
    module = _module()
    toolkit = {"major_minor": "12.6"}

    def fake_command(arguments, *, timeout=20):
        del timeout
        if arguments[0] == "nvcc":
            version = toolkit["major_minor"]
            return {
                "available": True,
                "executable": "/usr/bin/nvcc",
                "argv": arguments,
                "exit_code": 0,
                "stdout": f"Cuda compilation tools, release {version}, V{version}.1",
                "stderr": "",
            }
        if arguments[:3] == [sys.executable, "-m", "pip"]:
            return {"available": True, "exit_code": 0, "stdout": "fixture==1", "stderr": ""}
        if arguments[0] == "nvidia-smi":
            return {
                "available": True,
                "executable": "/usr/bin/nvidia-smi",
                "argv": arguments,
                "exit_code": 0,
                "stdout": "0, GPU, UUID, 999.0, 24576",
                "stderr": "",
            }
        return {
            "available": True,
            "executable": arguments[0],
            "argv": arguments,
            "exit_code": 0,
            "stdout": "ok",
            "stderr": "",
        }

    monkeypatch.setattr(module, "command", fake_command)
    monkeypatch.setattr(module, "package_checks", lambda: {})
    monkeypatch.setattr(module, "torch_runtime", lambda: {"importable": False})
    monkeypatch.setattr(module, "toolchain_checks", lambda *_args, **_kwargs: ({}, []))
    monkeypatch.setattr(module, "training_cli_checks", lambda *_args, **_kwargs: ({}, []))
    receipt, failures = module.build_receipt(tmp_path / "workspace", "training", "nvcc-unit-001")

    assert receipt["tools"]["nvcc"]["toolkit_major_minor"] == "12.6"
    assert "nvcc_toolkit_12_4_mismatch" in failures
