from __future__ import annotations

from typing import Protocol, runtime_checkable

from .models import NormalizedDocument, ParserOptions, SourceInput


@runtime_checkable
class FormatAdapter(Protocol):
    name: str
    version: str
    formats: tuple[str, ...]
    extensions: tuple[str, ...]

    def sniff(self, source: SourceInput) -> float: ...

    def parse(self, source: SourceInput, options: ParserOptions) -> NormalizedDocument: ...
