from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from model_factory.mf0.gold_service import (
    approve_gold_record,
    delete_gold_chunk,
    freeze_gold_generation,
    get_gold_chunk,
    get_gold_overview,
    restore_gold_chunk,
    save_gold_revision,
)


API_PREFIX = "/api/v1"
router = APIRouter(prefix=f"{API_PREFIX}/mf0/selection/generations", tags=["mf0-gold"])


class GoldSubjectMentionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=160)
    role: Literal["speaker", "actor", "target", "observer"]


class GoldItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    atom_kind: Literal[
        "dialogue",
        "character_voice",
        "action",
        "signature_action",
        "decision",
        "promise",
        "concealment",
        "inner_monologue",
        "emotion",
        "relationship_change",
        "conflict",
        "setup",
        "foreshadow",
        "payoff",
        "suspense",
        "hook",
        "climax",
        "rhythm",
        "description",
        "scene_turn",
        "other",
    ]
    title: str = Field(min_length=1, max_length=240)
    observation: str = Field(min_length=1, max_length=4000)
    interpretation: str = Field(default="", max_length=4000)
    applicability: str = Field(default="", max_length=4000)
    limitations: str = Field(default="", max_length=4000)
    model_quote: str = Field(min_length=1, max_length=12000)
    paragraph_id: str = Field(min_length=1, max_length=80)
    paragraph_offset_start: int = Field(ge=0)
    subject_mentions: list[GoldSubjectMentionRequest] = Field(default_factory=list, max_length=32)
    observation_confidence: Literal["confirmed", "uncertain", "conflict"] = "confirmed"
    interpretation_confidence: Literal["inferred", "uncertain", "conflict"] = "inferred"
    importance: Literal["critical", "normal"]
    importance_reason: str = Field(default="", max_length=1000)


class SaveGoldRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_current_revision: int = Field(ge=0)
    items: list[GoldItemRequest] = Field(max_length=100)


class ApproveGoldRecordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    local_reviewer_ref: str = Field(min_length=1, max_length=120)
    confirmation: Literal[
        "approve-human-local-gold-record",
        "approve-human-local-empty-gold-record",
    ]


class FreezeGoldRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    local_reviewer_ref: str = Field(min_length=1, max_length=120)
    confirmation: Literal["freeze-complete-human-approved-gold"]


class DeleteGoldChunkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_lifecycle_revision: int = Field(ge=0)
    local_reviewer_ref: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=1000)
    confirmation: Literal["delete-selection-chunk-from-review"]


class RestoreGoldChunkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_lifecycle_revision: int = Field(ge=1)
    local_reviewer_ref: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=1000)
    confirmation: Literal["restore-selection-chunk-to-review"]


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "data": data}


def _paths(request: Request) -> tuple[sqlite3.Connection, Path, Path]:
    return (
        request.app.state.database,
        request.app.state.selection_output_root,
        request.app.state.selection_gold_root,
    )


@router.get("/{generation_id}/gold")
async def gold_overview(request: Request, generation_id: str) -> dict[str, Any]:
    connection, selection_root, gold_root = _paths(request)
    return _ok(
        get_gold_overview(
            connection,
            selection_output_root=selection_root,
            gold_root=gold_root,
            generation_id=generation_id,
        )
    )


@router.get("/{generation_id}/gold/chunks/{chunk_id}")
async def gold_chunk(request: Request, generation_id: str, chunk_id: str) -> dict[str, Any]:
    connection, selection_root, gold_root = _paths(request)
    return _ok(
        get_gold_chunk(
            connection,
            selection_output_root=selection_root,
            gold_root=gold_root,
            generation_id=generation_id,
            chunk_id=chunk_id,
        )
    )


@router.post("/{generation_id}/gold/chunks/{chunk_id}/delete")
async def delete_chunk_from_gold_review(
    request: Request,
    generation_id: str,
    chunk_id: str,
    payload: DeleteGoldChunkRequest,
) -> dict[str, Any]:
    connection, selection_root, _gold_root = _paths(request)
    return _ok(
        delete_gold_chunk(
            connection,
            selection_output_root=selection_root,
            generation_id=generation_id,
            chunk_id=chunk_id,
            expected_revision=payload.expected_lifecycle_revision,
            reviewer_ref=payload.local_reviewer_ref,
            reason=payload.reason,
        )
    )


@router.post("/{generation_id}/gold/chunks/{chunk_id}/restore")
async def restore_chunk_to_gold_review(
    request: Request,
    generation_id: str,
    chunk_id: str,
    payload: RestoreGoldChunkRequest,
) -> dict[str, Any]:
    connection, selection_root, _gold_root = _paths(request)
    return _ok(
        restore_gold_chunk(
            connection,
            selection_output_root=selection_root,
            generation_id=generation_id,
            chunk_id=chunk_id,
            expected_revision=payload.expected_lifecycle_revision,
            reviewer_ref=payload.local_reviewer_ref,
            reason=payload.reason,
        )
    )


@router.post("/{generation_id}/gold/chunks/{chunk_id}/records")
async def create_gold_revision(
    request: Request,
    generation_id: str,
    chunk_id: str,
    payload: SaveGoldRevisionRequest,
) -> dict[str, Any]:
    connection, selection_root, gold_root = _paths(request)
    return _ok(
        save_gold_revision(
            connection,
            selection_output_root=selection_root,
            gold_root=gold_root,
            generation_id=generation_id,
            chunk_id=chunk_id,
            expected_current_revision=payload.expected_current_revision,
            items=[item.model_dump() for item in payload.items],
        )
    )


@router.post("/{generation_id}/gold/records/{record_id}/approve")
async def approve_gold_revision(
    request: Request,
    generation_id: str,
    record_id: str,
    payload: ApproveGoldRecordRequest,
) -> dict[str, Any]:
    connection, selection_root, gold_root = _paths(request)
    return _ok(
        approve_gold_record(
            connection,
            selection_output_root=selection_root,
            gold_root=gold_root,
            generation_id=generation_id,
            record_id=record_id,
            reviewer_ref=payload.local_reviewer_ref,
            confirmation=payload.confirmation,
        )
    )


@router.post("/{generation_id}/gold/freeze")
async def freeze_gold(
    request: Request,
    generation_id: str,
    payload: FreezeGoldRequest,
) -> dict[str, Any]:
    connection, selection_root, gold_root = _paths(request)
    return _ok(
        freeze_gold_generation(
            connection,
            selection_output_root=selection_root,
            gold_root=gold_root,
            generation_id=generation_id,
            reviewer_ref=payload.local_reviewer_ref,
        )
    )
