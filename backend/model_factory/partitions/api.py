from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from model_factory.partitions.service import (
    create_partition_plan,
    freeze_partition_plan,
    get_partition_plan,
    list_partition_plans,
    set_partition_assignments,
)


router = APIRouter(prefix="/api/v1", tags=["mf1-partitions"])


class PartitionAssignmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    work_id: str = Field(min_length=1, max_length=128)
    partition: Literal["model_selection", "train", "validation", "test"]
    reason: str = Field(default="", max_length=1000)


class SavePartitionAssignmentsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    assignments: list[PartitionAssignmentRequest] = Field(min_length=1)


class FreezePartitionPlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    confirmation: Literal["freeze-work-partition-plan"]


def _connection(request: Request) -> sqlite3.Connection:
    return request.app.state.database


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "data": data}


def _evidence_context(request: Request) -> tuple[Path, Path]:
    return Path(request.app.state.home), Path(request.app.state.selection_output_root)


@router.post("/projects/{project_id}/partition-plans")
async def add_partition_plan(request: Request, project_id: str) -> dict[str, Any]:
    return _ok({"plan": create_partition_plan(_connection(request), project_id)})


@router.get("/projects/{project_id}/partition-plans")
async def partition_plans(request: Request, project_id: str) -> dict[str, Any]:
    return _ok({"plans": list_partition_plans(_connection(request), project_id)})


@router.get("/partition-plans/{plan_id}")
async def partition_plan(request: Request, plan_id: str) -> dict[str, Any]:
    return _ok({"plan": get_partition_plan(_connection(request), plan_id)})


@router.put("/partition-plans/{plan_id}/assignments")
async def save_partition_assignments(
    request: Request,
    plan_id: str,
    payload: SavePartitionAssignmentsRequest,
) -> dict[str, Any]:
    plan = set_partition_assignments(
        _connection(request),
        plan_id=plan_id,
        expected_revision=payload.expected_revision,
        assignments=[item.model_dump() for item in payload.assignments],
        evidence_context=_evidence_context(request),
    )
    return _ok({"plan": plan})


@router.post("/partition-plans/{plan_id}/freeze")
async def freeze_plan(
    request: Request,
    plan_id: str,
    payload: FreezePartitionPlanRequest,
) -> dict[str, Any]:
    workspace_root: Path = request.app.state.workspace_root
    plan = freeze_partition_plan(
        _connection(request),
        workspace_root=workspace_root,
        plan_id=plan_id,
        expected_revision=payload.expected_revision,
        evidence_context=_evidence_context(request),
    )
    return _ok({"plan": plan})
