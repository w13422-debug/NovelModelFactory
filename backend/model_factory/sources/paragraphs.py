from __future__ import annotations

from typing import Iterable

from model_factory.provenance import stable_id

from .models import SourceParagraph
from .structure import iter_physical_lines


def split_paragraphs(
    canonical_text: str,
    *,
    document_id: str,
    node_id: str,
    body_start: int,
    body_end: int,
    source_locator: dict,
) -> tuple[SourceParagraph, ...]:
    if not 0 <= body_start <= body_end <= len(canonical_text):
        raise ValueError("paragraph body range is outside canonical text")
    result: list[SourceParagraph] = []
    for line in iter_physical_lines(canonical_text[body_start:body_end]):
        absolute_start = body_start + line.start
        raw = line.text
        if not raw.strip():
            continue
        lead = len(raw) - len(raw.lstrip())
        trail = len(raw) - len(raw.rstrip())
        start = absolute_start + lead
        end = absolute_start + len(raw) - trail
        paragraph_text = canonical_text[start:end]
        ordinal = len(result) + 1
        paragraph_id = stable_id(
            "paragraph",
            {
                "document_id": document_id,
                "node_id": node_id,
                "start": start,
                "end": end,
                "text": paragraph_text,
            },
        )
        result.append(
            SourceParagraph(
                id=paragraph_id,
                document_id=document_id,
                node_id=node_id,
                ordinal=ordinal,
                text=paragraph_text,
                char_start=start,
                char_end=end,
                locator={**source_locator, "char_start": start, "char_end": end},
            )
        )
    return tuple(result)


def assert_exact_slices(canonical_text: str, paragraphs: Iterable[SourceParagraph]) -> None:
    for paragraph in paragraphs:
        if canonical_text[paragraph.char_start : paragraph.char_end] != paragraph.text:
            raise AssertionError(f"paragraph coordinate drift: {paragraph.id}")
