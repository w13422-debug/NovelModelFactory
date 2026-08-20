from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from model_factory.mf0.training_service import (
    create_training_experiment,
    estimate_training,
    freeze_experiment,
    get_experiment,
    get_training_readiness,
    list_experiments,
    list_training_datasets,
    training_template_catalog,
)


router = APIRouter(prefix="/api/v1/mf0/qlora", tags=["mf0-qlora"])


class CreateTrainingExperimentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_id: str = Field(min_length=3, max_length=128)
    profile_id: str = Field(min_length=3, max_length=128)
    spec: dict[str, Any]
    template_id: str | None = Field(default=None, min_length=3, max_length=64)
    confirmation: Literal["create-training-experiment"]


class FreezeTrainingExperimentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation: Literal["freeze-training-experiment"]


class EstimateTrainingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_id: str = Field(min_length=3, max_length=128)
    profile_id: str = Field(min_length=3, max_length=128)
    spec: dict[str, Any]
    template_id: str | None = Field(default=None, min_length=3, max_length=64)


def _connection(request: Request) -> sqlite3.Connection:
    return request.app.state.database


def _home(request: Request) -> Path:
    return request.app.state.home


@router.get("/readiness")
async def readiness(
    request: Request,
    profile_id: str = Query(default="", max_length=128),
) -> dict[str, Any]:
    return {
        "ok": True,
        "data": get_training_readiness(_connection(request), _home(request), profile_id),
    }


@router.get("/datasets")
async def datasets(request: Request) -> dict[str, Any]:
    return {
        "ok": True,
        "data": {"datasets": list_training_datasets(_connection(request), _home(request))},
    }


@router.get("/templates")
async def templates() -> dict[str, Any]:
    return {"ok": True, "data": training_template_catalog()}


@router.post("/estimates")
async def estimate(request: Request, payload: EstimateTrainingRequest) -> dict[str, Any]:
    return {
        "ok": True,
        "data": estimate_training(
            _connection(request), _home(request), payload.dataset_id, payload.profile_id,
            payload.spec, payload.template_id,
        ),
    }


@router.post("/experiments")
async def create_experiment(
    request: Request, payload: CreateTrainingExperimentRequest
) -> dict[str, Any]:
    result = create_training_experiment(
        _connection(request),
        _home(request),
        payload.dataset_id,
        payload.profile_id,
        payload.spec,
        payload.confirmation,
        payload.template_id,
    )
    return {"ok": True, "data": result}


@router.get("/experiments")
async def experiments(request: Request) -> dict[str, Any]:
    return {
        "ok": True,
        "data": {"experiments": list_experiments(_connection(request), _home(request))},
    }


@router.get("/experiments/{experiment_id}")
async def experiment(request: Request, experiment_id: str) -> dict[str, Any]:
    return {
        "ok": True,
        "data": get_experiment(_connection(request), _home(request), experiment_id),
    }


@router.post("/experiments/{experiment_id}/freeze")
async def freeze(
    request: Request,
    experiment_id: str,
    payload: FreezeTrainingExperimentRequest,
) -> dict[str, Any]:
    return {
        "ok": True,
        "data": freeze_experiment(
            _connection(request), _home(request), experiment_id, payload.confirmation
        ),
    }
