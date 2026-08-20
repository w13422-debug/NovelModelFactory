from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Query, Request

from .models import (
    BindingSelectionRequest,
    CandidateAttemptRequest,
    CandidateDecisionRequest,
    CandidateRevisionRequest,
)
from .service import CandidateService


router = APIRouter(prefix="/api/v1", tags=["mf1-candidates"])


def _service(request: Request) -> CandidateService:
    return CandidateService(request.app.state.database, Path(request.app.state.home))


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "data": data}


@router.post("/projects/{project_id}/candidate-attempts")
async def create_candidate_attempt(
    project_id: str,
    request: Request,
    payload: CandidateAttemptRequest,
) -> dict[str, Any]:
    attempt = _service(request).import_attempt(
        project_id=project_id,
        document_id=payload.document_id,
        chunk_id=payload.chunk_id,
        origin=payload.origin,
        model_ref=payload.model_ref,
        raw_response=payload.raw_response,
    )
    return _ok({"attempt": attempt})


@router.get("/projects/{project_id}/candidate-attempts")
async def candidate_attempts(project_id: str, request: Request) -> dict[str, Any]:
    return _ok({"attempts": _service(request).list_attempts(project_id)})


@router.get("/candidate-attempts/{attempt_id}")
async def candidate_attempt(attempt_id: str, request: Request) -> dict[str, Any]:
    return _ok({"attempt": _service(request).get_attempt(attempt_id)})


@router.get("/projects/{project_id}/candidates")
async def candidates(
    project_id: str,
    request: Request,
    binding_status: Literal["exact_unique", "exact_ambiguous", "not_found", "manual"]
    | None = Query(default=None),
    review_state: Literal["pending", "accepted", "rejected"] | None = Query(default=None),
) -> dict[str, Any]:
    return _ok(
        {
            "candidates": _service(request).list_candidates(
                project_id,
                binding_status=binding_status,
                review_state=review_state,
            )
        }
    )


@router.get("/candidates/{candidate_id}")
async def candidate(candidate_id: str, request: Request) -> dict[str, Any]:
    return _ok({"candidate": _service(request).get_candidate(candidate_id)})


@router.get("/candidates/{candidate_id}/evidence")
async def candidate_evidence(candidate_id: str, request: Request) -> dict[str, Any]:
    evidence = _service(request).get_evidence(candidate_id)
    return _ok({"evidence": evidence["bindings"], "metadata": evidence["metadata"]})


@router.get("/source-paragraphs/{paragraph_id}/candidate-bindings")
async def paragraph_candidate_bindings(
    paragraph_id: str,
    request: Request,
    include_history: bool = Query(default=False),
) -> dict[str, Any]:
    links = _service(request).list_paragraph_backlinks(
        paragraph_id, include_history=include_history
    )
    return _ok({"links": links, "include_history": include_history})


@router.post("/candidates/{candidate_id}/binding-selection")
async def select_candidate_binding(
    candidate_id: str,
    request: Request,
    payload: BindingSelectionRequest,
) -> dict[str, Any]:
    revised = _service(request).select_binding(
        candidate_id,
        expected_revision_no=payload.expected_revision_no,
        binding_ordinal=payload.binding_ordinal,
    )
    return _ok({"candidate": revised})


@router.post("/candidates/{candidate_id}/revisions")
async def create_candidate_revision(
    candidate_id: str,
    request: Request,
    payload: CandidateRevisionRequest,
) -> dict[str, Any]:
    revised = _service(request).revise_candidate(
        candidate_id,
        expected_revision_no=payload.expected_revision_no,
        payload=payload.payload,
        binding_ordinal=payload.binding_ordinal,
    )
    return _ok({"candidate": revised})


@router.post("/candidates/{candidate_id}/decisions")
async def create_candidate_decision(
    candidate_id: str,
    request: Request,
    payload: CandidateDecisionRequest,
) -> dict[str, Any]:
    reviewed = _service(request).decide(
        candidate_id,
        expected_review_revision=payload.expected_review_revision,
        decision=payload.stored_decision,
        reason=payload.reason,
        authority_kind=payload.authority_kind,
        local_reviewer_ref=payload.local_reviewer_ref,
        confirmation=payload.confirmation,
    )
    return _ok({"candidate": reviewed})
