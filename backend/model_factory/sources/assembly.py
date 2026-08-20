from __future__ import annotations

from pathlib import Path
from typing import Any

from model_factory.provenance import content_sha256, stable_id

from .chunking import build_chunks
from .models import (
    ImportIssue,
    NormalizedDocument,
    ParserOptions,
    SourceInput,
    SourceNode,
)
from .paragraphs import assert_exact_slices, split_paragraphs
from .structure import ParsedNode, parse_structure


def assemble_document(
    *,
    source: SourceInput,
    canonical_text: str,
    source_format: str,
    encoding: str,
    parser_name: str,
    parser_version: str,
    options: ParserOptions,
    issues: list[ImportIssue] | None = None,
    locator_metadata: dict[str, Any] | None = None,
    parser_metadata: dict[str, Any] | None = None,
) -> NormalizedDocument:
    canonical_sha256 = content_sha256(canonical_text)
    document_id = stable_id(
        "document",
        {
            "raw_sha256": source.raw_sha256,
            "canonical_sha256": canonical_sha256,
            "format": source_format,
            "parser": f"{parser_name}@{parser_version}",
        },
    )
    parsed_nodes, mode = parse_structure(canonical_text, options.hardcut_chars)
    nodes = _materialize_nodes(
        parsed_nodes,
        document_id=document_id,
        source_format=source_format,
        locator_metadata=locator_metadata or {},
    )

    paragraphs = []
    chunks = []
    for node in nodes:
        if node.kind != "chapter":
            continue
        chapter_paragraphs = split_paragraphs(
            canonical_text,
            document_id=document_id,
            node_id=node.id,
            body_start=node.body_start,
            body_end=node.body_end,
            source_locator=node.locator,
        )
        assert_exact_slices(canonical_text, chapter_paragraphs)
        paragraphs.extend(chapter_paragraphs)
        chunks.extend(
            build_chunks(
                canonical_text,
                chapter_paragraphs,
                min_chars=options.chunk_min_chars,
                max_chars=options.chunk_max_chars,
            )
        )

    findings = list(issues or [])
    if not canonical_text.strip():
        findings.append(ImportIssue("EMPTY_SOURCE", "block", "来源不包含可导入正文。", 0, 0))
    elif mode == "hardcut":
        findings.append(
            ImportIssue(
                "NO_CHAPTER_HEADINGS",
                "warn",
                "未识别章节标题，已生成不确定的硬切章节，必须人工审核。",
                0,
                len(canonical_text),
            )
        )
    return NormalizedDocument(
        id=document_id,
        source_format=source_format,
        file_name=Path(source.file_name).name,
        title=source.title.strip() or Path(source.file_name).stem,
        author=source.author.strip(),
        raw_sha256=source.raw_sha256,
        canonical_sha256=canonical_sha256,
        canonical_text=canonical_text,
        encoding=encoding,
        parser_name=parser_name,
        parser_version=parser_version,
        nodes=tuple(nodes),
        paragraphs=tuple(paragraphs),
        chunks=tuple(chunks),
        issues=tuple(findings),
        metadata={"structure_mode": mode, **(parser_metadata or {})},
    )


def _materialize_nodes(
    parsed_nodes: list[ParsedNode],
    *,
    document_id: str,
    source_format: str,
    locator_metadata: dict[str, Any],
) -> list[SourceNode]:
    ordinal_ids = {
        node.ordinal: stable_id(
            "node",
            {
                "document_id": document_id,
                "ordinal": node.ordinal,
                "kind": node.kind,
                "start": node.char_start,
                "end": node.char_end,
                "title": node.title,
            },
        )
        for node in parsed_nodes
    }
    result = []
    for node in parsed_nodes:
        result.append(
            SourceNode(
                id=ordinal_ids[node.ordinal],
                document_id=document_id,
                kind=node.kind,
                ordinal=node.ordinal,
                title=node.title,
                char_start=node.char_start,
                char_end=node.char_end,
                body_start=node.body_start,
                body_end=node.body_end,
                parent_id=ordinal_ids.get(node.parent_ordinal),
                confidence=node.confidence,
                locator={
                    "source_format": source_format,
                    "char_start": node.char_start,
                    "char_end": node.char_end,
                    **locator_metadata,
                },
            )
        )
    return result
