from __future__ import annotations

from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator


AtomKind = Literal[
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
CandidateOrigin = Literal["manual", "single_teacher_stub"]
BindingStatus = Literal["exact_unique", "exact_ambiguous", "not_found", "manual"]
ReviewState = Literal["pending", "accepted", "rejected"]
Decision = Literal["accepted", "rejected", "revoked"]


class SubjectMention(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    role: Literal["speaker", "actor", "target", "observer"]


class BookAtomCandidateItem(BaseModel):
    """Exact Python representation of ``book-atom-candidate/v1`` items."""

    model_config = ConfigDict(extra="forbid")

    atom_kind: AtomKind
    title: str = Field(min_length=1)
    observation: str = Field(min_length=1)
    interpretation: str
    applicability: str
    limitations: str
    model_quote: str = Field(min_length=1)
    paragraph_id_hint: str
    subject_mentions: list[SubjectMention]
    observation_confidence: Literal["confirmed", "uncertain", "conflict"]
    interpretation_confidence: Literal["inferred", "uncertain", "conflict"]


class BookAtomCandidateResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_: Literal["book-atom-candidate/v1"] = Field(alias="schema")
    items: list[BookAtomCandidateItem]


class CandidateAttemptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_id: str = Field(min_length=1, max_length=160)
    document_id: str = Field(min_length=1, max_length=160)
    origin: CandidateOrigin
    model_ref: str = Field(default="", max_length=500)
    raw_response: Any

    @model_validator(mode="after")
    def require_stub_model_ref(self) -> CandidateAttemptRequest:
        if self.origin == "single_teacher_stub" and not self.model_ref.strip():
            raise ValueError("single_teacher_stub requires model_ref")
        return self


class BindingSelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision_no: int = Field(
        ge=1,
        validation_alias=AliasChoices("expected_revision_no", "expected_revision"),
    )
    binding_ordinal: int = Field(ge=1)


class CandidateRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision_no: int = Field(
        ge=1,
        validation_alias=AliasChoices("expected_revision_no", "expected_revision"),
    )
    payload: BookAtomCandidateItem
    binding_ordinal: int | None = Field(default=None, ge=1)


class CandidateDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_review_revision: int = Field(ge=1)
    decision: Decision | Literal["accept", "reject", "revoke"]
    reason: str = Field(default="", max_length=2000)
    authority_kind: Literal["human_local"]
    local_reviewer_ref: str = Field(min_length=1, max_length=300)
    confirmation: str = Field(default="", max_length=100)

    @property
    def stored_decision(self) -> Decision:
        return {
            "accept": "accepted",
            "reject": "rejected",
            "revoke": "revoked",
        }.get(self.decision, self.decision)  # type: ignore[return-value]
