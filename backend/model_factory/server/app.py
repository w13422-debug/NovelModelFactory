from __future__ import annotations

import asyncio
import sqlite3
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from model_factory import __version__
from model_factory.autodl.api import router as autodl_router
from model_factory.autodl.credentials import CredentialStore, WindowsCredentialStore
from model_factory.autodl.preflight import recover_stale_preflight_attempts
from model_factory.autodl.profiles import AutoDLError
from model_factory.autodl.remote_tasks import reset_local_preflight_claims
from model_factory.autodl.ssh import ParamikoSshBackend, SshBackend
from model_factory.candidates.api import router as candidates_router
from model_factory.core.controller_lock import ControllerLock
from model_factory.core.database import connect_database, migrate, schema_version
from model_factory.datasets.api import router as datasets_router
from model_factory.mf0.contracts import (
    mf0_plan_summary,
    preflight_runner_path,
    qlora_runtime_runner_path,
)
from model_factory.mf0.evaluation_api import router as evaluation_router
from model_factory.mf0.gold_api import router as gold_router
from model_factory.mf0.gold_service import GoldAuthoringError
from model_factory.mf0.inference_api import router as inference_router
from model_factory.mf0.selection import SelectionPreparationError
from model_factory.mf0.selection_service import (
    SelectionSource,
    create_selection_generation,
    list_selection_generations,
)
from model_factory.mf0.training_api import router as training_router
from model_factory.mf0.training_runtime_api import router as training_runtime_router
from model_factory.mf0.training_runtime_service import (
    recover_stale_artifact_transfers,
    recover_stale_training_experiments,
)
from model_factory.partitions.api import router as partitions_router
from model_factory.projects.api import router as projects_router
from model_factory.projects.errors import Mf1DataError
from model_factory.sources.api import router as sources_router
from model_factory.teachers.api import router as teachers_router
from model_factory.teachers.errors import TeacherError
from model_factory.teachers.provider import ClientFactory
from model_factory.teachers.service import TeacherService

API_PREFIX = "/api/v1"


class Mf0SelectionSourceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    title: str = ""
    author: str = ""


class Mf0SelectionPrepareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sources: list[Mf0SelectionSourceRequest] = Field(min_length=5)
    target_chunks: int = Field(default=200, ge=150, le=300)
    confirmation: Literal["permanent-never-train"]


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "data": data}


def create_app(
    *,
    data_dir: str | Path,
    frontend_dist: str | Path | None = None,
    credential_store: CredentialStore | None = None,
    ssh_backend: SshBackend | None = None,
    teacher_client_factory: ClientFactory | None = None,
) -> FastAPI:
    home = Path(data_dir).expanduser().resolve()
    database_dir = home / "database"
    workspace_dir = home / "workspace"
    cache_dir = home / "cache"
    for directory in (database_dir, workspace_dir, cache_dir):
        directory.mkdir(parents=True, exist_ok=True)

    database_path = database_dir / "model-factory.sqlite3"
    selection_output_root = workspace_dir / "mf0" / "model-selection" / "generations"
    selection_gold_root = workspace_dir / "mf0" / "model-selection" / "gold"
    migrations_dir = Path(__file__).resolve().parents[1] / "core" / "migrations"

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        controller_lock = ControllerLock(home / "locks" / "controller.lock")
        controller_lock.acquire()
        connection: sqlite3.Connection | None = None
        try:
            connection = connect_database(database_path)
            migrate(connection, migrations_dir)
            recover_stale_preflight_attempts(connection)
            recover_stale_training_experiments(connection)
            recover_stale_artifact_transfers(connection, home)
            TeacherService(
                connection,
                home,
                credential_store or WindowsCredentialStore(),
                client_factory=teacher_client_factory,
            ).recover_stale_attempts()
            app.state.database = connection
            app.state.home = home
            app.state.database_path = database_path
            app.state.selection_output_root = selection_output_root
            app.state.selection_gold_root = selection_gold_root
            app.state.workspace_root = workspace_dir
            app.state.credential_store = credential_store or WindowsCredentialStore()
            app.state.ssh_backend = ssh_backend or ParamikoSshBackend()
            app.state.teacher_client_factory = teacher_client_factory
            yield
        finally:
            reset_local_preflight_claims()
            if connection is not None:
                connection.close()
            controller_lock.release()

    app = FastAPI(
        title="Novel Agent Model Factory",
        version=__version__,
        docs_url=f"{API_PREFIX}/docs",
        redoc_url=None,
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def request_identity(request: Request, call_next):
        supplied = request.headers.get("X-Request-ID", "")
        request_id = (
            supplied
            if 3 <= len(supplied) <= 80
            and all(character.isalnum() or character in "._-" for character in supplied)
            else f"request-{uuid.uuid4().hex}"
        )
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
        # Never echo request inputs. An invalid sibling field could otherwise expose a secret.
        issues = [
            {
                "location": [str(item) for item in issue.get("loc", ())],
                "message": str(issue.get("msg", "invalid input")),
                "type": str(issue.get("type", "validation_error")),
            }
            for issue in error.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "ok": False,
                "error": {
                    "code": "request_validation_error",
                    "message": "请求参数无效",
                    "details": {"issues": issues},
                    "request_id": request.state.request_id,
                },
            },
        )

    @app.exception_handler(AutoDLError)
    async def autodl_error(request: Request, error: AutoDLError) -> JSONResponse:
        return JSONResponse(
            status_code=error.status_code,
            content={
                "ok": False,
                "error": {
                    "code": error.code,
                    "message": str(error),
                    "details": error.details,
                    "request_id": request.state.request_id,
                },
            },
        )

    @app.exception_handler(sqlite3.Error)
    async def sqlite_error(request: Request, error: sqlite3.Error) -> JSONResponse:
        return JSONResponse(
            status_code=500,
            content={
                "ok": False,
                "error": {
                    "code": "database_error",
                    "message": "本地数据库操作失败",
                    "details": {"type": type(error).__name__},
                    "request_id": request.state.request_id,
                },
            },
        )

    @app.exception_handler(SelectionPreparationError)
    async def selection_error(request: Request, error: SelectionPreparationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "ok": False,
                "error": {
                    "code": "selection_preparation_error",
                    "message": str(error),
                    "details": {},
                    "request_id": request.state.request_id,
                },
            },
        )

    @app.exception_handler(GoldAuthoringError)
    async def gold_authoring_error(request: Request, error: GoldAuthoringError) -> JSONResponse:
        return JSONResponse(
            status_code=error.status_code,
            content={
                "ok": False,
                "error": {
                    "code": error.code,
                    "message": str(error),
                    "details": error.details,
                    "request_id": request.state.request_id,
                },
            },
        )

    @app.exception_handler(Mf1DataError)
    async def mf1_data_error(request: Request, error: Mf1DataError) -> JSONResponse:
        return JSONResponse(
            status_code=error.status_code,
            content={
                "ok": False,
                "error": {
                    "code": error.code,
                    "message": str(error),
                    "details": error.details,
                    "request_id": request.state.request_id,
                },
            },
        )

    @app.exception_handler(TeacherError)
    async def teacher_error(request: Request, error: TeacherError) -> JSONResponse:
        return JSONResponse(
            status_code=error.status_code,
            content={
                "ok": False,
                "error": {
                    "code": error.code,
                    "message": str(error),
                    "details": {**error.details, "retryable": error.retryable},
                    "request_id": request.state.request_id,
                },
            },
        )

    @app.get(f"{API_PREFIX}/health")
    async def health(request: Request) -> dict[str, Any]:
        connection: sqlite3.Connection = request.app.state.database
        connection.execute("SELECT 1").fetchone()
        return _ok(
            {
                "status": "ok",
                "product": "Novel Agent Model Factory",
                "version": __version__,
                "schema_version": schema_version(connection),
                "language": "zh-CN",
                "capability": "book_atom_extraction",
            }
        )

    @app.get(f"{API_PREFIX}/version")
    async def version() -> dict[str, Any]:
        return _ok(
            {
                "version": __version__,
                "api": "v1",
                "stage": "MF-2",
                "runtime": "local-only",
            }
        )

    @app.get(f"{API_PREFIX}/mf0/plan")
    async def mf0_plan() -> dict[str, Any]:
        return _ok(mf0_plan_summary())

    @app.get(f"{API_PREFIX}/mf0/preflight-runner", response_class=FileResponse)
    async def mf0_preflight_runner() -> FileResponse:
        return FileResponse(
            preflight_runner_path(),
            media_type="text/x-python",
            filename="mf0_preflight.py",
        )

    @app.get(f"{API_PREFIX}/mf0/qlora-runtime-runner", response_class=FileResponse)
    async def mf0_qlora_runtime_runner() -> FileResponse:
        return FileResponse(
            qlora_runtime_runner_path(),
            media_type="text/x-python",
            filename="mf0_qlora_runtime.py",
        )

    @app.get(f"{API_PREFIX}/mf0/selection/generations")
    async def mf0_selection_generations(request: Request) -> dict[str, Any]:
        output_root: Path = request.app.state.selection_output_root
        generations = await asyncio.to_thread(list_selection_generations, output_root)
        return _ok({"generations": generations})

    @app.post(f"{API_PREFIX}/mf0/selection/generations")
    async def mf0_prepare_selection_generation(
        request: Request, payload: Mf0SelectionPrepareRequest
    ) -> dict[str, Any]:
        output_root: Path = request.app.state.selection_output_root
        sources = [
            SelectionSource(Path(source.path), source.title, source.author)
            for source in payload.sources
        ]
        result = await asyncio.to_thread(
            create_selection_generation,
            sources=sources,
            output_root=output_root,
            target_chunks=payload.target_chunks,
        )
        return _ok(result)

    app.include_router(autodl_router)
    app.include_router(gold_router)
    app.include_router(inference_router)
    app.include_router(evaluation_router)
    app.include_router(training_router)
    app.include_router(training_runtime_router)
    app.include_router(projects_router)
    app.include_router(partitions_router)
    app.include_router(sources_router)
    app.include_router(candidates_router)
    app.include_router(teachers_router)
    app.include_router(datasets_router)

    if frontend_dist is not None:
        frontend_path = Path(frontend_dist).resolve()
        if not (frontend_path / "index.html").is_file():
            raise FileNotFoundError(f"frontend build not found: {frontend_path}")
        app.mount("/", StaticFiles(directory=frontend_path, html=True), name="frontend")

    return app
