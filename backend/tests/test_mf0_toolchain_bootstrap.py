from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "remote" / "mf0_toolchain_bootstrap.py"
LOCK = ROOT / "backend" / "model_factory" / "mf0" / "config" / "toolchain-lock.v1.json"
REQUIREMENTS = (
    ROOT / "backend" / "model_factory" / "mf0" / "config" / "python-requirements.lock.txt"
)


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("mf0_toolchain_bootstrap_under_test", SCRIPT)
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


class _BusyFcntl(_FakeFcntl):
    @staticmethod
    def flock(_descriptor: int, operation: int) -> None:
        if operation & _BusyFcntl.LOCK_NB:
            raise BlockingIOError("fixture instance is busy")


def _fixture(module: ModuleType, tmp_path: Path, monkeypatch) -> dict[str, Path | str]:
    remote_root = tmp_path / "remote"
    remote_root.mkdir()
    task_dir = remote_root / "jobs" / "bootstrap-task"
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    lock["remote_root"] = str(remote_root)
    lock_path = task_dir / "inputs" / "toolchain-lock.v1.json"
    requirements_path = task_dir / "inputs" / "python-requirements.lock.txt"
    lock_path.parent.mkdir(parents=True)
    lock_path.write_text(json.dumps(lock, sort_keys=True), encoding="utf-8")
    requirements_path.write_bytes(REQUIREMENTS.read_bytes())
    monkeypatch.setattr(module, "REMOTE_ROOT", remote_root)
    monkeypatch.setattr(module.platform, "system", lambda: "Linux")
    monkeypatch.setattr(module, "fcntl", _FakeFcntl)
    monkeypatch.setattr(
        module,
        "FIXED_TOOLCHAIN_LOCK_SHA256",
        hashlib.sha256(lock_path.read_bytes()).hexdigest(),
    )
    monkeypatch.setattr(
        module,
        "FIXED_REQUIREMENTS_LOCK_SHA256",
        hashlib.sha256(requirements_path.read_bytes()).hexdigest(),
    )
    return {
        "workspace": remote_root,
        "task_dir": task_dir,
        "lock": lock_path,
        "lock_sha256": hashlib.sha256(lock_path.read_bytes()).hexdigest(),
        "requirements": requirements_path,
        "requirements_sha256": hashlib.sha256(requirements_path.read_bytes()).hexdigest(),
        "runner_sha256": module.runner_sha256(),
        "run_id": "bootstrap-run-001",
        "request_id": "bootstrap-request-001",
        "submission": task_dir / "receipts" / "submission.json",
    }


def _submit(module: ModuleType, values: dict[str, Path | str], **overrides) -> dict:
    arguments = {**values, **overrides}
    return module.submit_bootstrap(
        workspace=arguments["workspace"],
        task_dir=arguments["task_dir"],
        run_id=arguments["run_id"],
        request_id=arguments["request_id"],
        toolchain_lock=arguments["lock"],
        expected_toolchain_lock_sha256=arguments["lock_sha256"],
        requirements_lock=arguments["requirements"],
        expected_requirements_lock_sha256=arguments["requirements_sha256"],
        expected_runner_sha256=arguments["runner_sha256"],
        submission_receipt=arguments["submission"],
    )


def _run(module: ModuleType, values: dict[str, Path | str], **overrides) -> dict:
    arguments = {**values, **overrides}
    return module.run_bootstrap(
        workspace=arguments["workspace"],
        task_dir=arguments["task_dir"],
        run_id=arguments["run_id"],
        request_id=arguments["request_id"],
        toolchain_lock=arguments["lock"],
        expected_toolchain_lock_sha256=arguments["lock_sha256"],
        requirements_lock=arguments["requirements"],
        expected_requirements_lock_sha256=arguments["requirements_sha256"],
        expected_runner_sha256=arguments["runner_sha256"],
    )


def _successful_command_fixture(module: ModuleType, values: dict[str, Path | str], monkeypatch):
    state = {"tmux": False, "calls": [], "nvcc_toolkit_major_minor": "12.4"}
    lock = json.loads(Path(values["lock"]).read_text(encoding="utf-8"))
    revisions = {
        "LLaMA-Factory": lock["components"]["llama_factory"]["revision"],
        "llama.cpp": lock["components"]["llama_cpp"]["revision"],
    }

    def component_revision(path: Path) -> str:
        if "LLaMA-Factory" in path.name:
            return revisions["LLaMA-Factory"]
        if "llama.cpp" in path.name:
            return revisions["llama.cpp"]
        raise AssertionError(path)

    def fake_command(argv, *, cwd=None, timeout=1800):
        del cwd, timeout
        state["calls"].append(argv)
        executable = Path(argv[0]).name
        if argv[:2] == ["tmux", "has-session"]:
            return {
                "argv": argv,
                "returncode": 0 if state["tmux"] else 1,
                "stdout": "",
                "stderr": "",
            }
        if argv[:3] == ["tmux", "new-session", "-d"]:
            state["tmux"] = True
            return {"argv": argv, "returncode": 0, "stdout": "", "stderr": ""}
        if argv[:3] == ["git", "clone", "--no-checkout"]:
            Path(argv[-1]).mkdir(parents=True)
            return {"argv": argv, "returncode": 0, "stdout": "", "stderr": ""}
        if argv == ["nvcc", "--version"]:
            version = state["nvcc_toolkit_major_minor"]
            return {
                "argv": argv,
                "returncode": 0,
                "stdout": f"Cuda compilation tools, release {version}, V{version}.131\n",
                "stderr": "",
            }
        if argv[:2] == ["git", "-C"] and argv[3:] == ["rev-parse", "HEAD"]:
            checkout = Path(argv[2])
            head = (
                "0" * 40
                if (checkout / ".fixture-invalid").is_file()
                else component_revision(checkout)
            )
            return {
                "argv": argv,
                "returncode": 0,
                "stdout": head + "\n",
                "stderr": "",
            }
        if argv[:2] == ["git", "-C"] and argv[3:] == ["status", "--porcelain"]:
            return {"argv": argv, "returncode": 0, "stdout": "", "stderr": ""}
        if argv[:3] == ["python3", "-m", "venv"]:
            python = Path(argv[-1]) / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.write_text("fixture", encoding="utf-8")
            for name in ("llamafactory-cli", "cmake"):
                (python.parent / name).write_text("fixture", encoding="utf-8")
            (Path(argv[-1]) / "pyvenv.cfg").write_text(
                "include-system-site-packages = false\n", encoding="utf-8"
            )
            return {"argv": argv, "returncode": 0, "stdout": "", "stderr": ""}
        if executable == "python" and argv[1:] == ["--version"]:
            return {"argv": argv, "returncode": 0, "stdout": "Python 3.11.11\n", "stderr": ""}
        if executable == "python" and argv[1:4] == ["-m", "pip", "install"]:
            return {"argv": argv, "returncode": 0, "stdout": "installed", "stderr": ""}
        if executable == "python" and argv[1:4] == ["-m", "pip", "check"]:
            return {
                "argv": argv,
                "returncode": 0,
                "stdout": "No broken requirements found.\n",
                "stderr": "",
            }
        if executable == "python" and argv[1:4] == ["-m", "pip", "freeze"]:
            return {"argv": argv, "returncode": 0, "stdout": "fixture==1\n", "stderr": ""}
        if executable == "python" and argv[1] == "-c":
            if "importlib.metadata" in argv[2]:
                return {
                    "argv": argv,
                    "returncode": 0,
                    "stdout": json.dumps(
                        {
                            "python": "3.11.11",
                            "packages": module.FIXED_RUNTIME_PACKAGES,
                            "torch_cuda": "12.4",
                        },
                        sort_keys=True,
                    )
                    + "\n",
                    "stderr": "",
                }
            imported = (
                Path(values["workspace"]) / "runtime" / "toolchains" / str(values["lock_sha256"])
            )
            imported = imported / "LLaMA-Factory" / "src" / "llamafactory" / "__init__.py"
            imported.parent.mkdir(parents=True, exist_ok=True)
            imported.write_text("", encoding="utf-8")
            return {"argv": argv, "returncode": 0, "stdout": str(imported), "stderr": ""}
        if executable == "llamafactory-cli":
            return {"argv": argv, "returncode": 0, "stdout": "usage", "stderr": ""}
        if executable == "cmake" and argv[1] == "--version":
            return {"argv": argv, "returncode": 0, "stdout": "cmake version 3.31.6", "stderr": ""}
        if executable == "cmake" and argv[1] == "-S":
            return {"argv": argv, "returncode": 0, "stdout": "configured", "stderr": ""}
        if executable == "cmake" and argv[1] == "--build":
            build_dir = Path(argv[2])
            binary_dir = build_dir / "bin"
            binary_dir.mkdir(parents=True, exist_ok=True)
            for name in ("llama-cli", "llama-server", "llama-quantize"):
                (binary_dir / name).write_text(f"{name} fixture", encoding="utf-8")
            return {"argv": argv, "returncode": 0, "stdout": "built", "stderr": ""}
        if executable in {"llama-cli", "llama-server", "llama-quantize"}:
            return {"argv": argv, "returncode": 0, "stdout": f"{executable} fixture", "stderr": ""}
        if argv[:4] == ["git", "-C", argv[2], "checkout"]:
            return {"argv": argv, "returncode": 0, "stdout": "", "stderr": ""}
        raise AssertionError(argv)

    monkeypatch.setattr(module, "_command", fake_command)
    return state


def test_submit_validates_both_locks_and_typed_tomux_child_is_idempotent(
    tmp_path, monkeypatch
) -> None:
    module = _module()
    values = _fixture(module, tmp_path, monkeypatch)
    state = _successful_command_fixture(module, values, monkeypatch)

    first = _submit(module, values)
    second = _submit(module, values)

    assert first["schema"] == module.SUBMISSION_SCHEMA
    assert first["state"] == "submitted"
    assert first["requirements_lock_sha256"] == values["requirements_sha256"]
    assert second == first
    launch = [call for call in state["calls"] if call[:3] == ["tmux", "new-session", "-d"]]
    assert len(launch) == 1
    command = launch[0][-1]
    assert "--requirements-lock" in command
    assert str(values["requirements"]) in command
    assert "--expected-requirements-lock-sha256" in command
    assert str(values["requirements_sha256"]) in command
    receipt_path = Path(values["submission"])
    assert receipt_path.read_bytes() == module._canonical_json(first)


def test_submit_restarts_inactive_tmux_without_replacing_submission_receipt(
    tmp_path, monkeypatch
) -> None:
    module = _module()
    values = _fixture(module, tmp_path, monkeypatch)
    state = _successful_command_fixture(module, values, monkeypatch)

    first = _submit(module, values)
    receipt_path = Path(values["submission"])
    receipt_before = receipt_path.read_bytes()
    state["tmux"] = False

    replay = _submit(module, values)

    launches = [call for call in state["calls"] if call[:3] == ["tmux", "new-session", "-d"]]
    assert len(launches) == 2
    assert replay == first
    assert receipt_path.read_bytes() == receipt_before
    phase_receipt = Path(values["task_dir"]) / "receipts" / "phases" / "bootstrap_toolchain.json"
    assert not phase_receipt.exists()


def test_failed_submission_crash_replay_repairs_terminal_without_launching(
    tmp_path, monkeypatch
) -> None:
    module = _module()
    values = _fixture(module, tmp_path, monkeypatch)
    state = _successful_command_fixture(module, values, monkeypatch)
    original_terminal_phase = module._terminal_phase

    def crash_before_terminal(**_kwargs):
        raise RuntimeError("fixture crash after failed submission receipt")

    monkeypatch.setattr(module, "_terminal_phase", crash_before_terminal)
    with pytest.raises(RuntimeError, match="fixture crash"):
        _submit(module, values, runner_sha256="0" * 64)

    receipt_path = Path(values["submission"])
    receipt_before = receipt_path.read_bytes()
    failed = json.loads(receipt_before)
    assert failed["state"] == "failed"
    monkeypatch.setattr(module, "_terminal_phase", original_terminal_phase)

    replay = _submit(module, values)

    assert replay == failed
    assert receipt_path.read_bytes() == receipt_before
    assert not any(call[:2] == ["tmux", "new-session"] for call in state["calls"])
    phase = json.loads(
        (Path(values["task_dir"]) / "receipts" / "phases" / "bootstrap_toolchain.json").read_text(
            encoding="utf-8"
        )
    )
    status = json.loads(
        (Path(values["task_dir"]) / "receipts" / "status.json").read_text(encoding="utf-8")
    )
    assert phase["state"] == "failed"
    assert phase["error"] == failed["error"]
    assert status["state"] == "failed"
    assert status["error"] == failed["error"]


def test_failed_terminal_before_submission_replays_a_valid_failed_receipt(
    tmp_path, monkeypatch
) -> None:
    module = _module()
    values = _fixture(module, tmp_path, monkeypatch)
    state = _successful_command_fixture(module, values, monkeypatch)
    terminal_error = "fixture run failed before submission publish"
    module._terminal_phase(
        task_dir=Path(values["task_dir"]),
        run_id=str(values["run_id"]),
        request_id=str(values["request_id"]),
        lock_sha256=str(values["lock_sha256"]),
        requirements_lock_path=Path(values["requirements"]),
        requirements_lock_sha256=str(values["requirements_sha256"]),
        session=module._tmux_session(str(values["run_id"]), str(values["request_id"])),
        started_at=module._now(),
        command_records=[],
        state="failed",
        error=terminal_error,
    )

    replay = _submit(module, values)

    assert replay["state"] == "failed"
    assert replay["error"] == terminal_error
    assert Path(values["submission"]).read_bytes() == module._canonical_json(replay)
    assert not any(call[:2] == ["tmux", "new-session"] for call in state["calls"])


@pytest.mark.parametrize("terminal_state", ["succeeded", "failed"])
def test_terminal_receipt_replay_repairs_stale_running_status(
    tmp_path, monkeypatch, terminal_state
) -> None:
    module = _module()
    values = _fixture(module, tmp_path, monkeypatch)
    _successful_command_fixture(module, values, monkeypatch)
    first = _submit(module, values)
    task_dir = Path(values["task_dir"])
    manifest_path = task_dir / "receipts" / "runtime-manifest.json"
    manifest_hash = None
    terminal_error = None
    if terminal_state == "succeeded":
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_bytes(b'{"fixture":"runtime"}\n')
        manifest_hash = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    else:
        terminal_error = "fixture terminal failure"
    module._terminal_phase(
        task_dir=task_dir,
        run_id=str(values["run_id"]),
        request_id=str(values["request_id"]),
        lock_sha256=str(values["lock_sha256"]),
        requirements_lock_path=Path(values["requirements"]),
        requirements_lock_sha256=str(values["requirements_sha256"]),
        session=module._tmux_session(str(values["run_id"]), str(values["request_id"])),
        started_at=module._now(),
        command_records=[],
        state=terminal_state,
        runtime_manifest_path=manifest_path if terminal_state == "succeeded" else None,
        runtime_manifest_sha256=manifest_hash,
        error=terminal_error,
    )
    module._write_status(
        task_dir,
        module._status_payload(
            state="running",
            run_id=str(values["run_id"]),
            request_id=str(values["request_id"]),
            lock_sha256=str(values["lock_sha256"]),
            requirements_lock_sha256=str(values["requirements_sha256"]),
        ),
    )

    replay = _submit(module, values)

    assert replay == first
    status = json.loads((task_dir / "receipts" / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == terminal_state
    assert status.get("error") == terminal_error


def test_submit_rejects_forged_runner_hash_and_writes_failure_receipts(
    tmp_path, monkeypatch
) -> None:
    module = _module()
    values = _fixture(module, tmp_path, monkeypatch)
    state = _successful_command_fixture(module, values, monkeypatch)

    result = _submit(module, values, runner_sha256="0" * 64)

    assert result["state"] == "failed"
    assert result["error"] == "runner SHA-256 mismatch"
    phase = json.loads(
        (Path(values["task_dir"]) / "receipts" / "phases" / "bootstrap_toolchain.json").read_text(
            encoding="utf-8"
        )
    )
    assert phase["schema"] == module.PHASE_RECEIPT_SCHEMA
    assert phase["state"] == "failed"
    assert phase["requirements_lock_sha256"] == values["requirements_sha256"]
    assert not any(call[:2] == ["tmux", "new-session"] for call in state["calls"])


def test_submit_rejects_tampered_toolchain_or_requirements_lock_before_launch(
    tmp_path, monkeypatch
) -> None:
    module = _module()
    values = _fixture(module, tmp_path, monkeypatch)
    state = _successful_command_fixture(module, values, monkeypatch)
    Path(values["requirements"]).write_text("torch==2.6.0\n", encoding="utf-8")

    result = _submit(module, values)

    assert result["state"] == "failed"
    assert result["error"] == "Python requirements lock SHA-256 mismatch"
    assert result["requirements_lock_sha256"] == values["requirements_sha256"]
    assert not any(call[:2] == ["tmux", "new-session"] for call in state["calls"])


def test_nonreplace_receipt_does_not_overwrite_existing_bytes(tmp_path, monkeypatch) -> None:
    module = _module()
    values = _fixture(module, tmp_path, monkeypatch)
    path = Path(values["task_dir"]) / "receipts" / "immutable.json"
    original = {"schema": "fixture/v1", "value": 1}
    module._write_nonreplace_json(path, original)
    before = path.read_bytes()

    with pytest.raises(FileExistsError):
        module._write_nonreplace_json(path, {"schema": "fixture/v1", "value": 2})

    assert path.read_bytes() == before


def _checkout_target(module: ModuleType, values: dict[str, Path | str], name: str) -> Path:
    return module.REMOTE_ROOT / "runtime" / "toolchains" / str(values["lock_sha256"]) / name


def test_clone_recovers_lock_scoped_partial_from_verified_sibling(tmp_path, monkeypatch) -> None:
    module = _module()
    values = _fixture(module, tmp_path, monkeypatch)
    state = _successful_command_fixture(module, values, monkeypatch)
    partial = _checkout_target(module, values, "LLaMA-Factory")
    partial.mkdir(parents=True)
    (partial / ".fixture-invalid").write_text("interrupted clone", encoding="utf-8")

    receipt = _run(module, values)

    assert receipt["state"] == "succeeded"
    assert partial.is_dir()
    assert not (partial / ".fixture-invalid").exists()
    assert any(
        call[:3] == ["git", "clone", "--no-checkout"]
        and Path(call[-1]).name.startswith(".LLaMA-Factory.tmp-")
        for call in state["calls"]
    )
    assert not list(partial.parent.glob(".LLaMA-Factory.tmp-*"))


def test_clone_reuses_existing_valid_checkout_without_clone(tmp_path, monkeypatch) -> None:
    module = _module()
    values = _fixture(module, tmp_path, monkeypatch)
    state = _successful_command_fixture(module, values, monkeypatch)
    for name in ("LLaMA-Factory", "llama.cpp"):
        _checkout_target(module, values, name).mkdir(parents=True)

    receipt = _run(module, values)

    assert receipt["state"] == "succeeded"
    assert not any(call[:3] == ["git", "clone", "--no-checkout"] for call in state["calls"])


def test_clone_conflict_does_not_delete_final_that_becomes_valid(tmp_path, monkeypatch) -> None:
    module = _module()
    values = _fixture(module, tmp_path, monkeypatch)
    _successful_command_fixture(module, values, monkeypatch)
    target = _checkout_target(module, values, "LLaMA-Factory")
    target.mkdir(parents=True)
    invalid = target / ".fixture-invalid"
    invalid.write_text("partial", encoding="utf-8")
    sentinel = target / "preserve-if-valid"
    sentinel.write_text("concurrent valid checkout", encoding="utf-8")
    original_command = module._command

    def publish_competing_valid_checkout(argv, *, cwd=None, timeout=1800):
        result = original_command(argv, cwd=cwd, timeout=timeout)
        if argv[:3] == ["git", "clone", "--no-checkout"] and Path(argv[-1]).name.startswith(
            ".LLaMA-Factory.tmp-"
        ):
            invalid.unlink()
        return result

    monkeypatch.setattr(module, "_command", publish_competing_valid_checkout)
    lock = json.loads(Path(values["lock"]).read_text(encoding="utf-8"))
    result = module._clone_clean_checkout(
        component=lock["components"]["llama_factory"],
        target=target,
        lock_sha256=str(values["lock_sha256"]),
        command_records=[],
    )

    assert result == target
    assert sentinel.read_text(encoding="utf-8") == "concurrent valid checkout"
    assert not list(target.parent.glob(".LLaMA-Factory.tmp-*"))


def test_clone_failure_keeps_existing_final_until_a_verified_temp_can_publish(
    tmp_path, monkeypatch
) -> None:
    module = _module()
    values = _fixture(module, tmp_path, monkeypatch)
    _successful_command_fixture(module, values, monkeypatch)
    target = _checkout_target(module, values, "LLaMA-Factory")
    target.mkdir(parents=True)
    sentinel = target / "preserve-on-clone-failure"
    sentinel.write_text("do not delete before temporary verification", encoding="utf-8")
    original_verify = module._verify_checkout

    def unavailable_existing_checkout(path, revision, command_records):
        if path == target:
            raise module.BootstrapError("checkout_unavailable", "fixture cannot verify final")
        return original_verify(path, revision, command_records)

    def failed_clone(argv, *, cwd=None, timeout=1800):
        del cwd, timeout
        if argv[:3] == ["git", "clone", "--no-checkout"]:
            return {"argv": argv, "returncode": 1, "stdout": "", "stderr": "fixture failure"}
        raise AssertionError(argv)

    monkeypatch.setattr(module, "_verify_checkout", unavailable_existing_checkout)
    monkeypatch.setattr(module, "_command", failed_clone)
    lock = json.loads(Path(values["lock"]).read_text(encoding="utf-8"))
    with pytest.raises(module.BootstrapError):
        module._clone_clean_checkout(
            component=lock["components"]["llama_factory"],
            target=target,
            lock_sha256=str(values["lock_sha256"]),
            command_records=[],
        )

    assert sentinel.read_text(encoding="utf-8") == "do not delete before temporary verification"
    assert not list(target.parent.glob(".LLaMA-Factory.tmp-*"))


def test_run_installs_full_hash_locked_closure_with_isolated_venv_and_writes_manifest(
    tmp_path, monkeypatch
) -> None:
    module = _module()
    values = _fixture(module, tmp_path, monkeypatch)
    state = _successful_command_fixture(module, values, monkeypatch)

    receipt = _run(module, values)

    manifest_path = Path(values["task_dir"]) / "receipts" / "runtime-manifest.json"
    assert receipt["state"] == "succeeded"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["requirements_lock"]["sha256"] == values["requirements_sha256"]
    assert manifest["runtime"]["python"]["required_packages"] == module.FIXED_RUNTIME_PACKAGES
    assert manifest["runtime"]["cuda"] == {
        "executable": "nvcc",
        "toolkit_major_minor": "12.4",
    }
    llama_cpp_runtime = manifest["runtime"]["llama_cpp"]
    assert llama_cpp_runtime["cmake_targets"] == [
        "llama-cli",
        "llama-server",
        "llama-quantize",
    ]
    assert set(llama_cpp_runtime["binary_sha256"]) == {
        "llama_cli",
        "llama_server",
        "llama_quantize",
    }
    for name in ("llama_cli", "llama_server", "llama_quantize"):
        path = Path(llama_cpp_runtime[name])
        assert (
            llama_cpp_runtime["binary_sha256"][name]
            == hashlib.sha256(path.read_bytes()).hexdigest()
        )
    assert (
        manifest["runtime"]["python"]["pip_freeze_sha256"]
        == hashlib.sha256(b"fixture==1\n").hexdigest()
    )
    assert [
        "python3",
        "-m",
        "venv",
        str(Path(values["workspace"]) / "runtime" / "envs" / str(values["lock_sha256"])),
    ] in state["calls"]
    install = next(
        call
        for call in state["calls"]
        if Path(call[0]).name == "python" and call[1:4] == ["-m", "pip", "install"]
    )
    assert install[4:] == ["--require-hashes", "-r", str(values["requirements"])]
    editable = [
        call
        for call in state["calls"]
        if Path(call[0]).name == "python" and call[1:4] == ["-m", "pip", "install"]
    ][1]
    assert editable[4:8] == [
        "--no-deps",
        "--no-build-isolation",
        "--editable",
        str(
            Path(values["workspace"])
            / "runtime"
            / "toolchains"
            / str(values["lock_sha256"])
            / "LLaMA-Factory"
        ),
    ]
    requirements_text = Path(values["requirements"]).read_text(encoding="utf-8")
    assert "hatchling==1.32.0" in requirements_text
    assert any(
        Path(call[0]).name == "python" and call[1:4] == ["-m", "pip", "check"]
        for call in state["calls"]
    )
    assert all(
        Path(call[0]).name != "cmake"
        or str(
            Path(values["workspace"])
            / "runtime"
            / "envs"
            / str(values["lock_sha256"])
            / "bin"
            / "cmake"
        )
        == call[0]
        for call in state["calls"]
    )
    nvcc_index = state["calls"].index(["nvcc", "--version"])
    cmake_index = next(
        index
        for index, call in enumerate(state["calls"])
        if Path(call[0]).name == "cmake" and call[1] == "--version"
    )
    assert nvcc_index < cmake_index


@pytest.mark.parametrize("toolkit_major_minor", ["12.6", "12.8"])
def test_run_rejects_system_nvcc_outside_lock_before_cmake(
    tmp_path, monkeypatch, toolkit_major_minor
) -> None:
    module = _module()
    values = _fixture(module, tmp_path, monkeypatch)
    state = _successful_command_fixture(module, values, monkeypatch)
    state["nvcc_toolkit_major_minor"] = toolkit_major_minor

    receipt = _run(module, values)

    assert receipt["state"] == "failed"
    assert any(call == ["nvcc", "--version"] for call in state["calls"])
    assert not any(Path(call[0]).name == "cmake" for call in state["calls"])


def test_run_failure_still_writes_terminal_phase_receipt(tmp_path, monkeypatch) -> None:
    module = _module()
    values = _fixture(module, tmp_path, monkeypatch)

    def failed_clone(argv, *, cwd=None, timeout=1800):
        del cwd, timeout
        if argv[:3] == ["git", "clone", "--no-checkout"]:
            return {"argv": argv, "returncode": 1, "stdout": "", "stderr": "fixture failure"}
        raise AssertionError(argv)

    monkeypatch.setattr(module, "_command", failed_clone)
    receipt = _run(module, values)

    assert receipt["schema"] == module.PHASE_RECEIPT_SCHEMA
    assert receipt["state"] == "failed"
    assert receipt["requirements_lock_sha256"] == values["requirements_sha256"]
    assert (Path(values["task_dir"]) / "receipts" / "status.json").is_file()


def test_run_refuses_second_active_instance_phase(tmp_path, monkeypatch) -> None:
    module = _module()
    values = _fixture(module, tmp_path, monkeypatch)
    monkeypatch.setattr(module, "fcntl", _BusyFcntl)

    receipt = _run(module, values)

    assert receipt["state"] == "failed"
    assert "instance_busy" in receipt["error"] or "another Model Factory phase" in receipt["error"]


def test_parser_requires_requirements_lock_for_submit_and_run() -> None:
    module = _module()
    parser = module._arguments()
    with pytest.raises(SystemExit):
        parser.parse_args(
            [
                "run",
                "--workspace",
                "/workspace",
                "--task-dir",
                "/workspace/jobs/task",
                "--run-id",
                "run-001",
                "--request-id",
                "request-001",
                "--toolchain-lock",
                "/workspace/toolchain-lock.v1.json",
                "--expected-toolchain-lock-sha256",
                "0" * 64,
                "--expected-runner-sha256",
                "0" * 64,
            ]
        )
