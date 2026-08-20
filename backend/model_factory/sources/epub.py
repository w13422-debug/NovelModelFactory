from __future__ import annotations

import io
import posixpath
import re
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import PurePosixPath
from xml.etree import ElementTree

from .assembly import assemble_document
from .limits import DEFAULT_LIMITS, ImportLimits, ResourceLimitError, require_original_size
from .models import NormalizedDocument, ParserOptions, SourceImportError, SourceInput

_CONTAINER = "META-INF/container.xml"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _safe_member(name: str) -> str:
    normalized = posixpath.normpath(name.replace("\\", "/")).lstrip("/")
    if not normalized or normalized == "." or normalized.startswith("../"):
        raise SourceImportError(f"unsafe EPUB member path: {name}")
    return normalized


def validate_epub_archive(archive: zipfile.ZipFile, limits: ImportLimits) -> None:
    infos = archive.infolist()
    if len(infos) > limits.max_zip_entries:
        raise ResourceLimitError("zip_entries", len(infos), limits.max_zip_entries)
    total = 0
    seen: set[str] = set()
    for info in infos:
        name = _safe_member(info.filename)
        folded = name.casefold()
        if folded in seen:
            raise SourceImportError(f"duplicate EPUB member path: {name}")
        seen.add(folded)
        if info.file_size > limits.max_zip_member_bytes:
            raise ResourceLimitError(
                "zip_member_bytes", info.file_size, limits.max_zip_member_bytes
            )
        total += info.file_size
        if total > limits.max_zip_total_bytes:
            raise ResourceLimitError("zip_total_bytes", total, limits.max_zip_total_bytes)
        if info.is_dir() or info.file_size == 0:
            continue
        ratio = float("inf") if info.compress_size <= 0 else info.file_size / info.compress_size
        if ratio > limits.max_zip_compression_ratio:
            raise ResourceLimitError(
                "zip_compression_ratio", round(ratio, 3), limits.max_zip_compression_ratio
            )


def _read_member(archive: zipfile.ZipFile, name: str, limits: ImportLimits) -> bytes:
    safe_name = _safe_member(name)
    try:
        info = archive.getinfo(safe_name)
    except KeyError as error:
        raise SourceImportError(f"missing EPUB member: {safe_name}") from error
    if info.file_size > limits.max_zip_member_bytes:
        raise ResourceLimitError("zip_member_bytes", info.file_size, limits.max_zip_member_bytes)
    with archive.open(info) as stream:
        raw = stream.read(limits.max_zip_member_bytes + 1)
    if len(raw) > limits.max_zip_member_bytes:
        raise ResourceLimitError("zip_member_bytes", len(raw), limits.max_zip_member_bytes)
    return raw


class _XhtmlText(HTMLParser):
    block_tags = {"p", "div", "br", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "section"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0

    def _newline(self) -> None:
        if self.parts and not self.parts[-1].endswith(("\n", "\r")):
            self.parts.append("\n")

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in {"script", "style"}:
            self.skip_depth += 1
        if tag in self.block_tags:
            self._newline()

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self.skip_depth:
            self.skip_depth -= 1
        if tag in self.block_tags:
            self._newline()

    def handle_data(self, data: str) -> None:
        if not self.skip_depth:
            self.parts.append(data)

    def text(self) -> str:
        return "".join(self.parts)


@dataclass(frozen=True, slots=True)
class EpubText:
    text: str
    spine_members: tuple[str, ...]


def extract_epub_text(raw: bytes, limits: ImportLimits) -> EpubText:
    require_original_size(raw, limits)
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as error:
        raise SourceImportError("invalid EPUB ZIP container") from error
    with archive:
        validate_epub_archive(archive, limits)
        container = ElementTree.fromstring(_read_member(archive, _CONTAINER, limits))
        rootfile = next(
            (
                element.get("full-path")
                for element in container.iter()
                if _local(element.tag) == "rootfile"
            ),
            None,
        )
        if not rootfile:
            raise SourceImportError("EPUB container has no OPF rootfile")
        opf_path = _safe_member(rootfile)
        opf = ElementTree.fromstring(_read_member(archive, opf_path, limits))
        base = posixpath.dirname(opf_path)
        manifest: dict[str, str] = {}
        spine_ids: list[str] = []
        for element in opf.iter():
            name = _local(element.tag)
            if name == "item" and element.get("id") and element.get("href"):
                manifest[element.get("id", "")] = element.get("href", "")
            elif name == "itemref" and element.get("idref"):
                spine_ids.append(element.get("idref", ""))
        members = tuple(
            _safe_member(posixpath.join(base, manifest[item_id]))
            for item_id in spine_ids
            if item_id in manifest
        )
        if not members:
            raise SourceImportError("EPUB spine is empty")
        sections: list[str] = []
        for index, member in enumerate(members, start=1):
            parser = _XhtmlText()
            parser.feed(_read_member(archive, member, limits).decode("utf-8", errors="replace"))
            body_lines = [line.strip() for line in parser.text().splitlines() if line.strip()]
            title = _title_from_lines(body_lines, member, index)
            body = body_lines[1:] if body_lines and body_lines[0] == title else body_lines
            sections.append(f"第{index}章 {title}\n" + "\n".join(body))
        return EpubText("\n\n".join(sections), members)


def _title_from_lines(lines: list[str], member: str, index: int) -> str:
    if lines and 0 < len(lines[0]) <= 80:
        return re.sub(r"^第[^ ]+[章节回话篇]\s*", "", lines[0]).strip() or f"章节 {index}"
    stem = PurePosixPath(member).stem.strip()
    return stem or f"章节 {index}"


class EpubAdapter:
    name = "mf_epub"
    version = "1.0.0"
    formats = ("epub",)
    extensions = (".epub",)

    def __init__(self, limits: ImportLimits | None = None) -> None:
        self.limits = limits or DEFAULT_LIMITS

    def sniff(self, source: SourceInput) -> float:
        if not source.raw_bytes.startswith(b"PK"):
            return 0.0
        try:
            with zipfile.ZipFile(io.BytesIO(source.raw_bytes)) as archive:
                validate_epub_archive(archive, self.limits)
                return 1.0 if _CONTAINER in archive.namelist() else 0.2
        except (SourceImportError, ResourceLimitError, zipfile.BadZipFile):
            return 0.0

    def parse(self, source: SourceInput, options: ParserOptions) -> NormalizedDocument:
        extracted = extract_epub_text(source.raw_bytes, self.limits)
        return assemble_document(
            source=source,
            canonical_text=extracted.text,
            source_format="epub",
            encoding="epub-xhtml-utf8",
            parser_name=self.name,
            parser_version=self.version,
            options=options,
            locator_metadata={"spine_members": list(extracted.spine_members)},
            parser_metadata={"spine_members": list(extracted.spine_members)},
        )
