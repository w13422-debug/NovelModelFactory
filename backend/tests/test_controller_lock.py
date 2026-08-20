from __future__ import annotations

from pathlib import Path

import pytest

from model_factory.core.controller_lock import ControllerAlreadyRunningError, ControllerLock


def test_controller_lock_rejects_overlapping_owner_and_releases(tmp_path: Path) -> None:
    path = tmp_path / "locks" / "controller.lock"
    first = ControllerLock(path)
    second = ControllerLock(path)
    first.acquire()
    try:
        with pytest.raises(ControllerAlreadyRunningError):
            second.acquire()
    finally:
        first.release()
    second.acquire()
    second.release()
