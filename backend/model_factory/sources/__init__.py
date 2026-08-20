"""Repository-free MF-1 Chinese-novel source ingestion core."""

from .assets import ContentAddressedAssetStore, StoredAsset
from .binder import bind_quote
from .models import (
    BindingCandidate,
    BindingResult,
    ImportIssue,
    NormalizedDocument,
    SourceChunk,
    SourceInput,
    SourceNode,
    SourceParagraph,
    SourcePreflight,
)
from .registry import AdapterRegistry, create_default_registry
from .service import SourceImportService

__all__ = [
    "AdapterRegistry",
    "BindingCandidate",
    "BindingResult",
    "ContentAddressedAssetStore",
    "ImportIssue",
    "NormalizedDocument",
    "SourceChunk",
    "SourceImportService",
    "SourceInput",
    "SourceNode",
    "SourceParagraph",
    "SourcePreflight",
    "StoredAsset",
    "bind_quote",
    "create_default_registry",
]
