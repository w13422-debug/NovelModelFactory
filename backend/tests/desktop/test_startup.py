from __future__ import annotations

import importlib.util
import logging
import socket
import sys
import time
import types
from pathlib import Path

import pytest
from fastapi import FastAPI


def _load_desktop_main(monkeypatch: pytest.MonkeyPatch):
    webview = types.ModuleType("webview")
    webview.windows = []
    monkeypatch.setitem(sys.modules, "webview", webview)
    path = Path(__file__).resolve().parents[3] / "desktop" / "main.py"
    spec = importlib.util.spec_from_file_location("model_factory_desktop_startup_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("failure", [RuntimeError("fixture startup boom"), SystemExit(3)])
def test_backend_thread_failure_is_raised_without_health_timeout(
    tmp_path, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    desktop = _load_desktop_main(monkeypatch)
    desktop.configure_logging(tmp_path)
    service = desktop.BackendService(FastAPI())

    def fail_run(*, sockets):
        assert sockets == [service.socket]
        raise failure

    monkeypatch.setattr(service.server, "run", fail_run)
    started_at = time.monotonic()
    try:
        with pytest.raises(desktop.BackendStartupError) as captured:
            service.start(timeout=5.0)
    finally:
        service.stop(timeout=0.1)

    assert time.monotonic() - started_at < 1.5
    assert captured.value.__cause__ is failure
    assert "embedded backend thread failed during startup" in (
        tmp_path / "logs" / "app.log"
    ).read_text(encoding="utf-8")


def test_backend_start_failure_closes_prebound_socket(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desktop = _load_desktop_main(monkeypatch)
    desktop.configure_logging(tmp_path)
    service = desktop.BackendService(FastAPI())
    port = service.port
    monkeypatch.setattr(service.server, "run", lambda **_kwargs: None)

    with pytest.raises(desktop.BackendStartupError):
        service.start(timeout=5.0)

    assert service.socket.fileno() == -1
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.2)
        assert probe.connect_ex(("127.0.0.1", port)) != 0


def test_uvicorn_logging_uses_desktop_file_handler(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desktop = _load_desktop_main(monkeypatch)
    log_path = desktop.configure_logging(tmp_path)
    service = desktop.BackendService(FastAPI())
    try:
        logging.getLogger("uvicorn.error").error("fixture uvicorn failure")
    finally:
        service.stop(timeout=0.1)

    assert "fixture uvicorn failure" in log_path.read_text(encoding="utf-8")
