from __future__ import annotations

import re
from dataclasses import dataclass

_NUMBER = "一二三四五六七八九十百千万零〇两0-9０-９"
_VOLUME = re.compile(
    rf"^[ \t]*(?:第[{_NUMBER}]+[卷册部]|卷[{_NUMBER}]+|前传|外传)"
    rf"(?:[ \t:：·・‧•∙].{{0,40}})?[ \t]*$"
)
_CHAPTER = re.compile(
    rf"^[ \t]*(?:第[{_NUMBER}]+[章回节话篇]|楔子|序章|序幕|序言|尾声|终章|"
    rf"后记|番外(?:篇)?)(?:[ \t:：·・‧•∙].{{0,40}})?[ \t]*$"
)


@dataclass(frozen=True, slots=True)
class ParsedNode:
    kind: str
    ordinal: int
    title: str
    char_start: int
    char_end: int
    body_start: int
    body_end: int
    parent_ordinal: int | None
    confidence: str


@dataclass(frozen=True, slots=True)
class _Line:
    start: int
    content_end: int
    end: int
    text: str


def iter_physical_lines(text: str) -> list[_Line]:
    result: list[_Line] = []
    for match in re.finditer(r"[^\r\n]*(?:\r\n|\r|\n|$)", text):
        raw = match.group(0)
        if not raw and match.start() == len(text):
            continue
        body = raw.rstrip("\r\n")
        result.append(_Line(match.start(), match.start() + len(body), match.end(), body))
    return result


def parse_structure(text: str, hardcut_chars: int = 8_000) -> tuple[list[ParsedNode], str]:
    lines = iter_physical_lines(text)
    headers: list[tuple[_Line, str]] = []
    for line in lines:
        stripped = line.text.strip()
        if not stripped:
            continue
        if _CHAPTER.fullmatch(line.text):
            headers.append((line, "chapter"))
        elif _VOLUME.fullmatch(line.text):
            headers.append((line, "volume"))
    if not headers:
        return _hardcut(text, hardcut_chars), "hardcut"

    nodes: list[ParsedNode] = []
    parent_ordinal: int | None = None
    for index, (line, kind) in enumerate(headers):
        end = headers[index + 1][0].start if index + 1 < len(headers) else len(text)
        ordinal = index + 1
        if kind == "volume":
            parent_ordinal = ordinal
        nodes.append(
            ParsedNode(
                kind=kind,
                ordinal=ordinal,
                title=line.text.strip(),
                char_start=line.start,
                char_end=end,
                body_start=line.end,
                body_end=end,
                parent_ordinal=parent_ordinal if kind == "chapter" else None,
                confidence="confirmed",
            )
        )
    return nodes, "structured"


def _hardcut(text: str, target: int) -> list[ParsedNode]:
    if not text:
        return []
    lines = iter_physical_lines(text)
    starts = [0]
    cursor = target
    while cursor < len(text):
        next_line = next((line.start for line in lines if line.start >= cursor), len(text))
        if next_line <= starts[-1]:
            next_line = min(len(text), starts[-1] + target)
        starts.append(next_line)
        cursor = next_line + target
    nodes: list[ParsedNode] = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(text)
        nodes.append(
            ParsedNode(
                kind="chapter",
                ordinal=index + 1,
                title=f"未识别章节 {index + 1}",
                char_start=start,
                char_end=end,
                body_start=start,
                body_end=end,
                parent_ordinal=None,
                confidence="uncertain",
            )
        )
    return nodes
