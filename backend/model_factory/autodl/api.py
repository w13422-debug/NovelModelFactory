from __future__ import annotations

import asyncio
import sqlite3
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from model_factory.autodl.credentials import CredentialStore
from model_factory.autodl.preflight import (
    RemotePreflightResult,
    create_attempt,
    execute_remote_preflight,
    find_attempt_by_request,
    get_attempt,
    list_attempts,
    persist_remote_result,
    preflight_queue_status,
    recover_interrupted_preflight_attempt,
    transition_attempt,
)
from model_factory.autodl.remote_tasks import (
    BOOTSTRAP_PHASE,
    claim_preflight_remote_task,
    create_bootstrap_task,
    current_toolchain_lock_sha256,
    execute_remote_bootstrap,
    find_remote_task_by_request,
    get_remote_task,
    has_succeeded_bootstrap,
    list_remote_tasks,
    persist_bootstrap_submission,
    persist_reconcile_result,
    reconcile_remote_task,
    remote_task_queue_status,
    transition_remote_task,
)
from model_factory.autodl.profiles import (
    AutoDLError,
    bind_instance_marker,
    confirm_host_key,
    create_profile,
    get_profile,
    list_profiles,
    parse_ssh_command,
)
from model_factory.autodl.ssh import (
    SshBackend,
    verify_known_host,
    write_confirmed_host_key,
)


router = APIRouter(prefix="/api/v1/autodl", tags=["autodl"])


class ParseSshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command: str = Field(min_length=1, max_length=2048)


class CreateProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(ge=1, le=65535)
    username: str = Field(min_length=1, max_length=64)
    auth_kind: Literal["password", "private_key"]
    identity_file: str | None = Field(default=None, max_length=1024)
    secret: SecretStr | None = None


class ProbeHostKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation: Literal["confirm-exact-host-key"] | None = None
    expected_algorithm: str | None = Field(default=None, max_length=80)
    expected_fingerprint: str | None = Field(default=None, max_length=80)


class StartPreflightRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phase: Literal["host", "training"] = "host"
    request_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{2,79}$")


class StartToolchainBootstrapRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{2,79}$")


def _connection(request: Request) -> sqlite3.Connection:
    return request.app.state.database


def _known_hosts_path(request: Request, relative_path: str) -> Path:
    home: Path = request.app.state.home
    candidate = (home / relative_path).resolve()
    if home != candidate and home not in candidate.parents:
        raise AutoDLError(
            "known_hosts_path_invalid", "known_hosts 路径越过数据目录", status_code=409
        )
    return candidate


def _remote_task_payload(connection: sqlite3.Connection, task) -> dict:
    return {**task.as_dict(), **remote_task_queue_status(connection, task.id)}


async def _verify_profile_before_remote_operation(request: Request, profile_id: str):
    connection = _connection(request)
    profile = get_profile(connection, profile_id)
    if not profile.enabled:
        raise AutoDLError("profile_disabled", "AutoDL 实例配置已禁用", status_code=409)
    known_hosts_path = _known_hosts_path(request, profile.known_hosts_relpath)
    verify_known_host(profile, known_hosts_path)
    backend: SshBackend = request.app.state.ssh_backend
    current_key = await asyncio.to_thread(backend.probe_host_key, profile)
    if (
        current_key.algorithm != profile.hostkey_algorithm
        or current_key.fingerprint != profile.hostkey_sha256
    ):
        raise AutoDLError(
            "host_key_changed", "远端主机指纹已经变化，远端操作已阻断", status_code=409
        )
    return profile, known_hosts_path, backend


@router.post("/profiles/parse-ssh")
async def parse_ssh(payload: ParseSshRequest) -> dict:
    return {"ok": True, "data": parse_ssh_command(payload.command).as_dict()}


@router.get("/profiles")
async def profiles(request: Request) -> dict:
    return {
        "ok": True,
        "data": {"profiles": [item.public_dict() for item in list_profiles(_connection(request))]},
    }


@router.post("/profiles")
async def add_profile(request: Request, payload: CreateProfileRequest) -> dict:
    store: CredentialStore = request.app.state.credential_store
    profile_id = f"autodl-{uuid.uuid4().hex}"
    secret = payload.secret.get_secret_value() if payload.secret is not None else None
    if payload.auth_kind == "password" and not secret:
        raise AutoDLError("credential_missing", "密码认证必须提供密码")
    credential_ref: str | None = None
    if secret:
        credential_ref = await asyncio.to_thread(store.put, profile_id, secret)
    try:
        profile = create_profile(
            _connection(request),
            profile_id=profile_id,
            name=payload.name,
            host=payload.host,
            port=payload.port,
            username=payload.username,
            auth_kind=payload.auth_kind,
            credential_ref=credential_ref,
            identity_file=payload.identity_file,
        )
    except Exception:
        if credential_ref:
            await asyncio.to_thread(store.delete, credential_ref)
        raise
    return {"ok": True, "data": profile.public_dict()}


@router.post("/profiles/{profile_id}/probe-host-key")
async def probe_host_key(request: Request, profile_id: str, payload: ProbeHostKeyRequest) -> dict:
    connection = _connection(request)
    profile = get_profile(connection, profile_id)
    backend: SshBackend = request.app.state.ssh_backend
    probe = await asyncio.to_thread(backend.probe_host_key, profile)
    endpoint = profile.host if profile.port == 22 else f"[{profile.host}]:{profile.port}"
    if profile.hostkey_sha256 is not None:
        if (
            profile.hostkey_algorithm != probe.algorithm
            or profile.hostkey_sha256 != probe.fingerprint
        ):
            raise AutoDLError(
                "host_key_changed",
                "远端主机指纹与已确认记录不同，已阻断连接",
                status_code=409,
                details={"endpoint": endpoint},
            )
        verify_known_host(profile, _known_hosts_path(request, profile.known_hosts_relpath))
        return {
            "ok": True,
            "data": {
                "endpoint": endpoint,
                "algorithm": probe.algorithm,
                "fingerprint": probe.fingerprint,
                "state": "trusted",
                "confirmation_required": False,
            },
        }

    if payload.confirmation is None:
        return {
            "ok": True,
            "data": {
                "endpoint": endpoint,
                "algorithm": probe.algorithm,
                "fingerprint": probe.fingerprint,
                "state": "confirmation_required",
                "confirmation_required": True,
            },
        }
    if (
        payload.confirmation != "confirm-exact-host-key"
        or payload.expected_algorithm != probe.algorithm
        or payload.expected_fingerprint != probe.fingerprint
    ):
        raise AutoDLError(
            "host_key_confirmation_stale",
            "确认内容与重新探测到的主机指纹不一致",
            status_code=409,
        )
    known_hosts = _known_hosts_path(request, profile.known_hosts_relpath)
    await asyncio.to_thread(write_confirmed_host_key, known_hosts, profile, probe)
    confirmed = confirm_host_key(
        connection,
        profile.id,
        algorithm=probe.algorithm,
        fingerprint=probe.fingerprint,
    )
    return {
        "ok": True,
        "data": {
            "endpoint": endpoint,
            "algorithm": probe.algorithm,
            "fingerprint": probe.fingerprint,
            "state": "trusted",
            "confirmation_required": False,
            "profile": confirmed.public_dict(),
        },
    }


@router.post("/profiles/{profile_id}/preflight")
async def start_preflight(
    request: Request, profile_id: str, payload: StartPreflightRequest
) -> dict:
    connection = _connection(request)
    profile = get_profile(connection, profile_id)
    if not profile.enabled:
        raise AutoDLError("profile_disabled", "AutoDL 实例配置已禁用", status_code=409)
    request_id = payload.request_id or f"preflight-{uuid.uuid4().hex}"
    existing = find_attempt_by_request(connection, request_id)
    if existing is not None:
        if existing.profile_id != profile.id or existing.phase != payload.phase:
            raise AutoDLError(
                "request_id_conflict",
                "request_id 已用于另一项 preflight",
                status_code=409,
            )
        queue = preflight_queue_status(connection, existing)
        if existing.state != "queued" or not queue["claimable"]:
            return {
                "ok": True,
                "data": {
                    **existing.as_dict(),
                    **queue,
                    "idempotent_replay": True,
                },
            }
    if payload.phase == "training" and not has_succeeded_bootstrap(
        connection,
        profile_id=profile.id,
        toolchain_lock_sha256=current_toolchain_lock_sha256(),
    ):
        raise AutoDLError(
            "toolchain_bootstrap_required",
            "training preflight 仅允许使用该实例上同一冻结 toolchain lock 已成功的 bootstrap 任务",
            status_code=409,
        )
    if existing is None:
        attempt, created = create_attempt(
            connection, profile_id=profile.id, phase=payload.phase, request_id=request_id
        )
        idempotent_replay = not created
    else:
        attempt = existing
        idempotent_replay = True

    queue = preflight_queue_status(connection, attempt)
    if not queue["claimable"]:
        return {
            "ok": True,
            "data": {**attempt.as_dict(), **queue, "idempotent_replay": idempotent_replay},
        }

    known_hosts_path = _known_hosts_path(request, profile.known_hosts_relpath)
    verify_known_host(profile, known_hosts_path)
    backend: SshBackend = request.app.state.ssh_backend
    current_key = await asyncio.to_thread(backend.probe_host_key, profile)
    if (
        current_key.algorithm != profile.hostkey_algorithm
        or current_key.fingerprint != profile.hostkey_sha256
    ):
        raise AutoDLError(
            "host_key_changed", "远端主机指纹已经变化，preflight 已阻断", status_code=409
        )

    store: CredentialStore = request.app.state.credential_store
    secret = (
        await asyncio.to_thread(store.get, profile.credential_ref)
        if profile.credential_ref is not None
        else None
    )

    claimed = False
    try:
        claim_preflight_remote_task(connection, attempt.remote_task_id)
        claimed = True
        attempt = transition_attempt(
            connection, attempt.id, expected_state="staging", state="running"
        )
        try:
            result = await asyncio.to_thread(
                execute_remote_preflight,
                backend=backend,
                profile=profile,
                secret=secret,
                known_hosts_path=known_hosts_path,
                attempt=attempt,
            )
        except AutoDLError as error:
            result = RemotePreflightResult(
                marker=profile.instance_marker or "",
                state="remote_unknown" if error.code == "remote_unknown" else "failed",
                exit_code=None,
                error_code=error.code,
                receipt_bytes=None,
                stdout=b"",
                stderr=str(error).encode("utf-8"),
            )
        if result.marker:
            profile = bind_instance_marker(connection, profile.id, result.marker)
        final = persist_remote_result(
            connection=connection,
            data_home=request.app.state.home,
            attempt=attempt,
            result=result,
        )
    except BaseException:
        # The remote worker is synchronous.  Once this request loses its local
        # execution path, no detached task can reconcile the claimed FIFO slot.
        # Settle it before re-raising cancellation/programming/storage errors.
        # Only settle when THIS request actually won the claim: a losing replay
        # of the same request_id must not fail the live attempt that another
        # in-process request claimed between our claimable check and claim.
        if claimed:
            recover_interrupted_preflight_attempt(connection, attempt.id)
        raise
    return {
        "ok": True,
        "data": {
            **final.as_dict(),
            **preflight_queue_status(connection, final),
            "idempotent_replay": idempotent_replay,
        },
    }


@router.get("/preflights")
async def preflights(request: Request, profile_id: str | None = None) -> dict:
    return {
        "ok": True,
        "data": {
            "preflights": [
                {**item.as_dict(), **preflight_queue_status(_connection(request), item)}
                for item in list_attempts(_connection(request), profile_id)
            ]
        },
    }


@router.get("/preflights/{attempt_id}")
async def preflight(request: Request, attempt_id: str) -> dict:
    connection = _connection(request)
    attempt = get_attempt(connection, attempt_id)
    return {
        "ok": True,
        "data": {**attempt.as_dict(), **preflight_queue_status(connection, attempt)},
    }


@router.post("/profiles/{profile_id}/toolchain-bootstrap")
async def start_toolchain_bootstrap(
    request: Request, profile_id: str, payload: StartToolchainBootstrapRequest
) -> dict:
    connection = _connection(request)
    profile = get_profile(connection, profile_id)
    request_id = payload.request_id or f"bootstrap-{uuid.uuid4().hex}"
    existing = find_remote_task_by_request(connection, request_id)
    if existing is not None:
        if existing.profile_id != profile.id or existing.phase != BOOTSTRAP_PHASE:
            raise AutoDLError(
                "request_id_conflict", "request_id 已用于另一项 AutoDL 远端任务", status_code=409
            )
        if existing.state not in {"queued", "submitting", "remote_unknown"}:
            return {
                "ok": True,
                "data": {
                    **_remote_task_payload(connection, existing),
                    "idempotent_replay": True,
                },
            }
    if profile.instance_marker is None:
        raise AutoDLError(
            "instance_marker_required",
            "必须先完成 host preflight 并确认远端实例 marker，才能提交工具链 bootstrap",
            status_code=409,
        )
    task, created = create_bootstrap_task(connection, profile_id=profile.id, request_id=request_id)
    idempotent_replay = not created
    queue = remote_task_queue_status(connection, task.id)
    if task.state == "queued" and not queue["claimable"]:
        return {
            "ok": True,
            "data": {
                **task.as_dict(),
                **queue,
                "idempotent_replay": idempotent_replay,
            },
        }
    profile, known_hosts_path, backend = await _verify_profile_before_remote_operation(
        request, profile_id
    )
    store: CredentialStore = request.app.state.credential_store
    secret = (
        await asyncio.to_thread(store.get, profile.credential_ref)
        if profile.credential_ref is not None
        else None
    )
    if task.state in {"queued", "submitting", "remote_unknown"}:
        previous_state = task.state
        task = transition_remote_task(
            connection,
            task.id,
            expected_state=previous_state,
            state="submitting",
            increment_attempt=previous_state in {"submitting", "remote_unknown"},
        )
    result = await asyncio.to_thread(
        execute_remote_bootstrap,
        backend=backend,
        profile=profile,
        secret=secret,
        known_hosts_path=known_hosts_path,
        task=task,
    )
    if result.marker:
        bind_instance_marker(connection, profile.id, result.marker)
    try:
        final = persist_bootstrap_submission(
            connection=connection,
            data_home=request.app.state.home,
            task=task,
            result=result,
        )
    except AutoDLError as error:
        if error.code != "remote_task_state_conflict":
            raise
        final = get_remote_task(connection, task.id)
    return {
        "ok": True,
        "data": {
            **_remote_task_payload(connection, final),
            "idempotent_replay": idempotent_replay,
        },
    }


@router.get("/remote-tasks")
async def remote_tasks(request: Request, profile_id: str | None = None) -> dict:
    return {
        "ok": True,
        "data": {
            "remote_tasks": [
                _remote_task_payload(_connection(request), task)
                for task in list_remote_tasks(_connection(request), profile_id)
            ]
        },
    }


@router.get("/remote-tasks/{task_id}")
async def remote_task(request: Request, task_id: str) -> dict:
    connection = _connection(request)
    task = get_remote_task(connection, task_id)
    if task.phase != BOOTSTRAP_PHASE:
        # Other phases own their receipt and output validation.  This generic
        # AutoDL endpoint must never run the bootstrap reconciler against them.
        return {"ok": True, "data": _remote_task_payload(connection, task)}
    # ``submitting`` can mean the controller died before launch or after remote
    # launch but before the local state commit.  A read-only GET cannot safely
    # distinguish those cases and must not consume the only resumable state by
    # projecting a missing runner into remote_unknown.  Recovery is the
    # idempotent POST with the original request_id.
    if task.state == "submitting":
        return {"ok": True, "data": _remote_task_payload(connection, task)}
    if task.state not in {"submitting", "running", "remote_unknown"}:
        return {"ok": True, "data": _remote_task_payload(connection, task)}
    profile, known_hosts_path, backend = await _verify_profile_before_remote_operation(
        request, task.profile_id
    )
    store: CredentialStore = request.app.state.credential_store
    secret = (
        await asyncio.to_thread(store.get, profile.credential_ref)
        if profile.credential_ref is not None
        else None
    )
    result = await asyncio.to_thread(
        reconcile_remote_task,
        backend=backend,
        profile=profile,
        secret=secret,
        known_hosts_path=known_hosts_path,
        task=task,
    )
    if result.marker:
        bind_instance_marker(connection, profile.id, result.marker)
    final = persist_reconcile_result(
        connection=connection,
        data_home=request.app.state.home,
        task=task,
        result=result,
    )
    return {"ok": True, "data": final.as_dict()}
