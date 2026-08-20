from __future__ import annotations

from dataclasses import replace
from difflib import SequenceMatcher

from model_factory.provenance import content_sha256

from .models import BindingCandidate, BindingResult, SourceParagraph


def bind_quote(
    model_quote: str,
    paragraphs: tuple[SourceParagraph, ...],
    document_id: str,
    *,
    include_fuzzy_manual_candidate: bool = False,
    fuzzy_threshold: float = 0.72,
) -> BindingResult:
    """Bind exact evidence in a closed world; fuzzy output can never promote."""

    if any(paragraph.document_id != document_id for paragraph in paragraphs):
        raise ValueError("all binder paragraphs must belong to the target document")
    # Exact binding must preserve the model's bytes/code points.  Trimming here
    # would falsely promote a quote whose leading/trailing whitespace was not
    # actually copied from the source.
    quote = model_quote
    if not quote.strip():
        return BindingResult("not_found", model_quote, ())
    exact: list[BindingCandidate] = []
    for paragraph in paragraphs:
        cursor = 0
        while True:
            start = paragraph.text.find(quote, cursor)
            if start < 0:
                break
            end = start + len(quote)
            source_quote = paragraph.text[start:end]
            exact.append(
                BindingCandidate(
                    document_id=document_id,
                    paragraph_id=paragraph.id,
                    char_start=paragraph.char_start + start,
                    char_end=paragraph.char_start + end,
                    source_quote=source_quote,
                    source_quote_sha256=content_sha256(source_quote),
                    model_quote=model_quote,
                    method="exact",
                    score=1.0,
                    requires_human_selection=False,
                )
            )
            cursor = start + 1
    if exact:
        status = "exact_unique" if len(exact) == 1 else "exact_ambiguous"
        if len(exact) > 1:
            exact = [
                replace(candidate, requires_human_selection=True)
                for candidate in exact
            ]
        return BindingResult(status, model_quote, tuple(exact))
    if not include_fuzzy_manual_candidate:
        return BindingResult("not_found", model_quote, ())
    fuzzy = _best_fuzzy(quote, paragraphs)
    if fuzzy is None or fuzzy.score < fuzzy_threshold:
        return BindingResult("not_found", model_quote, ())
    return BindingResult("fuzzy_manual_candidate", model_quote, (fuzzy,))


def _best_fuzzy(
    quote: str, paragraphs: tuple[SourceParagraph, ...]
) -> BindingCandidate | None:
    best: BindingCandidate | None = None
    for paragraph in paragraphs:
        if not paragraph.text:
            continue
        matcher = SequenceMatcher(None, quote, paragraph.text, autojunk=False)
        block = max(matcher.get_matching_blocks(), key=lambda item: item.size)
        if block.size == 0:
            continue
        start = max(0, block.b - block.a)
        end = min(len(paragraph.text), start + len(quote))
        source_quote = paragraph.text[start:end]
        score = SequenceMatcher(None, quote, source_quote, autojunk=False).ratio()
        candidate = BindingCandidate(
            document_id=paragraph.document_id,
            paragraph_id=paragraph.id,
            char_start=paragraph.char_start + start,
            char_end=paragraph.char_start + end,
            source_quote=source_quote,
            source_quote_sha256=content_sha256(source_quote),
            model_quote=quote,
            method="fuzzy",
            score=round(score, 6),
            requires_human_selection=True,
        )
        if best is None or candidate.score > best.score:
            best = candidate
    return best
