from __future__ import annotations

from pathlib import Path

from .base import FormatAdapter
from .models import (
    NormalizedDocument,
    ParserOptions,
    SourceInput,
    UnsupportedSourceFormat,
)


def _format_key(value: str) -> str:
    return value.strip().lower().lstrip(".")


class AdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, FormatAdapter] = {}

    @property
    def formats(self) -> tuple[str, ...]:
        return tuple(sorted(self._adapters))

    def register(self, adapter: FormatAdapter) -> None:
        if not adapter.formats:
            raise ValueError("adapter must register at least one source format")
        for raw_format in adapter.formats:
            source_format = _format_key(raw_format)
            existing = self._adapters.get(source_format)
            if existing is not None and existing is not adapter:
                raise ValueError(f"source format already registered: {source_format}")
            self._adapters[source_format] = adapter

    def get(self, source_format: str) -> FormatAdapter:
        key = _format_key(source_format)
        try:
            return self._adapters[key]
        except KeyError as error:
            supported = ", ".join(self.formats) or "none"
            raise UnsupportedSourceFormat(
                f"unsupported source format {key!r}; available: {supported}"
            ) from error

    def infer(self, source: SourceInput) -> FormatAdapter:
        if source.source_format:
            return self.get(source.source_format)
        suffix = Path(source.file_name).suffix.lower()
        for adapter in dict.fromkeys(self._adapters.values()):
            if suffix in adapter.extensions:
                return adapter
        ranked = sorted(
            (
                (adapter.sniff(source), adapter)
                for adapter in dict.fromkeys(self._adapters.values())
            ),
            key=lambda pair: pair[0],
            reverse=True,
        )
        if ranked and ranked[0][0] > 0:
            return ranked[0][1]
        raise UnsupportedSourceFormat(
            f"cannot infer source format; available: {', '.join(self.formats)}"
        )

    def parse(
        self,
        source: SourceInput,
        options: ParserOptions | None = None,
    ) -> NormalizedDocument:
        adapter = self.infer(source)
        return adapter.parse(source, options or ParserOptions())


def create_default_registry() -> AdapterRegistry:
    from .epub import EpubAdapter
    from .txt import TxtAdapter

    registry = AdapterRegistry()
    registry.register(TxtAdapter())
    registry.register(EpubAdapter())
    return registry
