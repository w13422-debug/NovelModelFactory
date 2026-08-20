from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_core import PydanticCustomError

from .persistence import SourceImportPersistence

router = APIRouter(prefix="/api/v1", tags=["mf1-sources"])


class PreflightRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(min_length=1, max_length=200)
    path: str = Field(min_length=1, max_length=4096)
    title: str = Field(default="", max_length=300)
    author: str = Field(default="", max_length=200)
    source_format: Literal["txt", "epub"] | None = None


class NodeUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    title: str | None = Field(default=None, min_length=1, max_length=300)
    confidence: Literal["confirmed", "uncertain"] | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_kind_change(cls, value: Any) -> Any:
        if isinstance(value, dict) and "kind" in value:
            raise PydanticCustomError(
                "import_node_kind_immutable",
                "MF-1A 审核阶段不允许修改节点类型",
            )
        return value


class IssueDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    decision: Literal["open", "accepted", "dismissed"]
    note: str = Field(default="", max_length=1000)


class SessionActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)


def _service(request: Request) -> SourceImportPersistence:
    return SourceImportPersistence(request.app.state.database, Path(request.app.state.home))


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "data": data}


@router.post("/projects/{project_id}/sources/preflight")
async def preflight(project_id: str, request: Request, payload: PreflightRequest) -> dict[str, Any]:
    session = _service(request).preflight(
        project_id=project_id,
        request_key=payload.request_key,
        file_path=payload.path,
        title=payload.title,
        author=payload.author,
        source_format=payload.source_format,
    )
    return _ok({"import": session})


@router.get("/source-imports/{session_id}")
async def session(session_id: str, request: Request) -> dict[str, Any]:
    return _ok({"import": _service(request).get_session(session_id)})


@router.get("/source-imports/{session_id}/tree")
async def session_tree(session_id: str, request: Request) -> dict[str, Any]:
    imported = _service(request).get_session(session_id)
    return _ok({"nodes": imported["nodes"], "revision": imported["revision"]})


@router.patch("/source-imports/{session_id}/nodes/{node_id}")
async def patch_node(
    session_id: str, node_id: str, request: Request, payload: NodeUpdateRequest
) -> dict[str, Any]:
    changes = payload.model_dump(exclude={"expected_revision"}, exclude_none=True)
    return _ok(
        {
            "import": _service(request).update_node(
                session_id, node_id, payload.expected_revision, **changes
            )
        }
    )


@router.post("/source-imports/{session_id}/issues/{issue_id}/decision")
async def patch_issue(
    session_id: str, issue_id: str, request: Request, payload: IssueDecisionRequest
) -> dict[str, Any]:
    return _ok(
        {
            "import": _service(request).decide_issue(
                session_id, issue_id, payload.expected_revision, payload.decision, payload.note
            )
        }
    )


@router.post("/source-imports/{session_id}/commit")
async def commit(
    session_id: str, request: Request, payload: SessionActionRequest
) -> dict[str, Any]:
    return _ok({"import": _service(request).commit(session_id, payload.expected_revision)})


@router.post("/source-imports/{session_id}/discard")
async def discard(
    session_id: str, request: Request, payload: SessionActionRequest
) -> dict[str, Any]:
    return _ok({"import": _service(request).discard(session_id, payload.expected_revision)})


@router.get("/sources/{document_id}/tree")
async def tree(document_id: str, request: Request) -> dict[str, Any]:
    return _ok(_service(request).tree(document_id))


@router.get("/source-paragraphs/{paragraph_id}")
async def paragraph(paragraph_id: str, request: Request) -> dict[str, Any]:
    return _ok({"paragraph": _service(request).paragraph(paragraph_id)})
