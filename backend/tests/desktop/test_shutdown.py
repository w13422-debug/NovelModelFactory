from __future__ import annotations

import importlib.util
import threading
import time
from pathlib import Path
from types import ModuleType
from typing import Any


def _load_desktop_main() -> ModuleType:
    root = Path(__file__).resolve().parents[3]
    path = root / "desktop" / "main.py"
    spec = importlib.util.spec_from_file_location("model_factory_desktop_main", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


desktop_main = _load_desktop_main()


class FakeWindow:
    def __init__(
        self,
        result: bool | None = True,
        *,
        confirm_discard: bool = False,
    ) -> None:
        self.result = result
        self.confirm_discard = confirm_discard
        self.evaluate_thread_id: int | None = None
        self.evaluate_called = threading.Event()
        self.confirmation_called = threading.Event()
        self.destroyed = threading.Event()
        self.callbacks: list[Any] = []

    def evaluate_js(self, _script: str, callback: Any) -> None:
        self.evaluate_thread_id = threading.get_ident()
        self.evaluate_called.set()
        self.callbacks.append(callback)
        if self.result is not None:
            callback(self.result)

    def destroy(self) -> None:
        self.destroyed.set()

    def create_confirmation_dialog(self, _title: str, _message: str) -> bool:
        self.confirmation_called.set()
        return self.confirm_discard


def test_closing_never_evaluates_javascript_on_calling_thread() -> None:
    window = FakeWindow(result=True)
    coordinator = desktop_main.WindowCloseCoordinator(window, timeout=1.0)
    caller_thread = threading.get_ident()

    started = time.monotonic()
    assert coordinator.on_closing() is False
    elapsed = time.monotonic() - started

    assert elapsed < 0.2
    assert window.evaluate_called.wait(1.0)
    assert window.evaluate_thread_id != caller_thread
    assert window.destroyed.wait(1.0)
    assert coordinator.on_closing() is None


def test_failed_flush_keeps_window_open_and_allows_retry() -> None:
    window = FakeWindow(result=False)
    coordinator = desktop_main.WindowCloseCoordinator(window, timeout=1.0)

    assert coordinator.on_closing() is False
    assert window.evaluate_called.wait(1.0)
    assert window.confirmation_called.wait(1.0)
    assert not window.destroyed.is_set()

    window.evaluate_called.clear()
    window.confirmation_called.clear()
    assert coordinator.on_closing() is False
    assert window.evaluate_called.wait(1.0)
    assert window.confirmation_called.wait(1.0)
    assert len(window.callbacks) == 2


def test_failed_flush_can_exit_only_after_explicit_discard_confirmation() -> None:
    window = FakeWindow(result=False, confirm_discard=True)
    coordinator = desktop_main.WindowCloseCoordinator(window, timeout=1.0)

    assert coordinator.on_closing() is False
    assert window.confirmation_called.wait(1.0)
    assert window.destroyed.wait(1.0)
    assert coordinator.on_closing() is None


def test_timed_out_flush_ignores_late_result_and_allows_retry() -> None:
    window = FakeWindow(result=None)
    coordinator = desktop_main.WindowCloseCoordinator(window, timeout=0.05)

    assert coordinator.on_closing() is False
    assert window.evaluate_called.wait(1.0)
    first_callback = window.callbacks[0]
    assert window.confirmation_called.wait(1.0)

    window.evaluate_called.clear()
    window.confirmation_called.clear()
    assert coordinator.on_closing() is False
    assert window.evaluate_called.wait(1.0)
    assert len(window.callbacks) == 2

    first_callback(True)
    time.sleep(0.05)
    assert not window.destroyed.is_set()
