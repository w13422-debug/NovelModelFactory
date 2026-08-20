from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from model_factory.sources import (
    ContentAddressedAssetStore,
    SourceImportService,
    SourceInput,
    bind_quote,
    create_default_registry,
)
from model_factory.sources.limits import ImportLimits, ResourceLimitError
from model_factory.sources.models import ParserOptions, SourceImportError


def _epub(*, chapters: tuple[tuple[str, str], ...]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="OEBPS/book.opf"/></rootfiles></container>',
        )
        items = "".join(
            f'<item id="c{index}" href="c{index}.xhtml" media-type="application/xhtml+xml"/>'
            for index in range(1, len(chapters) + 1)
        )
        spine = "".join(
            f'<itemref idref="c{index}"/>' for index in range(1, len(chapters) + 1)
        )
        archive.writestr(
            "OEBPS/book.opf",
            f'<package><manifest>{items}</manifest><spine>{spine}</spine></package>',
        )
        for index, (title, body) in enumerate(chapters, start=1):
            archive.writestr(
                f"OEBPS/c{index}.xhtml",
                f"<html><body><h1>{title}</h1><p>{body}</p></body></html>",
            )
    return output.getvalue()


def test_txt_preserves_crlf_canonical_coordinates_and_stable_ids() -> None:
    raw = "第一章 初见\r\n  陈平安说：记住。\r\n\r\n第二章 再会\r\n重复句。".encode()
    source = SourceInput(raw, "demo.txt", "txt", "演示")
    options = ParserOptions(chunk_min_chars=16, chunk_max_chars=64)
    first = create_default_registry().parse(source, options)
    second = create_default_registry().parse(source, options)

    assert first.id == second.id
    assert first.canonical_text == raw.decode()
    assert first.canonical_sha256 == second.canonical_sha256
    assert [paragraph.id for paragraph in first.paragraphs] == [
        paragraph.id for paragraph in second.paragraphs
    ]
    for paragraph in first.paragraphs:
        assert first.canonical_text[paragraph.char_start : paragraph.char_end] == paragraph.text
    assert first.metadata["canonical_coordinate_basis"].startswith("original_bytes")


def test_registry_parses_safe_epub_spine() -> None:
    raw = _epub(chapters=(("开端", "风从远方来。"), ("选择", "少年没有回头。")))
    document = create_default_registry().parse(SourceInput(raw, "story.epub"))

    assert document.source_format == "epub"
    assert len([node for node in document.nodes if node.kind == "chapter"]) == 2
    assert "风从远方来。" in [paragraph.text for paragraph in document.paragraphs]
    assert all(
        document.canonical_text[p.char_start : p.char_end] == p.text
        for p in document.paragraphs
    )


def test_epub_rejects_unsafe_and_oversized_archives() -> None:
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as archive:
        archive.writestr("../escape.xhtml", "x")
        archive.writestr("META-INF/container.xml", "<container/>")
    with pytest.raises(SourceImportError, match="unsafe EPUB member"):
        create_default_registry().parse(SourceInput(raw.getvalue(), "bad.epub"))

    limited = ImportLimits(max_original_bytes=8)
    from model_factory.sources.epub import EpubAdapter

    with pytest.raises(ResourceLimitError, match="original_bytes"):
        EpubAdapter(limited).parse(
            SourceInput(_epub(chapters=(("一", "正文"),)), "big.epub"),
            ParserOptions(),
        )


def test_binder_exact_unique_ambiguous_not_found_and_manual_fuzzy() -> None:
    raw = "第一章 测试\n唯一原句。\n重复句。\n重复句。".encode()
    document = create_default_registry().parse(SourceInput(raw, "binder.txt", "txt"))

    unique = bind_quote("唯一原句。", document.paragraphs, document.id)
    ambiguous = bind_quote("重复句。", document.paragraphs, document.id)
    missing = bind_quote("不存在", document.paragraphs, document.id)
    fuzzy = bind_quote(
        "唯一原句!",
        document.paragraphs,
        document.id,
        include_fuzzy_manual_candidate=True,
    )

    assert unique.status == "exact_unique" and unique.promotable
    assert document.canonical_text[
        unique.candidates[0].char_start : unique.candidates[0].char_end
    ] == unique.candidates[0].source_quote
    assert ambiguous.status == "exact_ambiguous"
    assert len(ambiguous.candidates) == 2
    assert all(candidate.requires_human_selection for candidate in ambiguous.candidates)
    assert missing.status == "not_found" and not missing.candidates
    assert fuzzy.status == "fuzzy_manual_candidate"
    assert fuzzy.candidates[0].source_quote != fuzzy.candidates[0].model_quote
    assert not fuzzy.promotable


def test_binder_never_trims_model_quote_before_exact_binding() -> None:
    raw = "第一章 测试\n唯一原句。".encode()
    document = create_default_registry().parse(SourceInput(raw, "whitespace.txt", "txt"))

    result = bind_quote(" 唯一原句。", document.paragraphs, document.id)

    assert result.status == "not_found"
    assert result.model_quote == " 唯一原句。"


def test_service_archives_content_and_returns_api_ready_preflight(tmp_path: Path) -> None:
    service = SourceImportService(ContentAddressedAssetStore(tmp_path))
    source = SourceInput("第一章\n正文。".encode(), "book.txt", "txt")
    asset, preflight = service.preflight(scope_id="study-1", source=source)
    duplicate, second = service.preflight(scope_id="study-1", source=source)

    assert asset == duplicate
    assert (tmp_path / asset.relpath).read_bytes() == source.raw_bytes
    assert preflight.ready_for_candidate_review
    assert preflight.document.id == second.document.id
