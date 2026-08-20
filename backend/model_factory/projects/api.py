from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from model_factory.projects.service import create_project, list_projects, list_source_works


router = APIRouter(prefix="/api/v1", tags=["mf1-projects"])


class CreateProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=160)


def _connection(request: Request) -> sqlite3.Connection:
    return request.app.state.database


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "data": data}


@router.post("/projects")
async def add_project(request: Request, payload: CreateProjectRequest) -> dict[str, Any]:
    return _ok({"project": create_project(_connection(request), payload.name)})


@router.get("/projects")
async def projects(request: Request) -> dict[str, Any]:
    return _ok({"projects": list_projects(_connection(request))})


@router.get("/projects/{project_id}/sources")
async def project_sources(request: Request, project_id: str) -> dict[str, Any]:
    # Until an imported document is committed, no work appears here.  The route deliberately
    # exposes only authoritative source works, never a preflight projection.
    return _ok({"works": list_source_works(_connection(request), project_id)})
