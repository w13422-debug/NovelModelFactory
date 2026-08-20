from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class SampleRecordCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_id: str = Field(min_length=1, max_length=160)
    candidate_ids: list[str] = Field(max_length=512)
    confirmation: Literal["create-sample-record"]


class SampleRecordRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision_no: int = Field(ge=1)
    candidate_ids: list[str] = Field(max_length=512)
    confirmation: Literal["revise-sample-record"]


class SampleRecordDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_review_revision: int = Field(ge=1)
    decision: Literal["accepted", "rejected", "revoked"]
    reason: str = Field(default="", max_length=2000)
    authority_kind: Literal["human_local"]
    local_reviewer_ref: str = Field(min_length=1, max_length=300)
    confirmation: str = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def confirmation_matches_decision(self) -> SampleRecordDecisionRequest:
        expected = {
            "accepted": "approve-human-local-sample-record",
            "rejected": "reject-human-local-sample-record",
            "revoked": "revoke-human-local-sample-record",
        }[self.decision]
        if self.confirmation != expected:
            raise ValueError(f"confirmation must be {expected}")
        return self


class DatasetEligibilityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    partition_plan_id: str = Field(min_length=1, max_length=160)
    confirmation: Literal["validate-training-dataset-eligibility"]


class DatasetPublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    partition_plan_id: str = Field(min_length=1, max_length=160)
    confirmation: Literal["publish-immutable-training-dataset"]


class DatasetValidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation: Literal["validate-immutable-training-dataset"]
