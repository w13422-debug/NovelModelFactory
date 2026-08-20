from __future__ import annotations

import asyncio
import sqlite3
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from model_factory.autodl.credentials import CredentialStore
from model_factory.autodl.profiles import AutoDLError, get_profile
from model_factory.autodl.remote_tasks import get_remote_task, remote_task_queue_status
from model_factory.autodl.ssh import SshBackend, verify_known_host
from model_factory.mf0.inference_service import (
    INFERENCE_PHASE,
    create_inference_pair,
    create_inference_remote_task,
    get_inference_pair,
    get_inference_readiness,
    list_inference_pairs,
    reconcile_inference_task,
    submit_inference_task,
)


router = APIRouter(prefix="/api/v1/mf0/inference", tags=["mf0-inference"])


class CreateInferencePairRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile_id: str = Field(min_length=1, max_length=128)
    selection_generation_id: str = Field(min_length=1, max_length=128)
    gold_generation_id: str = Field(min_length=1, max_length=128)
    confirmation: Literal["run-real-base-model-selection"]


class SubmitInferenceCandidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{2,79}$")


def _connection(request: Request) -> sqlite3.Connection:
    return request.app.state.database


def _paths(request: Request) -> tuple[Path, Path, Path]:
    return (
        request.app.state.home,
        request.app.state.selection_output_root,
        request.app.state.selection_gold_root,
    )


def _known_hosts_path(request: Request, relative_path: str) -> Path:
    home: Path = request.app.state.home
    candidate = (home / relative_path).resolve()
    if home != candidate and home not in candidate.parents:
        raise AutoDLError("known_hosts_path_invalid", "known_hosts 路径越过数据目录")
    return candidate


async def _verified_remote_context(request: Request, profile_id: str):
    profile = get_profile(_connection(request), profile_id)
    if not profile.enabled:
        raise AutoDLError("profile_disabled", "AutoDL 实例配置已禁用", status_code=409)
    if profile.instance_marker is None:
        raise AutoDLError("instance_marker_required", "必须先完成 host preflight", status_code=409)
    known_hosts_path = _known_hosts_path(request, profile.known_hosts_relpath)
    verify_known_host(profile, known_hosts_path)
    backend: SshBackend = request.app.state.ssh_backend
    probe = await asyncio.to_thread(backend.probe_host_key, profile)
    if probe.algorithm != profile.hostkey_algorithm or probe.fingerprint != profile.hostkey_sha256:
        raise AutoDLError("host_key_changed", "远端主机指纹已经变化", status_code=409)
    store: CredentialStore = request.app.state.credential_store
    secret = (
        await asyncio.to_thread(store.get, profile.credential_ref)
        if profile.credential_ref is not None
        else None
    )
    return profile, known_hosts_path, backend, secret


@router.get("/readiness")
async def readiness(
    request: Request,
    profile_id: str = Query(default="", max_length=128),
) -> dict:
    _home, selection_root, gold_root = _paths(request)
    return {
        "ok": True,
        "data": get_inference_readiness(
            _connection(request),
            selection_output_root=selection_root,
            gold_root=gold_root,
            profile_id=profile_id,
        ),
    }


@router.post("/pairs")
async def create_pair(request: Request, payload: CreateInferencePairRequest) -> dict:
    home, selection_root, gold_root = _paths(request)
    data = create_inference_pair(
        _connection(request),
        data_home=home,
        selection_output_root=selection_root,
        gold_root=gold_root,
        profile_id=payload.profile_id,
        selection_generation_id=payload.selection_generation_id,
        gold_generation_id=payload.gold_generation_id,
        confirmation=payload.confirmation,
    )
    return {"ok": True, "data": data}


@router.get("/pairs")
async def pairs(request: Request) -> dict:
    return {
        "ok": True,
        "data": {"pairs": list_inference_pairs(_connection(request))},
    }


@router.get("/pairs/{pair_id}")
async def pair(request: Request, pair_id: str) -> dict:
    connection = _connection(request)
    summary = get_inference_pair(connection, pair_id)
    active = next(
        (
            item
            for item in summary["runs"]
            if item["remote_task_id"]
            and item["state"] in {"submitting", "running", "remote_unknown"}
        ),
        None,
    )
    if active is not None:
        task = get_remote_task(connection, active["remote_task_id"])
        profile, known_hosts_path, backend, secret = await _verified_remote_context(
            request, task.profile_id
        )
        reconcile_inference_task(
            connection=connection,
            data_home=request.app.state.home,
            backend=backend,
            profile=profile,
            secret=secret,
            known_hosts_path=known_hosts_path,
            task=task,
        )
        summary = get_inference_pair(connection, pair_id)
    return {"ok": True, "data": summary}


@router.post("/pairs/{pair_id}/candidates/{candidate_id}/submit")
async def submit_candidate(
    request: Request,
    pair_id: str,
    candidate_id: str,
    payload: SubmitInferenceCandidateRequest,
) -> dict:
    connection = _connection(request)
    summary = get_inference_pair(connection, pair_id)
    run = next((item for item in summary["runs"] if item["candidate_id"] == candidate_id), None)
    if run is None:
        raise AutoDLError("inference_candidate_not_found", "基础模型候选不存在", status_code=404)
    if run["state"] == "succeeded":
        return {"ok": True, "data": summary}
    # Validate durable local prerequisites before enqueueing, but defer remote
    # probing, credential access and SSH until this task is the claimable head.
    profile = get_profile(connection, summary["profile_id"])
    if not profile.enabled:
        raise AutoDLError("profile_disabled", "AutoDL 实例配置已禁用", status_code=409)
    if profile.instance_marker is None:
        raise AutoDLError("instance_marker_required", "必须先完成 host preflight", status_code=409)
    verify_known_host(profile, _known_hosts_path(request, profile.known_hosts_relpath))
    request_id = payload.request_id or f"mf0-inference-{uuid.uuid4().hex}"
    task, run_row, _created = create_inference_remote_task(
        connection,
        pair_id=pair_id,
        candidate_id=candidate_id,
        request_id=request_id,
    )
    if task.phase != INFERENCE_PHASE:
        raise AutoDLError("remote_task_phase_mismatch", "远程任务阶段不匹配")
    if task.state == "queued" and not remote_task_queue_status(connection, task.id)["claimable"]:
        return {"ok": True, "data": get_inference_pair(connection, pair_id)}
    if task.state in {"queued", "submitting", "remote_unknown"}:
        profile, known_hosts_path, backend, secret = await _verified_remote_context(
            request, summary["profile_id"]
        )
        submit_inference_task(
            connection=connection,
            data_home=request.app.state.home,
            backend=backend,
            profile=profile,
            secret=secret,
            known_hosts_path=known_hosts_path,
            task=task,
            run=run_row,
        )
    return {"ok": True, "data": get_inference_pair(connection, pair_id)}
