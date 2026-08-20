from __future__ import annotations

from .assets import ContentAddressedAssetStore, StoredAsset
from .binder import bind_quote
from .models import (
    BindingResult,
    ParserOptions,
    SourceInput,
    SourcePreflight,
)
from .registry import AdapterRegistry, create_default_registry


class SourceImportService:
    """Small application boundary ready for a later API/persistence layer.

    It returns immutable in-memory contracts and independent CAS receipts.  It
    intentionally has no SQLite or Novel-Agent repository dependency.
    """

    def __init__(
        self,
        asset_store: ContentAddressedAssetStore,
        registry: AdapterRegistry | None = None,
    ) -> None:
        self.asset_store = asset_store
        self.registry = registry or create_default_registry()

    def preflight(
        self,
        *,
        scope_id: str,
        source: SourceInput,
        options: ParserOptions | None = None,
    ) -> tuple[StoredAsset, SourcePreflight]:
        asset = self.asset_store.put(scope_id, source.file_name, source.raw_bytes)
        archived = self.asset_store.read(scope_id, asset)
        document = self.registry.parse(
            SourceInput(
                raw_bytes=archived,
                file_name=source.file_name,
                source_format=source.source_format,
                title=source.title,
                author=source.author,
                metadata={**source.metadata, "asset_sha256": asset.sha256},
            ),
            options or ParserOptions(),
        )
        blocking = sum(issue.severity == "block" for issue in document.issues)
        warnings = sum(issue.severity == "warn" for issue in document.issues)
        return asset, SourcePreflight(
            document=document,
            blocking_issue_count=blocking,
            warning_count=warnings,
            ready_for_candidate_review=blocking == 0 and bool(document.paragraphs),
        )

    @staticmethod
    def bind(
        preflight: SourcePreflight,
        model_quote: str,
        *,
        include_fuzzy_manual_candidate: bool = False,
    ) -> BindingResult:
        document = preflight.document
        return bind_quote(
            model_quote,
            document.paragraphs,
            document.id,
            include_fuzzy_manual_candidate=include_fuzzy_manual_candidate,
        )
