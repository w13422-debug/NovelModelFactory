from __future__ import annotations

import asyncio
import sqlite3
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from model_factory.autodl.credentials import CredentialStore
from model_factory.autodl.profiles import AutoDLError, get_profile
from model_factory.autodl.remote_tasks import get_remote_task, remote_task_queue_status
from model_factory.autodl.ssh import SshBackend, verify_known_host
from model_factory.mf0.training_runtime_service import (
    PHASES,
    artifact_summary,
    automatic_continuation_pending,
    continue_automatic_pipeline_if_pending,
    create_phase_attempt,
    download_artifact,
    local_gguf_smoke_summary,
    pending_automatic_continuation,
    phase_attempt_summary,
    project_remote_training_events,
    reconcile_phase_task,
    run_local_gguf_smoke,
    submit_phase_task,
    transfer_summary,
)


router = APIRouter(prefix="/api/v1/mf0/qlora", tags=["mf0-qlora-runtime"])


class SubmitPhaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    execution_mode: Literal["stepwise", "automatic"] = "stepwise"
    request_id: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{2,79}$"
    )
    resume_of_attempt_id: str | None = Field(default=None, min_length=3, max_length=160)
    confirmation: Literal["submit-frozen-training-phase"]


class DownloadArtifactRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation: Literal["download-frozen-training-artifact"]


class LocalGgufSmokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_id: str = Field(min_length=3, max_length=200)
    llama_cli_path: str = Field(min_length=1, max_length=32767)
    confirmation: Literal["run-local-gguf-smoke"]


def _connection(request: Request) -> sqlite3.Connection:
    return request.app.state.database


def _known_hosts_path(request: Request, relative_path: str) -> Path:
    home: Path = request.app.state.home
    candidate = (home / relative_path).resolve()
    if home != candidate and home not in candidate.parents:
        raise AutoDLError("known_hosts_path_invalid", "known_hosts路径越界")
    return candidate


async def _remote_context(request: Request, profile_id: str):
    profile = get_profile(_connection(request), profile_id)
    if not profile.enabled or profile.instance_marker is None:
        raise AutoDLError("training_profile_not_ready", "AutoDL Profile尚未就绪", status_code=409)
    known_hosts_path = _known_hosts_path(request, profile.known_hosts_relpath)
    verify_known_host(profile, known_hosts_path)
    backend: SshBackend = request.app.state.ssh_backend
    probe = await asyncio.to_thread(backend.probe_host_key, profile)
    if probe.algorithm != profile.hostkey_algorithm or probe.fingerprint != profile.hostkey_sha256:
        raise AutoDLError("host_key_changed", "AutoDL主机指纹已经变化", status_code=409)
    store: CredentialStore = request.app.state.credential_store
    secret = (
        await asyncio.to_thread(store.get, profile.credential_ref)
        if profile.credential_ref is not None
        else None
    )
    return profile, known_hosts_path, backend, secret


@router.get("/experiments/{experiment_id}/runtime")
async def runtime_summary(request: Request, experiment_id: str) -> dict:
    connection = _connection(request)
    pending = pending_automatic_continuation(connection, experiment_id)
    if pending is not None:
        profile, known_hosts_path, backend, secret = await _remote_context(
            request, pending.profile_id
        )
        continue_automatic_pipeline_if_pending(
            connection=connection,
            data_home=request.app.state.home,
            backend=backend,
            profile=profile,
            secret=secret,
            known_hosts_path=known_hosts_path,
            completed=pending,
        )
    return {
        "ok": True,
        "data": {
            "attempts": phase_attempt_summary(connection, experiment_id),
            "artifacts": artifact_summary(connection, experiment_id),
            "transfers": transfer_summary(connection, experiment_id),
            "local_gguf_smokes": local_gguf_smoke_summary(connection, experiment_id),
        },
    }


@router.post("/experiments/{experiment_id}/local-gguf-smoke")
async def local_gguf_smoke(
    request: Request, experiment_id: str, payload: LocalGgufSmokeRequest
) -> dict:
    result = run_local_gguf_smoke(
        _connection(request),
        request.app.state.home,
        experiment_id=experiment_id,
        artifact_id=payload.artifact_id,
        llama_cli_path=payload.llama_cli_path,
    )
    return {"ok": True, "data": result}


@router.post("/experiments/{experiment_id}/artifacts/{artifact_id}/download")
async def download_frozen_artifact(
    request: Request,
    experiment_id: str,
    artifact_id: str,
    _payload: DownloadArtifactRequest,
) -> dict:
    connection = _connection(request)
    experiment = connection.execute(
        "SELECT profile_id FROM mf0_training_experiment WHERE id = ?", (experiment_id,)
    ).fetchone()
    if experiment is None:
        raise AutoDLError("training_experiment_not_found", "训练实验不存在", status_code=404)
    profile, known_hosts_path, backend, secret = await _remote_context(
        request, str(experiment["profile_id"])
    )
    # The application owns one SQLite connection on its event-loop thread.
    # Keep database state transitions on that thread; the service streams the
    # remote file in bounded chunks and persists a resumable offset itself.
    download_artifact(
        connection=connection,
        data_home=request.app.state.home,
        backend=backend,
        profile=profile,
        secret=secret,
        known_hosts_path=known_hosts_path,
        experiment_id=experiment_id,
        artifact_id=artifact_id,
    )
    artifact = connection.execute(
        "SELECT * FROM mf0_training_artifact WHERE id = ? AND experiment_id = ?",
        (artifact_id, experiment_id),
    ).fetchone()
    assert artifact is not None
    return {"ok": True, "data": dict(artifact)}


@router.post("/experiments/{experiment_id}/phases/{phase}/submit")
async def submit_phase(
    request: Request,
    experiment_id: str,
    phase: str,
    payload: SubmitPhaseRequest,
) -> dict:
    if phase not in PHASES:
        raise AutoDLError("training_phase_invalid", "训练阶段无效", status_code=404)
    connection = _connection(request)
    experiment = connection.execute(
        "SELECT profile_id FROM mf0_training_experiment WHERE id = ?", (experiment_id,)
    ).fetchone()
    if experiment is None:
        raise AutoDLError("training_experiment_not_found", "训练实验不存在", status_code=404)
    request_id = payload.request_id or f"mf0-qlora-{uuid.uuid4().hex}"
    task, _attempt, _plan, _created = create_phase_attempt(
        connection,
        request.app.state.home,
        experiment_id=experiment_id,
        phase=phase,
        execution_mode=payload.execution_mode,
        request_id=request_id,
        resume_of_attempt_id=payload.resume_of_attempt_id,
    )
    if task.state == "queued" and not remote_task_queue_status(connection, task.id)["claimable"]:
        return {"ok": True, "data": task.as_dict()}
    if task.state in {"queued", "submitting", "remote_unknown"}:
        profile, known_hosts_path, backend, secret = await _remote_context(
            request, str(experiment["profile_id"])
        )
        task = submit_phase_task(
            connection=connection,
            data_home=request.app.state.home,
            backend=backend,
            profile=profile,
            secret=secret,
            known_hosts_path=known_hosts_path,
            task=task,
        )
    return {"ok": True, "data": task.as_dict()}


@router.get("/remote-tasks/{task_id}")
async def remote_task(request: Request, task_id: str) -> dict:
    connection = _connection(request)
    task = get_remote_task(connection, task_id)
    if task.phase not in PHASES:
        return {"ok": True, "data": task.as_dict()}
    should_reconcile = task.state in {"running", "remote_unknown"}
    should_continue = automatic_continuation_pending(connection, task)
    if not should_reconcile and not should_continue:
        return {"ok": True, "data": task.as_dict()}
    profile, known_hosts_path, backend, secret = await _remote_context(request, task.profile_id)
    if should_reconcile:
        task = reconcile_phase_task(
            connection=connection,
            data_home=request.app.state.home,
            backend=backend,
            profile=profile,
            secret=secret,
            known_hosts_path=known_hosts_path,
            task=task,
        )
    else:
        continue_automatic_pipeline_if_pending(
            connection=connection,
            data_home=request.app.state.home,
            backend=backend,
            profile=profile,
            secret=secret,
            known_hosts_path=known_hosts_path,
            completed=task,
        )
        task = get_remote_task(connection, task.id)
    return {"ok": True, "data": task.as_dict()}


@router.get("/remote-tasks/{task_id}/events")
async def remote_task_events(request: Request, task_id: str) -> dict:
    connection = _connection(request)
    task = get_remote_task(connection, task_id)
    if task.phase not in PHASES:
        raise AutoDLError("training_phase_invalid", "training phase is invalid", status_code=404)
    if task.state in {"queued", "submitting"}:
        raise AutoDLError(
            "training_events_not_available",
            "training events are not available before the remote phase starts",
            status_code=409,
        )
    profile, known_hosts_path, backend, secret = await _remote_context(request, task.profile_id)
    projection = project_remote_training_events(
        connection=connection,
        data_home=request.app.state.home,
        backend=backend,
        profile=profile,
        secret=secret,
        known_hosts_path=known_hosts_path,
        task=task,
    )
    return {"ok": True, "data": projection}
