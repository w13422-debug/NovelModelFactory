from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query, Request

from .models import (
    BatchTransitionRequest,
    CrossReviewRetryRequest,
    CrossReviewRunRequest,
    DistillationBatchRequest,
    GenerateChunkRequest,
    ModelDiscoveryRequest,
    OutcomeResolutionRequest,
    ProviderProfileRequest,
    RoleBindingRequest,
    TeacherProfileRequest,
)
from .service import TeacherService


router = APIRouter(prefix="/api/v1", tags=["mf3-teachers"])


def _service(request: Request) -> TeacherService:
    return TeacherService(
        request.app.state.database,
        Path(request.app.state.home),
        request.app.state.credential_store,
        client_factory=request.app.state.teacher_client_factory,
    )


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "data": data}


@router.post("/teacher-providers")
async def create_provider(request: Request, payload: ProviderProfileRequest) -> dict[str, Any]:
    return _ok({"provider": _service(request).create_provider(payload)})


@router.get("/teacher-providers")
async def list_providers(request: Request) -> dict[str, Any]:
    return _ok({"providers": _service(request).list_providers()})


@router.post("/teacher-providers/{provider_id}/models/discover")
async def discover_provider_models(
    provider_id: str,
    request: Request,
    payload: ModelDiscoveryRequest,
) -> dict[str, Any]:
    transient = payload.api_key.get_secret_value() if payload.api_key else ""
    snapshot = _service(request).discover_provider_models(provider_id, transient)
    return _ok({"snapshot": snapshot})


@router.post("/teacher-profiles")
async def create_teacher(request: Request, payload: TeacherProfileRequest) -> dict[str, Any]:
    return _ok({"teacher": _service(request).create_teacher(payload)})


@router.get("/teacher-profiles")
async def list_teachers(request: Request) -> dict[str, Any]:
    return _ok({"teachers": _service(request).list_teachers()})


@router.post("/projects/{project_id}/distillation-batches")
async def create_batch(
    project_id: str,
    request: Request,
    payload: DistillationBatchRequest,
) -> dict[str, Any]:
    return _ok({"batch": _service(request).create_batch(project_id, payload)})


@router.get("/projects/{project_id}/distillation-batches")
async def list_batches(project_id: str, request: Request) -> dict[str, Any]:
    return _ok({"batches": _service(request).list_batches(project_id)})


@router.get("/distillation-batches/{batch_id}")
async def get_batch(batch_id: str, request: Request) -> dict[str, Any]:
    return _ok({"batch": _service(request).get_batch(batch_id)})


@router.post("/distillation-batches/{batch_id}/role-bindings")
async def add_role_binding(
    batch_id: str,
    request: Request,
    payload: RoleBindingRequest,
) -> dict[str, Any]:
    binding = _service(request).add_role_binding(batch_id, payload)
    return _ok({"role_binding": binding})


@router.post("/distillation-batches/{batch_id}/transition")
async def transition_batch(
    batch_id: str,
    request: Request,
    payload: BatchTransitionRequest,
) -> dict[str, Any]:
    batch = _service(request).transition_batch(
        batch_id,
        expected_revision=payload.expected_revision,
        action=payload.action,
        confirmation=payload.confirmation,
    )
    return _ok({"batch": batch})


@router.post("/distillation-batches/{batch_id}/generate")
async def generate_chunk(
    batch_id: str,
    request: Request,
    payload: GenerateChunkRequest,
) -> dict[str, Any]:
    attempt = _service(request).generate_chunk(
        batch_id,
        chunk_id=payload.chunk_id,
        role_binding_id=payload.role_binding_id,
        request_id=payload.request_id,
    )
    return _ok({"attempt": attempt})


@router.get("/distillation-attempts/{attempt_id}")
async def get_attempt(attempt_id: str, request: Request) -> dict[str, Any]:
    return _ok({"attempt": _service(request).get_attempt(attempt_id)})


@router.post("/distillation-attempts/{attempt_id}/resolve-outcome")
async def resolve_attempt_outcome(
    attempt_id: str, request: Request, payload: OutcomeResolutionRequest
) -> dict[str, Any]:
    attempt = _service(request).resolve_attempt_outcome(
        attempt_id,
        decision=payload.decision,
        reason=payload.reason,
    )
    return _ok({"attempt": attempt})


@router.post("/distillation-batches/{batch_id}/cross-reviews")
async def run_cross_review(
    batch_id: str, request: Request, payload: CrossReviewRunRequest
) -> dict[str, Any]:
    unit = _service(request).run_cross_review(
        batch_id, candidate_id=payload.candidate_id, request_id=payload.request_id
    )
    return _ok({"unit": unit})


@router.get("/cross-review-units/{unit_id}")
async def get_cross_review_unit(unit_id: str, request: Request) -> dict[str, Any]:
    return _ok({"unit": _service(request).get_cross_review_unit(unit_id)})


@router.post("/cross-review-units/{unit_id}/retry")
async def retry_cross_review(
    unit_id: str, request: Request, payload: CrossReviewRetryRequest
) -> dict[str, Any]:
    unit = _service(request).retry_cross_review(unit_id, request_id=payload.request_id)
    return _ok({"unit": unit})


@router.get("/distillation-batches/{batch_id}/review-queue")
async def review_queue(
    batch_id: str,
    request: Request,
    risk: str | None = Query(default=None, pattern="^(low|medium|high)$"),
    state: str | None = Query(default=None),
    disagreement: bool | None = Query(default=None),
) -> dict[str, Any]:
    return _ok(
        _service(request).review_queue(batch_id, risk=risk, state=state, disagreement=disagreement)
    )


@router.post("/distillation-batches/{batch_id}/reconcile")
async def reconcile_batch(batch_id: str, request: Request) -> dict[str, Any]:
    return _ok({"batch": _service(request).reconcile_batch(batch_id)})
