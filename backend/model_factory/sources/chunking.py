from __future__ import annotations

from math import ceil

from model_factory.provenance import content_sha256, stable_id

from .models import SourceChunk, SourceParagraph


def chunk_plan_id(min_chars: int, max_chars: int) -> str:
    return stable_id(
        "chunk-plan",
        {"algorithm": "paragraph-overlap-v1", "min_chars": min_chars, "max_chars": max_chars},
    )


def build_chunks(
    canonical_text: str,
    paragraphs: tuple[SourceParagraph, ...],
    *,
    min_chars: int,
    max_chars: int,
) -> tuple[SourceChunk, ...]:
    if not 0 < min_chars <= max_chars:
        raise ValueError("invalid chunk character limits")
    if not paragraphs:
        return ()
    plan_id = chunk_plan_id(min_chars, max_chars)
    groups: list[list[SourceParagraph]] = []
    index = 0
    while index < len(paragraphs):
        current: list[SourceParagraph] = []
        size = 0
        cursor = index
        while cursor < len(paragraphs):
            paragraph = paragraphs[cursor]
            candidate = size + (1 if current else 0) + len(paragraph.text)
            if current and candidate > max_chars:
                break
            current.append(paragraph)
            size = candidate
            cursor += 1
            if size >= min_chars:
                break
        groups.append(current)
        if cursor >= len(paragraphs):
            break
        next_index = cursor - 1
        index = cursor if next_index <= index else next_index

    result: list[SourceChunk] = []
    for group in groups:
        if len(group) == 1 and len(group[0].text) > max_chars:
            result.extend(
                _split_long(
                    canonical_text,
                    group[0],
                    plan_id,
                    len(result) + 1,
                    max_chars,
                )
            )
        else:
            result.append(_make_chunk(canonical_text, group, plan_id, len(result) + 1))
    return tuple(result)


def _make_chunk(
    canonical_text: str,
    group: list[SourceParagraph],
    plan_id: str,
    ordinal: int,
) -> SourceChunk:
    text = "\n".join(paragraph.text for paragraph in group)
    source_slice = canonical_text[group[0].char_start : group[-1].char_end]
    payload = {
        "plan_id": plan_id,
        "document_id": group[0].document_id,
        "node_id": group[0].node_id,
        "paragraph_ids": [paragraph.id for paragraph in group],
        "text_sha256": content_sha256(text),
    }
    return SourceChunk(
        id=stable_id("chunk", payload),
        document_id=group[0].document_id,
        node_id=group[0].node_id,
        chunk_plan_id=plan_id,
        ordinal=ordinal,
        text=text,
        paragraph_ids=tuple(paragraph.id for paragraph in group),
        char_start=group[0].char_start,
        char_end=group[-1].char_end,
        content_sha256=content_sha256(text),
        source_slice_sha256=content_sha256(source_slice),
    )


def _split_long(
    canonical_text: str,
    paragraph: SourceParagraph,
    plan_id: str,
    first_ordinal: int,
    max_chars: int,
) -> list[SourceChunk]:
    count = ceil(len(paragraph.text) / max_chars)
    part_size = ceil(len(paragraph.text) / count)
    result: list[SourceChunk] = []
    for offset in range(0, len(paragraph.text), part_size):
        end_offset = min(len(paragraph.text), offset + part_size)
        text = paragraph.text[offset:end_offset]
        start = paragraph.char_start + offset
        end = paragraph.char_start + end_offset
        payload = {
            "plan_id": plan_id,
            "paragraph_id": paragraph.id,
            "start": start,
            "end": end,
            "text_sha256": content_sha256(text),
        }
        result.append(
            SourceChunk(
                id=stable_id("chunk", payload),
                document_id=paragraph.document_id,
                node_id=paragraph.node_id,
                chunk_plan_id=plan_id,
                ordinal=first_ordinal + len(result),
                text=text,
                paragraph_ids=(paragraph.id,),
                char_start=start,
                char_end=end,
                content_sha256=content_sha256(text),
                source_slice_sha256=content_sha256(canonical_text[start:end]),
            )
        )
    return result
