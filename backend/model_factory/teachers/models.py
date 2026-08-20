from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr


ProviderKind = Literal["openai", "deepseek", "openai_compatible", "ollama"]
Deployment = Literal["local", "remote", "autodl"]
TeacherRole = Literal[
    "candidate_generator",
    "quote_verifier",
    "classification_reviewer",
    "difficult_sample_generator",
    "final_judge",
]


class ProviderProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    kind: ProviderKind
    deployment: Deployment
    base_url: str = Field(default="", max_length=2048)
    api_key: SecretStr | None = None


class ModelDiscoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_key: SecretStr | None = None


class TeacherProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_profile_id: str = Field(min_length=1, max_length=160)
    model_snapshot_id: str = Field(min_length=1, max_length=160)
    requested_model: str = Field(min_length=1, max_length=160)
    model_revision: str = Field(default="snapshot-resolved", min_length=1, max_length=300)
    model_family: str = Field(min_length=1, max_length=160)
    temperature: float = Field(default=0.1, ge=0, le=2)
    max_output_tokens: int = Field(default=4096, ge=64, le=131_072)


class DistillationBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    partition_plan_id: str = Field(min_length=1, max_length=160)
    purpose: Literal["train_candidate", "validation_candidate"]
    max_calls: int = Field(ge=1, le=10_000_000)
    max_input_tokens: int = Field(ge=1)
    max_output_tokens: int = Field(ge=1)
    max_cost_micros: int = Field(ge=0)
    budget_currency: str = Field(default="CNY", pattern=r"^[A-Z]{3}$")
    input_cost_micros_per_million: int = Field(default=0, ge=0)
    output_cost_micros_per_million: int = Field(default=0, ge=0)
    max_attempts_per_cell: int = Field(default=2, ge=1, le=20)


class RoleBindingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    teacher_profile_id: str = Field(min_length=1, max_length=160)
    role: TeacherRole
    ordinal: int = Field(default=1, ge=1, le=100)
    required: bool = True


class BatchTransitionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    action: Literal["freeze", "start", "pause", "resume", "cancel"]
    confirmation: str = Field(default="", max_length=100)


class GenerateChunkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_id: str = Field(min_length=1, max_length=160)
    role_binding_id: str = Field(min_length=1, max_length=160)
    request_id: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{2,79}$",
    )


class OutcomeResolutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["confirmed_failed", "confirmed_succeeded"]
    reason: str = Field(min_length=1, max_length=4000)


class CrossReviewRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_id: str = Field(min_length=1, max_length=160)
    request_id: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{2,79}$",
    )


class CrossReviewRetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{2,79}$",
    )


class QuoteSupportReview(BaseModel):
    """LLM review of evidentiary support; exact quote location remains deterministic."""

    model_config = ConfigDict(extra="forbid")
    schema_: Literal["model-factory-mf3-evidence-support-review/v1"] = Field(alias="schema")
    verdict: Literal["agree", "disagree", "uncertain"]
    evidence_support: Literal["supports", "over_inferred", "uncertain"]
    reason: str = Field(min_length=1, max_length=4000)


class ClassificationReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_: Literal["model-factory-mf3-classification-review/v1"] = Field(alias="schema")
    verdict: Literal["agree", "disagree", "uncertain"]
    suggested_atom_kind: str | None = Field(default=None, max_length=80)
    reason: str = Field(min_length=1, max_length=4000)


class FinalJudgeReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_: Literal["model-factory-mf3-final-judge/v1"] = Field(alias="schema")
    verdict: Literal["support_primary", "support_suggestion", "needs_human"]
    reason: str = Field(min_length=1, max_length=4000)
    dimensions: dict[str, Any] = Field(default_factory=dict)
