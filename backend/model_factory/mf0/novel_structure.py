from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from zh_chapter_splitter import ChapterSplitter, extract_seq


NUMBER_TOKEN = "零一二三四五六七八九十百千万〇两0-9０-９"
ALGORITHM_V2 = "mf0-zh-novel-structure/v2"
ALGORITHM_V3 = "mf0-zh-novel-structure/v3"
SUPPORTED_STRUCTURE_ALGORITHMS = {ALGORITHM_V2, ALGORITHM_V3}

_MARKDOWN_HEADING = re.compile(r"^[ \t]*(#{1,6})[ \t]+(.+?)[ \t]*$")
_NUMBERED_CHAPTER = re.compile(
    rf"^第([{NUMBER_TOKEN}]+)[章回卷集部篇幕场节话](?:$|[ \t　:：、.．\-—].*|.*)$"
)
_BARE_HAN_NUMBER = re.compile(rf"^([{NUMBER_TOKEN}]+)$")
_BODY_BRACKET = re.compile(r"^正文[ \t　]*[【\[][ \t]*([0-9０-９]+)[ \t]*[】\]](?:.*)$")
_BODY_PLAIN_CHAPTER = re.compile(
    rf"^正文[ \t　]*第([{NUMBER_TOKEN}]+)章(?:$|[ \t　:：、.．\-—].*)$"
)
_TITLE_BRACKET = re.compile(
    r"^([^【\[\]\]】\r\n]{1,32})[ \t　]*[【\[][ \t]*"
    r"([0-9０-９]+)[ \t]*[】\]](?:.*)$"
)
_TITLE_SPLIT_BRACKET = re.compile(
    r"^([^【\[\]\]】\r\n]{1,32})[ \t　]*[【\[][ \t]*"
    r"([0-9０-９]{1,3})[ \t]*[】\]][ \t]*([0-9０-９])[ \t]*[】\]](?:.*)$"
)
_SPECIAL_BODY = re.compile(r"^(楔子|引子|序章|序幕|终章)(?:$|[ \t　:：、.．\-—].*)$")
_NON_BODY = re.compile(
    r"(?:版权|出版|目录|校注|序言|前言|编者|编辑|后记|跋|附录|参考文献|"
    r"实体书|团购|购买|广告|推广|完本感言|作者的话|作者有话|请假|通知|公告)"
)
_TAIL_NON_BODY = re.compile(
    r"(?:编辑后记|编者后记|后记|跋|附录|参考文献|实体书|团购|购买|广告|推广|"
    r"完本感言|作者的话|作者有话|请假|通知|公告)"
)
_CHAPTER_TAIL_SEPARATOR = re.compile(r"^[－—-]{4,}题外话[－—-]{4,}$")
_RAW_TAIL_HEADING = re.compile(
    r"^(?:.{1,32}[【\[][ \t]*(?:番外|后记|跋|附录|完本感言)[ \t]*[】\]]|"
    r"[☆★*]+正文结束)"
)
_CHUNK_NON_BODY = re.compile(
    r"(?:题外话|荣誉榜更新|求月票|团购群|棉花糖小说网|mianhuatang\.cc|"
    r"www\.mianhuatang\.cc|更多章节请查看尾部网址|阅读文字版|爬書網|爬书网)",
    re.IGNORECASE,
)

_CN_DIGIT = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000, "万": 10000}
_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")


class NovelStructureError(RuntimeError):
    """Raised when reliable body/chapter boundaries cannot be proven."""


@dataclass(frozen=True, slots=True)
class LineSpan:
    start_cp: int
    content_end_cp: int
    end_cp: int
    text: str


@dataclass(frozen=True, slots=True)
class ChapterSpan:
    chapter_id: str
    ordinal: int
    sequence: int | None
    title: str
    heading_start_cp: int
    heading_end_cp: int
    body_start_cp: int
    body_end_cp: int
    detector: str


@dataclass(frozen=True, slots=True)
class ParagraphSpan:
    start_cp: int
    end_cp: int


@dataclass(frozen=True, slots=True)
class ChunkSpan:
    start_cp: int
    end_cp: int
    first_paragraph: int
    last_paragraph: int


def _iter_lines(text: str) -> list[LineSpan]:
    lines: list[LineSpan] = []
    cursor = 0
    for raw in text.splitlines(keepends=True):
        content = raw.rstrip("\r\n")
        lines.append(LineSpan(cursor, cursor + len(content), cursor + len(raw), content))
        cursor += len(raw)
    if cursor < len(text):
        lines.append(LineSpan(cursor, len(text), len(text), text[cursor:]))
    return lines


def _to_int(value: str) -> int | None:
    value = value.translate(_FULLWIDTH_DIGITS)
    if value.isdigit():
        return int(value)
    total = 0
    section = 0
    current = 0
    for char in value:
        if char in _CN_DIGIT:
            current = _CN_DIGIT[char]
        elif char in _CN_UNIT:
            unit = _CN_UNIT[char]
            if unit == 10000:
                total += (section + current) * unit
                section = 0
            else:
                section += (current or 1) * unit
            current = 0
        else:
            return None
    return total + section + current


def _markdown_candidate(line: LineSpan) -> tuple[int, str] | None:
    match = _MARKDOWN_HEADING.match(line.text)
    if not match:
        return None
    return len(match.group(1)), match.group(2).strip()


def _numbered_sequence(title: str) -> int | None:
    if not _NUMBERED_CHAPTER.match(title):
        return None
    if not any(pattern.match(title) for pattern in ChapterSplitter.STRONG_CHAPTER_PATTERNS):
        return None
    return extract_seq(title)


def _body_bracket_sequence(title: str) -> int | None:
    match = _BODY_BRACKET.match(title)
    return _to_int(match.group(1)) if match else None


def _body_plain_sequence(title: str) -> int | None:
    match = _BODY_PLAIN_CHAPTER.match(title)
    return _to_int(match.group(1)) if match else None


def _title_bracket_candidate(title: str) -> tuple[str, int] | None:
    match = _TITLE_SPLIT_BRACKET.match(title)
    if match:
        sequence = _to_int(match.group(2) + match.group(3))
        if sequence is not None:
            return match.group(1).strip(), sequence
    match = _TITLE_BRACKET.match(title)
    if not match:
        return None
    sequence = _to_int(match.group(2))
    if sequence is None:
        return None
    return match.group(1).strip(), sequence


def _sequence_quality(sequences: Iterable[int | None]) -> tuple[int, int, int]:
    values = [value for value in sequences if value is not None]
    adjacent = sum(second == first + 1 for first, second in zip(values, values[1:]))
    nondecreasing = sum(second >= first for first, second in zip(values, values[1:]))
    return len(values), adjacent, nondecreasing


def _is_reliable_sequence(sequences: list[int | None], *, minimum: int = 3) -> bool:
    count, adjacent, nondecreasing = _sequence_quality(sequences)
    if count < minimum:
        return False
    comparisons = count - 1
    return adjacent * 10 >= comparisons * 8 and nondecreasing * 10 >= comparisons * 9


def _markdown_numbered(lines: list[LineSpan]) -> list[tuple[LineSpan, str, int | None]]:
    by_level: dict[int, list[tuple[LineSpan, str, int | None]]] = {}
    for line in lines:
        candidate = _markdown_candidate(line)
        if not candidate:
            continue
        level, title = candidate
        sequence = _numbered_sequence(title)
        if sequence is not None or _SPECIAL_BODY.match(title):
            by_level.setdefault(level, []).append((line, title, sequence))
    reliable = [
        candidates
        for candidates in by_level.values()
        if _is_reliable_sequence([item[2] for item in candidates])
    ]
    if not reliable:
        return []
    return max(
        reliable,
        key=lambda items: (_sequence_quality(item[2] for item in items), len(items)),
    )


def _markdown_bare_han(lines: list[LineSpan]) -> list[tuple[LineSpan, str, int | None]]:
    by_level: dict[int, list[tuple[LineSpan, str, int | None]]] = {}
    for line in lines:
        candidate = _markdown_candidate(line)
        if not candidate:
            continue
        level, title = candidate
        match = _BARE_HAN_NUMBER.match(title)
        if match:
            by_level.setdefault(level, []).append((line, title, _to_int(match.group(1))))
    reliable = [
        candidates
        for candidates in by_level.values()
        if _is_reliable_sequence([item[2] for item in candidates], minimum=20)
    ]
    return max(reliable, key=len) if reliable else []


def _body_bracketed(lines: list[LineSpan]) -> list[tuple[LineSpan, str, int | None]]:
    candidates: list[tuple[LineSpan, str, int | None]] = []
    for line in lines:
        title = line.text.strip()
        sequence = _body_bracket_sequence(title)
        if sequence is not None:
            candidates.append((line, title, sequence))
    if len(candidates) < 20:
        return []
    values = [item[2] for item in candidates]
    adjacent = sum(
        second == first + 1
        for first, second in zip(values, values[1:])
        if first is not None and second is not None
    )
    resets = sum(
        second <= first
        for first, second in zip(values, values[1:])
        if first is not None and second is not None
    )
    if adjacent * 10 < (len(values) - 1) * 8 or resets > max(4, len(values) // 20):
        return []
    return candidates


def _alternate_bracketed(lines: list[LineSpan]) -> list[tuple[LineSpan, str, int | None]]:
    """Recover a later corrupted title-prefix run without admitting unrelated bracketed lines."""

    body_candidates = _body_bracketed(lines)
    if not body_candidates:
        return []
    candidates = list(body_candidates)
    last_body_line = body_candidates[-1][0]

    plain_candidates = [
        (line, line.text.strip(), sequence)
        for line in lines
        if line.start_cp > last_body_line.start_cp
        and (sequence := _body_plain_sequence(line.text.strip())) is not None
    ]
    title_prefixes: dict[str, list[tuple[LineSpan, str, int | None]]] = {}
    for line in lines:
        if line.start_cp <= last_body_line.start_cp:
            continue
        title = line.text.strip()
        candidate = _title_bracket_candidate(title)
        if candidate is None:
            continue
        prefix, sequence = candidate
        if prefix == "正文" or _NON_BODY.search(prefix):
            continue
        title_prefixes.setdefault(prefix, []).append((line, title, sequence))
    for prefix, items in list(title_prefixes.items()):
        cleaned: list[tuple[LineSpan, str, int | None]] = []
        for index, item in enumerate(items):
            sequence = item[2]
            if (
                cleaned
                and isinstance(sequence, int)
                and isinstance(cleaned[-1][2], int)
                and sequence != cleaned[-1][2] + 1
                and index + 1 == len(items)
            ):
                break
            cleaned.append(item)
        title_prefixes[prefix] = cleaned
    reliable_alternates = [
        items
        for items in title_prefixes.values()
        if _is_reliable_sequence([item[2] for item in items], minimum=20)
    ]
    if not reliable_alternates:
        return candidates
    alternate = max(reliable_alternates, key=len)

    bridging = [
        item
        for item in plain_candidates
        if last_body_line.start_cp < item[0].start_cp < alternate[0][0].start_cp
    ]
    if len(bridging) > 1:
        raise NovelStructureError("ambiguous plain chapter headings before alternate title run")
    candidates.extend(bridging)
    candidates.extend(alternate)
    return candidates


def detect_chapters(
    text: str,
    work_id: str,
    *,
    algorithm_id: str = ALGORITHM_V3,
) -> tuple[str, list[ChapterSpan]]:
    """Detect trustworthy chapter intervals without normalizing or rewriting source text."""

    if algorithm_id not in SUPPORTED_STRUCTURE_ALGORITHMS:
        raise NovelStructureError(f"unsupported frozen structure algorithm: {algorithm_id}")
    lines = _iter_lines(text)
    candidates = [
        ("markdown_numbered", _markdown_numbered(lines)),
        ("markdown_bare_han", _markdown_bare_han(lines)),
        (
            "body_bracketed",
            _body_bracketed(lines)
            if algorithm_id == ALGORITHM_V2
            else _alternate_bracketed(lines),
        ),
    ]
    detector, headings = max(candidates, key=lambda item: len(item[1]))
    if not headings:
        raise NovelStructureError(
            f"no reliable chapter sequence; refusing fixed-window fallback: {work_id}"
        )

    markdown_barriers = [
        line.start_cp
        for line in lines
        if _markdown_candidate(line) is not None
    ]
    chapters: list[ChapterSpan] = []
    for index, (line, title, sequence) in enumerate(headings):
        body_start = line.end_cp
        body_end = headings[index + 1][0].start_cp if index + 1 < len(headings) else len(text)
        body_end = min(
            (offset for offset in markdown_barriers if body_start <= offset < body_end),
            default=body_end,
        )
        if algorithm_id == ALGORITHM_V2:
            if index + 1 == len(headings) and detector != "body_bracketed":
                for tail_line in lines:
                    if tail_line.start_cp <= body_start:
                        continue
                    candidate = _markdown_candidate(tail_line)
                    if candidate and _TAIL_NON_BODY.search(candidate[1]):
                        body_end = tail_line.start_cp
                        break
        else:
            for tail_line in lines:
                if not body_start <= tail_line.start_cp < body_end:
                    continue
                tail_title = tail_line.text.strip()
                candidate = _markdown_candidate(tail_line)
                if _CHAPTER_TAIL_SEPARATOR.match(tail_title) or (
                    index + 1 == len(headings)
                    and (
                        (candidate and _TAIL_NON_BODY.search(candidate[1]))
                        or _RAW_TAIL_HEADING.match(tail_title)
                    )
                ):
                    body_end = tail_line.start_cp
                    break
        if body_end <= body_start or not text[body_start:body_end].strip():
            continue
        ordinal = len(chapters)
        chapter_id = f"{work_id}-chapter-{ordinal + 1:04d}"
        chapters.append(
            ChapterSpan(
                chapter_id=chapter_id,
                ordinal=ordinal,
                sequence=sequence,
                title=title,
                heading_start_cp=line.start_cp,
                heading_end_cp=line.content_end_cp,
                body_start_cp=body_start,
                body_end_cp=body_end,
                detector=detector,
            )
        )
    if len(chapters) >= 2:
        lengths = [item.body_end_cp - item.body_start_cp for item in chapters[:-1]]
        median = sorted(lengths)[len(lengths) // 2]
        last_length = chapters[-1].body_end_cp - chapters[-1].body_start_cp
        excessive_ratio = 5 if algorithm_id == ALGORITHM_V2 else 8
        if last_length > 50_000 and last_length > median * excessive_ratio:
            if algorithm_id == ALGORITHM_V2:
                chapters.pop()
            else:
                raise NovelStructureError(f"unbounded final chapter region: {work_id}")
    if len(chapters) < 3:
        raise NovelStructureError(f"too few trustworthy chapters: {work_id}")
    if _NON_BODY.search(chapters[0].title):
        raise NovelStructureError(f"first detected chapter is non-body matter: {work_id}")
    return detector, chapters


def paragraph_spans(text: str, chapter: ChapterSpan) -> list[ParagraphSpan]:
    paragraphs: list[ParagraphSpan] = []
    for line in _iter_lines(text[chapter.body_start_cp : chapter.body_end_cp]):
        raw_start = chapter.body_start_cp + line.start_cp
        raw_end = chapter.body_start_cp + line.content_end_cp
        while raw_start < raw_end and text[raw_start].isspace():
            raw_start += 1
        while raw_end > raw_start and text[raw_end - 1].isspace():
            raw_end -= 1
        if raw_start < raw_end:
            paragraphs.append(ParagraphSpan(raw_start, raw_end))
    return paragraphs


def chapter_chunk_spans(
    text: str,
    chapter: ChapterSpan,
    *,
    target_chars: int = 2400,
    minimum_chars: int = 1200,
    maximum_chars: int = 3600,
    algorithm_id: str = ALGORITHM_V3,
) -> list[ChunkSpan]:
    """Merge consecutive paragraphs inside one chapter; never overlap or cross chapters."""

    paragraphs = paragraph_spans(text, chapter)
    chunks: list[ChunkSpan] = []
    start_index = 0
    while start_index < len(paragraphs):
        end_index = start_index
        while end_index + 1 < len(paragraphs):
            candidate_end = paragraphs[end_index + 1].end_cp
            if candidate_end - paragraphs[start_index].start_cp > maximum_chars:
                break
            end_index += 1
            if candidate_end - paragraphs[start_index].start_cp >= target_chars:
                break
        start_cp = paragraphs[start_index].start_cp
        end_cp = paragraphs[end_index].end_cp
        length = end_cp - start_cp
        if minimum_chars <= length <= maximum_chars and (
            algorithm_id == ALGORITHM_V2
            or not _CHUNK_NON_BODY.search(text[start_cp:end_cp])
        ):
            chunks.append(ChunkSpan(start_cp, end_cp, start_index, end_index))
        start_index = end_index + 1
    return chunks
