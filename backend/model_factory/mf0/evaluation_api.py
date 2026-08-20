from __future__ import annotations

import sqlite3
from typing import Literal

from fastapi import APIRouter, Path, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from model_factory.mf0.evaluation_service import (
    CHOICES,
    DIMENSIONS,
    create_selection_study,
    finalize_selection_study,
    get_blind_item,
    get_finalized_selected_base,
    get_selection_study,
    list_selection_studies,
    save_blind_decision,
)


router = APIRouter(prefix="/api/v1/mf0/evaluation", tags=["mf0-evaluation"])


class CreateStudyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pair_id: str = Field(min_length=1, max_length=128)
    confirmation: Literal["create-anonymous-base-model-study"]


class BlindChoices(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence: Literal["a", "b", "tie"]
    subject: Literal["a", "b", "tie"]
    over_inference: Literal["a", "b", "tie"]
    classification: Literal["a", "b", "tie"]
    granularity: Literal["a", "b", "tie"]
    omission: Literal["a", "b", "tie"]
    overall: Literal["a", "b", "tie"]

    @field_validator("overall")
    @classmethod
    def _all_choices_remain_contract_values(cls, value: str) -> str:
        if value not in CHOICES:
            raise ValueError("invalid blind choice")
        return value


class SaveBlindDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    choices: BlindChoices
    reviewer_ref: str = Field(min_length=1, max_length=128)


class FinalizeStudyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reviewer_ref: str = Field(min_length=1, max_length=128)
    confirmation: Literal["freeze-unblind-and-select"]


def _connection(request: Request) -> sqlite3.Connection:
    return request.app.state.database


@router.get("/studies")
async def studies(request: Request) -> dict:
    return {
        "ok": True,
        "data": {
            "studies": list_selection_studies(
                _connection(request), data_home=request.app.state.home
            )
        },
    }


@router.get("/selected-base")
async def selected_base(request: Request) -> dict:
    return {
        "ok": True,
        "data": {
            "selection": get_finalized_selected_base(
                _connection(request), data_home=request.app.state.home
            )
        },
    }


@router.post("/studies")
async def create_study(request: Request, payload: CreateStudyRequest) -> dict:
    data = create_selection_study(
        _connection(request),
        data_home=request.app.state.home,
        selection_output_root=request.app.state.selection_output_root,
        gold_root=request.app.state.selection_gold_root,
        pair_id=payload.pair_id,
        confirmation=payload.confirmation,
    )
    return {"ok": True, "data": data}


@router.get("/studies/{study_id}")
async def study(request: Request, study_id: str) -> dict:
    return {
        "ok": True,
        "data": get_selection_study(
            _connection(request), data_home=request.app.state.home, study_id=study_id
        ),
    }


@router.get("/studies/{study_id}/blind-items/{ordinal}")
async def blind_item(
    request: Request,
    study_id: str,
    ordinal: int = Path(ge=0, le=10000),
) -> dict:
    return {
        "ok": True,
        "data": get_blind_item(
            _connection(request),
            data_home=request.app.state.home,
            study_id=study_id,
            ordinal=ordinal,
        ),
    }


@router.put("/studies/{study_id}/blind-items/{item_id}/decision")
async def put_blind_decision(
    request: Request,
    study_id: str,
    item_id: str,
    payload: SaveBlindDecisionRequest,
) -> dict:
    choices = payload.choices.model_dump()
    if set(choices) != set(DIMENSIONS):
        raise AssertionError("API blind dimension contract drift")
    data = save_blind_decision(
        _connection(request),
        data_home=request.app.state.home,
        study_id=study_id,
        item_id=item_id,
        choices=choices,
        reviewer_ref=payload.reviewer_ref,
    )
    return {"ok": True, "data": data}


@router.post("/studies/{study_id}/finalize")
async def finalize_study(request: Request, study_id: str, payload: FinalizeStudyRequest) -> dict:
    data = finalize_selection_study(
        _connection(request),
        data_home=request.app.state.home,
        study_id=study_id,
        reviewer_ref=payload.reviewer_ref,
        confirmation=payload.confirmation,
    )
    return {"ok": True, "data": data}
