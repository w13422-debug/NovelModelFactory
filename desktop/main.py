"""Novel Agent Model Factory Windows desktop launcher.

Derived from the verified Novel-Agent NA-006 desktop lifecycle, with all
writing-product state removed.  It starts the independent FastAPI control
plane and serves the bundled Vue application from one dynamic loopback port.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import socket
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from types import TracebackType
from typing import Any, Callable, NoReturn, Self

import uvicorn
import webview  # type: ignore
from fastapi import FastAPI

APP_NAME = "NovelModelFactory"
WINDOW_TITLE = "NovelModelFactory · 模型工厂"
DEFAULT_SIZE = (1360, 860)
HEALTH_PATH = "/api/v1/health"
VERSION_PATH = "/api/v1/version"
OPENAPI_PATH = "/openapi.json"
MF1_PROJECTS_PATH = "/api/v1/projects"
MF0_PLAN_PATH = "/api/v1/mf0/plan"
MF0_PREFLIGHT_RUNNER_PATH = "/api/v1/mf0/preflight-runner"
MF0_SELECTION_GENERATIONS_PATH = "/api/v1/mf0/selection/generations"
MF0_EVALUATION_STUDIES_PATH = "/api/v1/mf0/evaluation/studies"
MF0_SELECTED_BASE_PATH = "/api/v1/mf0/evaluation/selected-base"
MF0_QLORA_READINESS_PATH = "/api/v1/mf0/qlora/readiness"
MF0_QLORA_DATASETS_PATH = "/api/v1/mf0/qlora/datasets"
MF0_QLORA_EXPERIMENTS_PATH = "/api/v1/mf0/qlora/experiments"
MF0_QLORA_RUNTIME_RUNNER_PATH = "/api/v1/mf0/qlora-runtime-runner"
# These are data files in the PyInstaller onedir tree, rather than Python
# modules in the archive.  The packaged smoke reads exactly these files so it
# cannot accidentally validate the checkout that happened to build the app.
PACKAGED_MF0_CONTRACT_ASSETS = {
    "model_lock_sha256": ("model_factory", "mf0", "config", "model-candidates.lock.json"),
    "selection_gate_sha256": (
        "model_factory",
        "mf0",
        "config",
        "model-selection-gate.v1.json",
    ),
    "gold_policy_sha256": (
        "model_factory",
        "mf0",
        "config",
        "model-selection-gold-policy.v1.json",
    ),
    "response_schema_sha256": (
        "model_factory",
        "mf0",
        "config",
        "book-atom-candidate.v1.schema.json",
    ),
    "prompt_sha256": (
        "model_factory",
        "mf0",
        "prompts",
        "book-atom-extraction.v2.txt",
    ),
    "toolchain_lock_sha256": ("model_factory", "mf0", "config", "toolchain-lock.v1.json"),
    "python_requirements_lock_sha256": (
        "model_factory",
        "mf0",
        "config",
        "python-requirements.lock.txt",
    ),
    "preflight_runner_sha256": ("remote", "mf0_preflight.py"),
    "toolchain_bootstrap_runner_sha256": ("remote", "mf0_toolchain_bootstrap.py"),
    "base_inference_runner_sha256": ("remote", "mf0_base_inference.py"),
    "qlora_runtime_runner_sha256": ("remote", "mf0_qlora_runtime.py"),
}
LOG = logging.getLogger("model_factory.desktop")
CLOSE_FLUSH_TIMEOUT_SECONDS = 8.0
CLOSE_FLUSH_SCRIPT = """
    (() => {
      const flush = window.__modelFactoryFlushBeforeClose;
      if (typeof flush !== 'function') return Promise.resolve(true);
      return Promise.resolve(flush())
        .then(value => value === true)
        .catch(error => {
          console.error('Model Factory close flush failed', error);
          return false;
        });
    })()
"""


def bundle_root() -> Path:
    frozen_root = getattr(sys, "_MEIPASS", None)
    if frozen_root:
        return Path(frozen_root).resolve()
    return Path(__file__).resolve().parents[1]


def frontend_dir() -> Path:
    root = bundle_root()
    for candidate in (root / "frontend" / "dist", root / "dist"):
        if (candidate / "index.html").is_file():
            return candidate
    raise FileNotFoundError("缺少 frontend/dist/index.html，请先运行 build-windows.bat。")


def app_home(override: str | None = None) -> Path:
    if override:
        home = Path(override).expanduser().resolve()
    elif os.environ.get("MODEL_FACTORY_HOME"):
        home = Path(os.environ["MODEL_FACTORY_HOME"]).expanduser().resolve()
    else:
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home())
        home = Path(base) / APP_NAME
    home.mkdir(parents=True, exist_ok=True)
    return home


def configure_logging(home: Path) -> Path:
    log_dir = home / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "app.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8")],
        force=True,
    )
    return log_path


class SingleInstanceLock:
    """Process-lifetime advisory lock for one writable Model Factory home."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.handle: Any = None

    def __enter__(self) -> Self:
        import msvcrt

        self.handle = self.path.open("a+b")
        self.handle.seek(0, os.SEEK_END)
        if self.handle.tell() == 0:
            self.handle.write(b"\0")
            self.handle.flush()
        self.handle.seek(0)
        try:
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            self.handle.close()
            self.handle = None
            raise RuntimeError("Novel Agent 模型工厂已经在运行。") from exc
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        if self.handle is None:
            return
        import msvcrt

        try:
            self.handle.seek(0)
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            self.handle.close()
            self.handle = None


def load_window_size(home: Path) -> tuple[int, int]:
    try:
        data = json.loads((home / "window.json").read_text(encoding="utf-8"))
        return max(960, int(data.get("width", 1360))), max(640, int(data.get("height", 860)))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return DEFAULT_SIZE


def save_window_size(home: Path, width: int, height: int) -> None:
    try:
        (home / "window.json").write_text(
            json.dumps({"width": int(width), "height": int(height)}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        LOG.warning("could not persist window size")


def create_desktop_app(home: Path) -> FastAPI:
    backend_dir = bundle_root() / "backend"
    if backend_dir.is_dir() and str(backend_dir) not in sys.path:
        sys.path.insert(0, str(backend_dir))
    from model_factory.server.app import create_app

    return create_app(data_dir=home, frontend_dist=frontend_dir())


class BackendStartupError(RuntimeError):
    """Raised in the desktop thread when the embedded backend cannot start."""


class BackendService:
    """Own a pre-bound dynamic port and a stoppable uvicorn thread."""

    def __init__(self, app: FastAPI, host: str = "127.0.0.1") -> None:
        self.app = app
        self.host = host
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.bind((host, 0))
        self.socket.listen(128)
        self.port = int(self.socket.getsockname()[1])
        config = uvicorn.Config(
            app,
            host=host,
            port=self.port,
            log_level="warning",
            lifespan="on",
            log_config=None,
        )
        self.server = uvicorn.Server(config)
        self._thread_done = threading.Event()
        self._thread_failure: BaseException | None = None
        self._socket_closed = False
        self.thread = threading.Thread(
            target=self._run_server,
            name="model-factory-fastapi",
            daemon=True,
        )

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _run_server(self) -> None:
        try:
            self.server.run(sockets=[self.socket])
        except BaseException as exc:
            self._thread_failure = exc
            LOG.exception("embedded backend thread failed during startup")
        finally:
            self._thread_done.set()

    def _raise_startup_failure(self) -> NoReturn:
        if self._thread_failure is not None:
            raise BackendStartupError(
                "Embedded backend failed to start; see app.log for the original error."
            ) from self._thread_failure
        raise BackendStartupError("Embedded backend exited before its health check was ready.")

    def start(self, timeout: float = 20.0) -> None:
        self.thread.start()
        try:
            wait_for_health(
                self.base_url,
                timeout=timeout,
                abort_if=lambda: self._thread_done.is_set() and not self.server.started,
            )
        except Exception:
            if self._thread_done.is_set() and not self.server.started:
                self._close_socket()
                self._raise_startup_failure()
            self._close_socket()
            raise

    def _close_socket(self) -> None:
        if self._socket_closed:
            return
        try:
            self.socket.close()
        except OSError:
            pass
        self._socket_closed = True

    def stop(self, timeout: float = 10.0) -> None:
        self.server.should_exit = True
        if self.thread.is_alive():
            self.thread.join(timeout)
        if self.thread.is_alive():
            self.server.force_exit = True
            self.thread.join(4.0)
        self._close_socket()


def request_json(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    raw = None
    headers: dict[str, str] = {}
    if payload is not None:
        raw = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(
        base_url + path,
        data=raw,
        headers=headers,
        method=method,
    )
    with urllib.request.urlopen(request, timeout=3.0) as response:
        return json.loads(response.read().decode("utf-8"))


def request_bytes(base_url: str, path: str) -> bytes:
    with urllib.request.urlopen(base_url + path, timeout=3.0) as response:
        return response.read()


def verify_packaged_mf0_contract_assets(
    contract_hashes: Any, *, asset_root: Path | None = None
) -> dict[str, str]:
    """Hash every packaged MF-0 bootstrap asset and bind it to the API plan."""

    if not isinstance(contract_hashes, dict):
        raise TypeError("MF-0 plan does not declare contract hashes")
    root = (asset_root or bundle_root()).resolve()
    actual_hashes: dict[str, str] = {}
    for name, relative_path in PACKAGED_MF0_CONTRACT_ASSETS.items():
        expected_hash = contract_hashes.get(name)
        if not isinstance(expected_hash, str) or len(expected_hash) != 64:
            raise RuntimeError(f"MF-0 plan contract hash is unavailable: {name}")
        path = root.joinpath(*relative_path)
        if not path.is_file():
            raise RuntimeError(f"packaged MF-0 contract asset is missing: {path}")
        actual_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual_hash != expected_hash:
            raise RuntimeError(
                f"packaged MF-0 contract asset hash mismatch: {name} "
                f"(expected {expected_hash}, got {actual_hash})"
            )
        actual_hashes[name] = actual_hash
    return actual_hashes


def wait_for_health(
    base_url: str,
    timeout: float = 20.0,
    *,
    abort_if: Callable[[], bool] | None = None,
) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        if abort_if is not None and abort_if():
            raise BackendStartupError("Embedded backend exited before its health check was ready.")
        try:
            request = urllib.request.Request(base_url + HEALTH_PATH, method="GET")
            with urllib.request.urlopen(request, timeout=min(0.25, max(0.05, timeout))) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if payload.get("ok") is True and (payload.get("data") or {}).get("status") == "ok":
                return
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            last_error = exc
        time.sleep(0.1)
    raise TimeoutError(f"后端未能在 {timeout:.0f} 秒内就绪: {last_error}")


class NativeApi:
    """Narrow native bridge exposed to the trusted bundled frontend."""

    def select_source_files(self) -> list[str]:
        if not webview.windows:
            return []
        dialog_enum = getattr(webview, "FileDialog", None)
        dialog_type = getattr(dialog_enum, "OPEN", None) if dialog_enum else None
        if dialog_type is None:
            dialog_type = getattr(webview, "OPEN_DIALOG", 10)
        selected = webview.windows[0].create_file_dialog(
            dialog_type,
            allow_multiple=True,
            file_types=(
                "中文小说与数据 (*.txt;*.epub;*.md;*.docx;*.json;*.jsonl)",
                "所有文件 (*.*)",
            ),
        )
        if not selected:
            return []
        if not isinstance(selected, (list, tuple)):
            selected = [selected]
        return [str(Path(value).resolve()) for value in selected]

    def select_model_selection_files(self) -> list[str]:
        if not webview.windows:
            return []
        dialog_enum = getattr(webview, "FileDialog", None)
        dialog_type = getattr(dialog_enum, "OPEN", None) if dialog_enum else None
        if dialog_type is None:
            dialog_type = getattr(webview, "OPEN_DIALOG", 10)
        selected = webview.windows[0].create_file_dialog(
            dialog_type,
            allow_multiple=True,
            file_types=(
                "中文小说 (*.txt;*.md;*.markdown;*.epub)",
                "TXT、Markdown 与 EPUB (*.txt;*.md;*.markdown;*.epub)",
            ),
        )
        if not selected:
            return []
        if not isinstance(selected, (list, tuple)):
            selected = [selected]
        return [str(Path(value).resolve()) for value in selected]

    def select_ssh_identity_file(self) -> str | None:
        if not webview.windows:
            return None
        dialog_enum = getattr(webview, "FileDialog", None)
        dialog_type = getattr(dialog_enum, "OPEN", None) if dialog_enum else None
        if dialog_type is None:
            dialog_type = getattr(webview, "OPEN_DIALOG", 10)
        selected = webview.windows[0].create_file_dialog(
            dialog_type,
            allow_multiple=False,
            file_types=(
                "SSH 私钥 (id_*;*.pem;*.key)",
                "所有文件 (*.*)",
            ),
        )
        if not selected:
            return None
        value = selected[0] if isinstance(selected, (list, tuple)) else selected
        return str(Path(value).resolve())

    def select_llama_cli_executable(self) -> str | None:
        """Select the Windows llama.cpp CLI used for the independent local smoke gate."""

        if not webview.windows:
            return None
        dialog_enum = getattr(webview, "FileDialog", None)
        dialog_type = getattr(dialog_enum, "OPEN", None) if dialog_enum else None
        if dialog_type is None:
            dialog_type = getattr(webview, "OPEN_DIALOG", 10)
        selected = webview.windows[0].create_file_dialog(
            dialog_type,
            allow_multiple=False,
            file_types=(
                "llama.cpp CLI (llama-cli.exe)",
                "Windows executable (*.exe)",
            ),
        )
        if not selected:
            return None
        value = selected[0] if isinstance(selected, (list, tuple)) else selected
        return str(Path(value).resolve())


class WindowCloseCoordinator:
    """Flush pending UI state without blocking pywebview's WinForms event."""

    def __init__(self, window: Any, *, timeout: float = CLOSE_FLUSH_TIMEOUT_SECONDS) -> None:
        self.window = window
        self.timeout = timeout
        self._lock = threading.Lock()
        self._allowed = False
        self._pending = False
        self._confirming_discard = False
        self._attempt = 0
        self._timer: threading.Timer | None = None

    def on_closing(self) -> bool | None:
        with self._lock:
            if self._allowed:
                return None
            if self._pending or self._confirming_discard:
                return False
            self._pending = True
            self._attempt += 1
            attempt = self._attempt
            timer = threading.Timer(self.timeout, self._on_timeout, args=(attempt,))
            timer.name = "model-factory-close-flush-timeout"
            timer.daemon = True
            self._timer = timer
        timer.start()
        threading.Thread(
            target=self._request_frontend_flush,
            args=(attempt,),
            name="model-factory-close-flush",
            daemon=True,
        ).start()
        return False

    def _request_frontend_flush(self, attempt: int) -> None:
        try:
            self.window.evaluate_js(
                CLOSE_FLUSH_SCRIPT,
                callback=lambda result: self._on_frontend_flushed(attempt, result),
            )
        except Exception:
            should_confirm = self._finish_failed_attempt(attempt)
            LOG.exception("failed to request UI flush before close")
            if should_confirm:
                self._start_discard_confirmation(attempt, "flush request failed")

    def _on_frontend_flushed(self, attempt: int, result: Any) -> None:
        with self._lock:
            if not self._pending or attempt != self._attempt:
                return
            self._pending = False
            timer = self._timer
            self._timer = None
            if result is not True:
                self._confirming_discard = True
            else:
                self._allowed = True
        if timer is not None:
            timer.cancel()
        if result is True:
            threading.Thread(
                target=self._destroy_window,
                name="model-factory-close-destroy",
                daemon=True,
            ).start()
        else:
            self._start_discard_confirmation(attempt, "flush returned false")

    def _finish_failed_attempt(self, attempt: int) -> bool:
        with self._lock:
            if not self._pending or attempt != self._attempt:
                return False
            self._pending = False
            self._confirming_discard = True
            timer = self._timer
            self._timer = None
        if timer is not None:
            timer.cancel()
        return True

    def _on_timeout(self, attempt: int) -> None:
        with self._lock:
            if not self._pending or attempt != self._attempt:
                return
            self._pending = False
            self._confirming_discard = True
            self._timer = None
        self._start_discard_confirmation(attempt, "flush timed out")

    def _start_discard_confirmation(self, attempt: int, reason: str) -> None:
        threading.Thread(
            target=self._confirm_discard_and_close,
            args=(attempt, reason),
            name="model-factory-close-confirm",
            daemon=True,
        ).start()

    def _confirm_discard_and_close(self, attempt: int, reason: str) -> None:
        discard = False
        try:
            discard = self.window.create_confirmation_dialog(
                "Novel Agent 模型工厂 - 保存失败",
                "关闭前无法保存当前配置。\n\n确定：放弃未保存修改并退出；取消：返回软件。",
            ) is True
        except Exception:
            LOG.exception("failed to show close confirmation: %s", reason)
        with self._lock:
            if not self._confirming_discard or attempt != self._attempt:
                return
            self._confirming_discard = False
            if discard:
                self._allowed = True
        if discard:
            self._destroy_window()

    def _destroy_window(self) -> None:
        try:
            self.window.destroy()
        except Exception:
            LOG.exception("window was already unavailable")


def run_smoke_test(home: Path) -> int:
    from model_factory.autodl.credentials import WindowsCredentialStore
    from model_factory.autodl.profiles import AutoDLError

    credential_store = WindowsCredentialStore()
    credential_backend = credential_store.backend_identity()
    if credential_backend != "keyring.backends.Windows.WinVaultKeyring":
        raise RuntimeError(f"unexpected packaged credential backend: {credential_backend}")
    credential_profile = f"packaged-smoke-{uuid.uuid4().hex}"
    credential_secret = f"model-factory-{uuid.uuid4().hex}"
    credential_ref = credential_store.put(credential_profile, credential_secret)
    try:
        if credential_store.get(credential_ref) != credential_secret:
            raise RuntimeError("packaged Credential Manager round-trip mismatch")
    finally:
        credential_store.delete(credential_ref)
    try:
        credential_store.get(credential_ref)
    except AutoDLError as error:
        if error.code != "credential_missing":
            raise
    else:
        raise RuntimeError("packaged Credential Manager smoke credential was not deleted")
    service = BackendService(create_desktop_app(home))
    try:
        service.start()
        health = request_json(service.base_url, HEALTH_PATH)
        version = request_json(service.base_url, VERSION_PATH)
        openapi = request_json(service.base_url, OPENAPI_PATH)
        mf1_projects = request_json(service.base_url, MF1_PROJECTS_PATH)
        mf0_plan = request_json(service.base_url, MF0_PLAN_PATH)
        selection_generations = request_json(service.base_url, MF0_SELECTION_GENERATIONS_PATH)
        evaluation_studies = request_json(service.base_url, MF0_EVALUATION_STUDIES_PATH)
        selected_base = request_json(service.base_url, MF0_SELECTED_BASE_PATH)
        qlora_readiness = request_json(service.base_url, MF0_QLORA_READINESS_PATH)
        qlora_datasets = request_json(service.base_url, MF0_QLORA_DATASETS_PATH)
        qlora_experiments = request_json(service.base_url, MF0_QLORA_EXPERIMENTS_PATH)
        if health.get("ok") is not True:
            raise RuntimeError("health response is not ok")
        health_data = health.get("data") or {}
        if health_data.get("capability") != "book_atom_extraction":
            raise RuntimeError("unexpected capability")
        if health_data.get("language") != "zh-CN":
            raise RuntimeError("unexpected language")
        if version.get("ok") is not True or (version.get("data") or {}).get("stage") != "MF-2":
            raise RuntimeError("unexpected implementation stage")
        if mf1_projects != {"ok": True, "data": {"projects": []}}:
            raise RuntimeError("packaged MF-1 project route is unavailable or clean home is not empty")
        openapi_paths = set(openapi.get("paths") or {})
        required_mf1_paths = {
            "/api/v1/projects",
            "/api/v1/projects/{project_id}/sources/preflight",
            "/api/v1/source-imports/{session_id}",
            "/api/v1/source-imports/{session_id}/commit",
            "/api/v1/sources/{document_id}/tree",
            "/api/v1/source-paragraphs/{paragraph_id}",
            "/api/v1/projects/{project_id}/partition-plans",
            "/api/v1/partition-plans/{plan_id}/assignments",
            "/api/v1/partition-plans/{plan_id}/freeze",
        }
        if not required_mf1_paths.issubset(openapi_paths):
            missing = sorted(required_mf1_paths - openapi_paths)
            raise RuntimeError(f"packaged MF-1 routers are incomplete: {missing}")

        # Run a real MF-1A vertical slice from a fixed UTF-8 Chinese TXT.  This is deliberately
        # part of the packaged executable smoke: unit tests and OpenAPI route presence cannot
        # prove that PyInstaller included the importers, SQLite projection, CAS, and partition
        # publisher together.
        smoke_input = "第一章 初见\n少年说：我会回来。\n第二段证据。\n".encode()
        input_dir = home / "smoke-input"
        input_dir.mkdir(parents=True, exist_ok=True)
        input_path = input_dir / "mf1a-source.txt"
        input_path.write_bytes(smoke_input)

        created_project = request_json(
            service.base_url,
            MF1_PROJECTS_PATH,
            method="POST",
            payload={"name": "MF-1A 打包纵切"},
        )
        project = (created_project.get("data") or {}).get("project") or {}
        project_id = project.get("id")
        if (
            created_project.get("ok") is not True
            or not isinstance(project_id, str)
            or not project_id
            or project.get("name") != "MF-1A 打包纵切"
            or project.get("root_relpath") != f"projects/{project_id}"
            or project.get("mode") != "book_atom_extraction"
            or project.get("language") != "zh-CN"
        ):
            raise RuntimeError("packaged MF-1 project creation failed")
        sources_path = f"/api/v1/projects/{project_id}/sources"
        if request_json(service.base_url, sources_path) != {
            "ok": True,
            "data": {"works": []},
        }:
            raise RuntimeError("MF-1 preflight authority boundary is unavailable")

        preflight_payload = {
            "request_key": "packaged-mf1a-source-v1",
            "path": str(input_path),
            "title": "打包纵切小说",
            "author": "验收作者",
            "source_format": "txt",
        }
        preflight_path = f"/api/v1/projects/{project_id}/sources/preflight"
        created_import = request_json(
            service.base_url,
            preflight_path,
            method="POST",
            payload=preflight_payload,
        )
        imported = (created_import.get("data") or {}).get("import") or {}
        session_id = imported.get("id")
        if (
            created_import.get("ok") is not True
            or not isinstance(session_id, str)
            or imported.get("state") != "preflight"
            or imported.get("revision") != 1
            or imported.get("project_id") != project_id
            or imported.get("title") != "打包纵切小说"
            or imported.get("author") != "验收作者"
            or imported.get("source_format") != "txt"
            or not imported.get("nodes")
            or any(
                issue.get("severity") == "block" and issue.get("decision") == "open"
                for issue in imported.get("issues") or []
            )
        ):
            raise RuntimeError("packaged MF-1 TXT preflight failed")
        replayed_import = request_json(
            service.base_url,
            preflight_path,
            method="POST",
            payload=preflight_payload,
        )
        if (replayed_import.get("data") or {}).get("import") != imported:
            raise RuntimeError("packaged MF-1 preflight is not idempotent")
        projected_tree = request_json(
            service.base_url,
            f"/api/v1/source-imports/{session_id}/tree",
        )
        if (projected_tree.get("data") or {}) != {
            "nodes": imported["nodes"],
            "revision": imported["revision"],
        }:
            raise RuntimeError("packaged MF-1 preflight tree mismatch")

        committed_response = request_json(
            service.base_url,
            f"/api/v1/source-imports/{session_id}/commit",
            method="POST",
            payload={"expected_revision": imported["revision"]},
        )
        committed = (committed_response.get("data") or {}).get("import") or {}
        work_id = committed.get("committed_work_id")
        document_id = committed.get("committed_document_id")
        if (
            committed.get("state") != "committed"
            or committed.get("revision") != imported["revision"] + 1
            or not isinstance(work_id, str)
            or not isinstance(document_id, str)
        ):
            raise RuntimeError("packaged MF-1 source commit failed")
        committed_replay = request_json(
            service.base_url,
            f"/api/v1/source-imports/{session_id}/commit",
            method="POST",
            payload={"expected_revision": imported["revision"]},
        )
        if (committed_replay.get("data") or {}).get("import") != committed:
            raise RuntimeError("packaged MF-1 source commit is not idempotent")

        formal_response = request_json(service.base_url, f"/api/v1/sources/{document_id}/tree")
        formal = formal_response.get("data") or {}
        document = formal.get("document") or {}
        paragraphs = formal.get("paragraphs") or []
        nodes = formal.get("nodes") or []
        if (
            document.get("id") != document_id
            or document.get("work_id") != work_id
            or document.get("project_id") != project_id
            or document.get("source_format") != "txt"
            or [item.get("text") for item in paragraphs]
            != ["少年说：我会回来。", "第二段证据。"]
        ):
            raise RuntimeError("packaged MF-1 formal source tree mismatch")
        canonical_relpath = document.get("canonical_asset_relpath")
        raw_relpath = document.get("raw_asset_relpath")
        if not isinstance(canonical_relpath, str) or not isinstance(raw_relpath, str):
            raise TypeError("packaged MF-1 source asset locator is unavailable")
        source_asset_root = (home / "source-assets").resolve()
        canonical_path = (home / canonical_relpath).resolve()
        raw_path = (home / raw_relpath).resolve()
        if not canonical_path.is_relative_to(source_asset_root) or not raw_path.is_relative_to(
            source_asset_root
        ):
            raise RuntimeError("packaged MF-1 source asset escaped its CAS root")
        canonical_raw = canonical_path.read_bytes()
        raw_asset = raw_path.read_bytes()
        canonical_text = canonical_raw.decode("utf-8")
        if (
            raw_asset != smoke_input
            or hashlib.sha256(raw_asset).hexdigest() != document.get("raw_sha256")
            or hashlib.sha256(canonical_raw).hexdigest() != document.get("canonical_sha256")
            or len(canonical_text) != document.get("canonical_codepoints")
        ):
            raise RuntimeError("packaged MF-1 source asset verification failed")
        for item in [*nodes, *paragraphs]:
            start, end = item.get("char_start"), item.get("char_end")
            if not isinstance(start, int) or not isinstance(end, int):
                raise TypeError("packaged MF-1 source range is invalid")
            quote = canonical_text[start:end]
            expected = item.get("source_slice_sha256", item.get("content_sha256"))
            if hashlib.sha256(quote.encode("utf-8")).hexdigest() != expected:
                raise RuntimeError("packaged MF-1 source slice hash mismatch")
            if "text" in item and item.get("text") != quote:
                raise RuntimeError("packaged MF-1 paragraph is not an exact source slice")
        first_paragraph = paragraphs[0]
        first_paragraph_id = first_paragraph["id"]
        paragraph_response = request_json(
            service.base_url,
            f"/api/v1/source-paragraphs/{first_paragraph_id}",
        )
        if (paragraph_response.get("data") or {}).get("paragraph") != first_paragraph:
            raise RuntimeError("packaged MF-1 paragraph evidence route mismatch")

        works = (request_json(service.base_url, sources_path).get("data") or {}).get("works") or []
        matching_works = [item for item in works if item.get("id") == work_id]
        if len(matching_works) != 1:
            raise RuntimeError("packaged MF-1 committed work projection mismatch")
        work = matching_works[0]
        if (
            work.get("document_id") != document_id
            or work.get("canonical_sha256") != document.get("canonical_sha256")
        ):
            raise RuntimeError("packaged MF-1 work/document projection mismatch")

        plan_response = request_json(
            service.base_url,
            f"/api/v1/projects/{project_id}/partition-plans",
            method="POST",
        )
        plan = (plan_response.get("data") or {}).get("plan") or {}
        plan_id = plan.get("id")
        if (
            not isinstance(plan_id, str)
            or plan.get("state") != "draft"
            or plan.get("revision") != 1
            or plan.get("generation_no") != 1
            or plan.get("assignments") != []
        ):
            raise RuntimeError("packaged MF-1 partition plan creation failed")
        saved_response = request_json(
            service.base_url,
            f"/api/v1/partition-plans/{plan_id}/assignments",
            method="PUT",
            payload={
                "expected_revision": plan["revision"],
                "assignments": [
                    {
                        "work_id": work_id,
                        "partition": "train",
                        "reason": "packaged-smoke",
                    }
                ],
            },
        )
        saved = (saved_response.get("data") or {}).get("plan") or {}
        if saved.get("state") != "draft" or saved.get("revision") != 2:
            raise RuntimeError("packaged MF-1 partition assignment failed")
        frozen_response = request_json(
            service.base_url,
            f"/api/v1/partition-plans/{plan_id}/freeze",
            method="POST",
            payload={
                "expected_revision": saved["revision"],
                "confirmation": "freeze-work-partition-plan",
            },
        )
        frozen = (frozen_response.get("data") or {}).get("plan") or {}
        if (
            frozen.get("state") != "frozen"
            or frozen.get("revision") != 3
            or not frozen.get("frozen_at")
        ):
            raise RuntimeError("packaged MF-1 partition freeze failed")
        manifest_relpath = frozen.get("manifest_relpath")
        if not isinstance(manifest_relpath, str):
            raise TypeError("packaged MF-1 partition manifest is unavailable")
        manifest_path = (home / "workspace" / manifest_relpath).resolve()
        expected_manifest_path = (
            home
            / "workspace"
            / f"projects/{project_id}/partition-plans/{plan_id}/manifest.json"
        ).resolve()
        if manifest_path != expected_manifest_path:
            raise RuntimeError("packaged MF-1 partition manifest path mismatch")
        manifest_raw = manifest_path.read_bytes()
        manifest = json.loads(manifest_raw.decode("utf-8"))
        manifest_without_root = dict(manifest)
        manifest_root = manifest_without_root.pop("root_sha256", None)
        canonical_manifest = json.dumps(
            manifest,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8") + b"\n"
        canonical_without_root = json.dumps(
            manifest_without_root,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        if (
            manifest_raw != canonical_manifest
            or hashlib.sha256(manifest_raw).hexdigest() != frozen.get("manifest_sha256")
            or hashlib.sha256(canonical_without_root).hexdigest() != manifest_root
            or manifest_root != frozen.get("root_sha256")
            or manifest.get("schema") != "model-factory-work-partition-plan/v1"
            or manifest.get("plan_id") != plan_id
            or manifest.get("project_id") != project_id
            or manifest.get("language") != "zh-CN"
            or manifest.get("capability") != "book_atom_extraction"
        ):
            raise RuntimeError("packaged MF-1 partition manifest verification failed")

        # Close the first app/database lifecycle completely and prove that every authority record,
        # exact quote, and immutable manifest survives a fresh packaged-app initialization.
        service.stop()
        service = BackendService(create_desktop_app(home))
        service.start()
        if (request_json(service.base_url, MF1_PROJECTS_PATH).get("data") or {}).get(
            "projects"
        ) != [project]:
            raise RuntimeError("packaged MF-1 project restart readback failed")
        if (request_json(service.base_url, f"/api/v1/source-imports/{session_id}").get("data") or {}).get(
            "import"
        ) != committed:
            raise RuntimeError("packaged MF-1 import restart readback failed")
        if request_json(service.base_url, f"/api/v1/sources/{document_id}/tree").get(
            "data"
        ) != formal:
            raise RuntimeError("packaged MF-1 source restart readback failed")
        if (request_json(service.base_url, f"/api/v1/source-paragraphs/{first_paragraph_id}").get(
            "data"
        ) or {}).get("paragraph") != first_paragraph:
            raise RuntimeError("packaged MF-1 paragraph restart readback failed")
        if (request_json(service.base_url, f"/api/v1/partition-plans/{plan_id}").get(
            "data"
        ) or {}).get("plan") != frozen:
            raise RuntimeError("packaged MF-1 partition restart readback failed")
        frozen_replay = request_json(
            service.base_url,
            f"/api/v1/partition-plans/{plan_id}/freeze",
            method="POST",
            payload={
                "expected_revision": 1,
                "confirmation": "freeze-work-partition-plan",
            },
        )
        if (frozen_replay.get("data") or {}).get("plan") != frozen or manifest_path.read_bytes() != manifest_raw:
            raise RuntimeError("packaged MF-1 frozen partition is not immutable/idempotent")

        mf1_receipt = {
            "schema": "model-factory-mf1a-packaged-smoke/v1",
            "project_id": project_id,
            "import_session_id": session_id,
            "source_work_id": work_id,
            "source_document_id": document_id,
            "first_paragraph_id": first_paragraph_id,
            "partition_plan_id": plan_id,
            "raw_sha256": document["raw_sha256"],
            "canonical_sha256": document["canonical_sha256"],
            "partition_root_sha256": frozen["root_sha256"],
            "partition_manifest_sha256": frozen["manifest_sha256"],
            "paragraph_count": len(paragraphs),
            "restart_readback": "pass",
            "manifest_validation": "pass",
        }
        with (home / "mf1a-packaged-smoke-receipt.json").open("xb") as handle:
            handle.write(
                json.dumps(
                    mf1_receipt,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
                + b"\n"
            )
        plan_data = mf0_plan.get("data") or {}
        if mf0_plan.get("ok") is not True or plan_data.get("stage") != "MF-0F":
            raise RuntimeError("MF-0F real validation contract is unavailable")
        if plan_data.get("language") != "zh-CN" or plan_data.get("capability") != "book_atom_extraction":
            raise RuntimeError("MF-0F scope contract mismatch")
        selection_policy = plan_data.get("selection_policy") or {}
        if selection_policy.get("training_eligibility") != "never":
            raise RuntimeError("model-selection data must be permanently never-train")
        if selection_generations.get("ok") is not True or (
            selection_generations.get("data") or {}
        ).get("generations") != []:
            raise RuntimeError("clean-home model-selection generation list is unavailable")
        if evaluation_studies.get("ok") is not True or (
            evaluation_studies.get("data") or {}
        ).get("studies") != []:
            raise RuntimeError("packaged model-selection evaluation route is unavailable")
        if selected_base != {"ok": True, "data": {"selection": None}}:
            raise RuntimeError("packaged selected-base route is unavailable")
        readiness_data = qlora_readiness.get("data") or {}
        readiness_gates = {"selected_base", "dataset", "profile", "preflight", "bootstrap"}
        if (
            qlora_readiness.get("ok") is not True
            or readiness_data.get("ready") is not False
            or set(readiness_data) != readiness_gates | {"ready"}
            or any((readiness_data.get(name) or {}).get("ready") is not False for name in readiness_gates)
        ):
            raise RuntimeError("packaged QLoRA readiness route is unavailable")
        if qlora_datasets != {"ok": True, "data": {"datasets": []}}:
            raise RuntimeError("packaged QLoRA dataset route is unavailable")
        if qlora_experiments != {"ok": True, "data": {"experiments": []}}:
            raise RuntimeError("packaged QLoRA experiment route is unavailable")
        contract_hashes = plan_data.get("contract_hashes")
        verify_packaged_mf0_contract_assets(contract_hashes)
        preflight_runner = request_bytes(service.base_url, MF0_PREFLIGHT_RUNNER_PATH)
        expected_runner_hash = contract_hashes.get("preflight_runner_sha256")
        if hashlib.sha256(preflight_runner).hexdigest() != expected_runner_hash:
            raise RuntimeError("packaged AutoDL preflight runner hash mismatch")
        qlora_runtime_runner = request_bytes(service.base_url, MF0_QLORA_RUNTIME_RUNNER_PATH)
        expected_qlora_runner_hash = contract_hashes.get("qlora_runtime_runner_sha256")
        if hashlib.sha256(qlora_runtime_runner).hexdigest() != expected_qlora_runner_hash:
            raise RuntimeError("packaged QLoRA runtime runner hash mismatch")
        database_path = home / "database" / "model-factory.sqlite3"
        with sqlite3.connect(database_path) as connection:
            table_names = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                )
            }
            databases = connection.execute("PRAGMA database_list").fetchall()
            migration_versions = [
                row[0]
                for row in connection.execute(
                    "SELECT version FROM schema_migration ORDER BY version"
                )
            ]
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
            foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchall()
        if table_names != {
            "schema_migration",
            "app_metadata",
            "remote_instance_profile",
            "autodl_preflight_attempt",
            "autodl_remote_task",
            "mf0_selection_gold_record",
            "mf0_selection_gold_item",
            "mf0_selection_gold_item_decision",
            "mf0_selection_gold_record_decision",
            "mf0_selection_gold_generation",
            "mf0_selection_gold_generation_member",
            "mf0_base_inference_pair",
            "mf0_base_inference_run",
            "mf0_base_inference_attempt",
            "mf0_model_selection_study",
            "mf0_model_selection_blind_item",
            "mf0_model_selection_blind_decision",
            "mf0_training_dataset",
            "mf0_training_dataset_member",
            "mf0_training_spec",
            "mf0_training_experiment",
            "mf0_training_phase_attempt",
            "mf0_training_checkpoint",
            "mf0_training_artifact",
            "mf0_artifact_transfer",
            "mf0_local_gguf_smoke",
            "mf_project",
            "mf_source_work",
            "mf_mf0_reserved_work",
            "mf_work_partition_plan",
            "mf_work_partition_assignment",
            "mf_work_partition_assignment_snapshot",
            "mf_source_alias",
            "mf_source_document",
            "mf_source_node",
            "mf_source_paragraph",
            "mf_source_chunk_plan",
            "mf_source_chunk",
            "mf_source_chunk_member",
            "mf_import_session",
            "mf_import_node",
            "mf_import_issue",
            "mf_atom_attempt",
            "mf_atom_candidate",
            "mf_atom_binding",
            "mf_atom_decision",
            "mf_provider_profile",
            "mf_provider_model_snapshot",
            "mf_teacher_profile",
            "mf_distillation_batch",
            "mf_teacher_role_binding",
            "mf_distillation_batch_chunk",
            "mf_distillation_attempt",
            "mf_distillation_budget_event",
            "mf_distillation_attempt_atom_attempt",
            "mf_distillation_validator_receipt",
            "mf_cross_review_unit",
            "mf_cross_review_receipt",
            "mf_sample_record",
            "mf_sample_record_candidate",
            "mf_sample_record_decision",
            "mf_training_dataset",
            "mf_training_dataset_split",
            "mf_training_dataset_member",
            "mf_training_dataset_validation",
            "mf_source_document_mf0_match",
            "mf0_training_log_cursor",
            "mf0_selection_chunk_lifecycle_event",
        }:
            raise RuntimeError(
                f"unexpected database schema at MF-0 QLoRA preparation: {table_names}"
            )
        if migration_versions != [
            "0001_bootstrap",
            "0002_autodl_profile_preflight",
            "0003_autodl_remote_task",
            "0004_autodl_remote_task_active_slot",
            "0005_mf0_selection_gold",
            "0006_mf0_base_inference",
            "0007_mf0_model_selection_evaluation",
            "0008_mf0_qlora_runtime",
            "0009_mf0_local_gguf_smoke",
            "0010_mf1_source_partition",
            "0011_mf1b_atom_candidate",
            "0012_mf3_teacher_distillation",
            "0013_mf2_training_dataset",
            "0014_mf4_autodl_fifo",
            "0015_mf4_preflight_fifo",
            "0016_mf5_training_template_estimate",
            "0017_mf5_training_log_projection",
            "0018_mf0_selection_chunk_lifecycle",
        ]:
            raise RuntimeError(f"unexpected packaged migration set: {migration_versions}")
        if integrity != "ok" or foreign_key_errors:
            raise RuntimeError(
                f"packaged database integrity failed: {integrity}; foreign keys={foreign_key_errors}"
            )
        if [(row[1], Path(row[2]).resolve()) for row in databases] != [
            ("main", database_path.resolve())
        ]:
            raise RuntimeError("an external SQLite database was attached")
        return 0
    finally:
        service.stop()


def run_gui(home: Path, *, auto_close_seconds: float | None = None) -> int:
    service: BackendService | None = None
    try:
        service = BackendService(create_desktop_app(home))
        service.start()
        width, height = load_window_size(home)
        last_size = {"width": width, "height": height}
        window = webview.create_window(
            WINDOW_TITLE,
            url=service.base_url + "/",
            js_api=NativeApi(),
            width=width,
            height=height,
            min_size=(960, 640),
            text_select=True,
        )

        def on_resized(new_width: int, new_height: int) -> None:
            last_size["width"] = new_width
            last_size["height"] = new_height

        def on_closed() -> None:
            save_window_size(home, last_size["width"], last_size["height"])

        close_coordinator = WindowCloseCoordinator(window)
        window.events.resized += on_resized
        window.events.closed += on_closed
        window.events.closing += close_coordinator.on_closing
        if auto_close_seconds is not None:

            def close_after_loaded() -> None:
                def delayed_close() -> None:
                    time.sleep(max(0.1, auto_close_seconds))
                    window.destroy()

                threading.Thread(
                    target=delayed_close,
                    name="model-factory-gui-smoke-close",
                    daemon=True,
                ).start()

            window.events.loaded += close_after_loaded
        webview.start(debug=False)
        return 0
    finally:
        if service is not None:
            service.stop()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Novel Agent Model Factory desktop launcher")
    parser.add_argument("--smoke-test", action="store_true", help="运行打包 API/数据库 smoke")
    parser.add_argument("--gui-smoke-test", action="store_true", help="运行真实关窗 smoke")
    parser.add_argument("--data-dir", help="覆盖独立应用数据目录")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    home = app_home(args.data_dir)
    log_path = configure_logging(home)
    try:
        with SingleInstanceLock(home / ".instance.lock"):
            if args.smoke_test:
                return run_smoke_test(home)
            return run_gui(home, auto_close_seconds=1.5 if args.gui_smoke_test else None)
    except Exception:
        LOG.exception("Novel Agent Model Factory failed to start")
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                0,
                f"Novel Agent 模型工厂启动失败。\n详细信息已写入：\n{log_path}",
                "Novel Agent 模型工厂",
                0x10,
            )
        except (AttributeError, OSError):
            LOG.exception("could not display native startup failure dialog")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

\n