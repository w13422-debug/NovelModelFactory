from __future__ import annotations

from pathlib import Path

from .assembly import assemble_document
from .encoding import decode_original_bytes
from .limits import DEFAULT_LIMITS, ImportLimits, require_original_size
from .models import ImportIssue, NormalizedDocument, ParserOptions, SourceInput


class TxtAdapter:
    name = "mf_txt"
    version = "1.0.0"
    formats = ("txt",)
    extensions = (".txt",)

    def __init__(self, limits: ImportLimits | None = None) -> None:
        self.limits = limits or DEFAULT_LIMITS

    def sniff(self, source: SourceInput) -> float:
        if source.raw_bytes.startswith(b"PK\x03\x04"):
            return 0.0
        sample = source.raw_bytes[:65_536]
        if sample and sample.count(b"\x00") / len(sample) > 0.2:
            return 0.05
        decoded = decode_original_bytes(sample)
        if not decoded.text:
            return 0.4 if Path(source.file_name).suffix.lower() == ".txt" else 0.1
        printable = sum(
            character.isprintable() or character in "\r\n\t" for character in decoded.text
        )
        return min(1.0, printable / len(decoded.text) + 0.1)

    def parse(self, source: SourceInput, options: ParserOptions) -> NormalizedDocument:
        require_original_size(source.raw_bytes, self.limits)
        decoded = decode_original_bytes(source.raw_bytes, options.encoding)
        issues: list[ImportIssue] = []
        if decoded.used_replacement:
            position = decoded.text.find("\ufffd")
            issues.append(
                ImportIssue(
                    "ENCODING_REPLACED",
                    "warn",
                    "解码产生替换字符，必须核对编码和逐字坐标。",
                    position if position >= 0 else None,
                    position + 1 if position >= 0 else None,
                )
            )
        if source.raw_bytes.startswith(b"PK\x03\x04"):
            issues.append(
                ImportIssue("SOURCE_FORMAT_MISMATCH", "block", "ZIP/EPUB 内容不能按 TXT 导入。")
            )
        return assemble_document(
            source=source,
            canonical_text=decoded.text,
            source_format="txt",
            encoding=decoded.encoding,
            parser_name=self.name,
            parser_version=self.version,
            options=options,
            issues=issues,
            parser_metadata={
                "had_bom": decoded.had_bom,
                "used_replacement": decoded.used_replacement,
                "canonical_coordinate_basis": "original_bytes_decoded_without_newline_translation",
            },
        )
