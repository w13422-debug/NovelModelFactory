from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query, Request

from .models import (
    DatasetEligibilityRequest,
    DatasetPublishRequest,
    DatasetValidateRequest,
    SampleRecordCreateRequest,
    SampleRecordDecisionRequest,
    SampleRecordRevisionRequest,
)
from .service import DatasetService


router = APIRouter(prefix="/api/v1", tags=["mf2-training-datasets"])


def _service(request: Request) -> DatasetService:
    return DatasetService(request.app.state.database, Path(request.app.state.home))


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "data": data}


@router.post("/projects/{project_id}/sample-records")
async def create_sample_record(
    project_id: str, request: Request, payload: SampleRecordCreateRequest
) -> dict[str, Any]:
    record = _service(request).create_record(
        project_id=project_id,
        chunk_id=payload.chunk_id,
        candidate_ids=payload.candidate_ids,
    )
    return _ok({"record": record})


@router.get("/projects/{project_id}/sample-records")
async def sample_records(project_id: str, request: Request) -> dict[str, Any]:
    return _ok({"records": _service(request).list_records(project_id)})


@router.get("/sample-records/{record_id}")
async def sample_record(record_id: str, request: Request) -> dict[str, Any]:
    return _ok({"record": _service(request).get_record(record_id)})


@router.post("/sample-records/{record_id}/revisions")
async def revise_sample_record(
    record_id: str, request: Request, payload: SampleRecordRevisionRequest
) -> dict[str, Any]:
    record = _service(request).revise_record(
        record_id,
        expected_revision_no=payload.expected_revision_no,
        candidate_ids=payload.candidate_ids,
    )
    return _ok({"record": record})


@router.post("/sample-records/{record_id}/decisions")
async def decide_sample_record(
    record_id: str, request: Request, payload: SampleRecordDecisionRequest
) -> dict[str, Any]:
    record = _service(request).decide_record(
        record_id,
        expected_review_revision=payload.expected_review_revision,
        decision=payload.decision,
        reason=payload.reason,
        authority_kind=payload.authority_kind,
        local_reviewer_ref=payload.local_reviewer_ref,
    )
    return _ok({"record": record})


@router.get("/projects/{project_id}/training-eligibility")
async def training_eligibility(
    project_id: str,
    request: Request,
    partition_plan_id: str = Query(min_length=1, max_length=160),
) -> dict[str, Any]:
    return _ok({"eligibility": _service(request).eligibility(project_id, partition_plan_id)})


@router.post("/projects/{project_id}/datasets/validate")
async def validate_eligibility(
    project_id: str, request: Request, payload: DatasetEligibilityRequest
) -> dict[str, Any]:
    return _ok(
        {"eligibility": _service(request).eligibility(project_id, payload.partition_plan_id)}
    )


@router.post("/projects/{project_id}/datasets/publish")
async def publish_dataset(
    project_id: str, request: Request, payload: DatasetPublishRequest
) -> dict[str, Any]:
    return _ok({"dataset": _service(request).publish(project_id, payload.partition_plan_id)})


@router.get("/projects/{project_id}/datasets")
async def project_datasets(project_id: str, request: Request) -> dict[str, Any]:
    return _ok({"datasets": _service(request).list_datasets(project_id)})


@router.get("/datasets/{dataset_id}")
async def dataset(dataset_id: str, request: Request) -> dict[str, Any]:
    return _ok({"dataset": _service(request).get_dataset(dataset_id)})


@router.get("/datasets/{dataset_id}/manifest")
async def dataset_manifest(dataset_id: str, request: Request) -> dict[str, Any]:
    return _ok({"manifest": _service(request).manifest(dataset_id)})


@router.post("/datasets/{dataset_id}/validate")
async def validate_published_dataset(
    dataset_id: str, request: Request, payload: DatasetValidateRequest
) -> dict[str, Any]:
    return _ok({"validation": _service(request).validate_dataset(dataset_id)})
