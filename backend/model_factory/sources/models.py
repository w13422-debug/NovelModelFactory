from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from model_factory.provenance import content_sha256

SourceFormat = Literal["txt", "epub"]
IssueSeverity = Literal["block", "warn", "info"]
BindingStatus = Literal[
    "exact_unique", "exact_ambiguous", "not_found", "fuzzy_manual_candidate"
]


class UnsupportedSourceFormat(ValueError):
    pass


class SourceImportError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class SourceInput:
    raw_bytes: bytes
    file_name: str
    source_format: str | None = None
    title: str = ""
    author: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.raw_bytes, bytes):
            raise TypeError("source raw_bytes must be bytes")

    @property
    def raw_sha256(self) -> str:
        return content_sha256(self.raw_bytes)


@dataclass(frozen=True, slots=True)
class ParserOptions:
    encoding: str | None = None
    hardcut_chars: int = 8_000
    chunk_min_chars: int = 600
    chunk_max_chars: int = 900

    def __post_init__(self) -> None:
        if self.hardcut_chars < 1:
            raise ValueError("hardcut_chars must be positive")
        if not 0 < self.chunk_min_chars <= self.chunk_max_chars:
            raise ValueError("invalid chunk character limits")


@dataclass(frozen=True, slots=True)
class ImportIssue:
    code: str
    severity: IssueSeverity
    message: str
    char_start: int | None = None
    char_end: int | None = None


@dataclass(frozen=True, slots=True)
class SourceNode:
    id: str
    document_id: str
    kind: Literal["volume", "chapter"]
    ordinal: int
    title: str
    char_start: int
    char_end: int
    body_start: int
    body_end: int
    parent_id: str | None
    confidence: Literal["confirmed", "uncertain"]
    locator: dict[str, Any]


@dataclass(frozen=True, slots=True)
class SourceParagraph:
    id: str
    document_id: str
    node_id: str
    ordinal: int
    text: str
    char_start: int
    char_end: int
    locator: dict[str, Any]


@dataclass(frozen=True, slots=True)
class SourceChunk:
    id: str
    document_id: str
    node_id: str
    chunk_plan_id: str
    ordinal: int
    text: str
    paragraph_ids: tuple[str, ...]
    char_start: int
    char_end: int
    content_sha256: str
    source_slice_sha256: str
    token_count: int | None = None


@dataclass(frozen=True, slots=True)
class NormalizedDocument:
    id: str
    source_format: SourceFormat
    file_name: str
    title: str
    author: str
    raw_sha256: str
    canonical_sha256: str
    canonical_text: str
    encoding: str
    parser_name: str
    parser_version: str
    nodes: tuple[SourceNode, ...]
    paragraphs: tuple[SourceParagraph, ...]
    chunks: tuple[SourceChunk, ...]
    issues: tuple[ImportIssue, ...]
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_mapping(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class BindingCandidate:
    document_id: str
    paragraph_id: str
    char_start: int
    char_end: int
    source_quote: str
    source_quote_sha256: str
    model_quote: str
    method: Literal["exact", "fuzzy"]
    score: float
    requires_human_selection: bool


@dataclass(frozen=True, slots=True)
class BindingResult:
    status: BindingStatus
    model_quote: str
    candidates: tuple[BindingCandidate, ...]

    @property
    def promotable(self) -> bool:
        return self.status == "exact_unique"


@dataclass(frozen=True, slots=True)
class SourcePreflight:
    document: NormalizedDocument
    blocking_issue_count: int
    warning_count: int
    ready_for_candidate_review: bool
    contract: str = "model-factory-source-preflight/v1"

    def to_mapping(self) -> dict[str, Any]:
        return asdict(self)
