from __future__ import annotations

import hashlib
import json
import re
import shutil
import uuid
from xml.etree import ElementTree
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Sequence

from model_factory.mf0.contracts import current_selection_contract_hashes, load_selection_gate
from model_factory.mf0.selection import (
    GENERATION_ID_PATTERN,
    GENERATION_SCHEMA,
    SUPPORTED_GENERATION_SCHEMAS,
    SelectionPreparationError,
    canonical_json,
    filesystem_path,
    prepare_selection_generation,
    validate_selection_generation,
)
from model_factory.sources.epub import extract_epub_text
from model_factory.sources.limits import DEFAULT_LIMITS, ResourceLimitError
from model_factory.sources.models import SourceImportError

ALLOWED_SELECTION_SUFFIXES = {".txt", ".md", ".markdown", ".epub"}
EPUB_SELECTION_CANONICALIZER = "mf0-epub-spine-body/v2"

_EPUB_SECTION_HEADING = re.compile(r"(?m)^第([1-9][0-9]*)章 (.+)$")
_EPUB_NON_BODY_TITLE = re.compile(
    r"(?:封面|扉页|目录|说明|年表|关键词|序言|前言|后记|跋|附录|创作缘起|版权|"
    r"制作说明|CIP|编目|封底|书名页|内容简介|故事简介|图[0-9]+|Cover|"
    r"Dedicated to|When you are old|当你老了)",
    re.IGNORECASE,
)
_EPUB_TAIL_TITLE = re.compile(
    r"(?:后记|跋|附录|制作说明|CIP|编目|封底)",
    re.IGNORECASE,
)
_EPUB_NON_BODY_PREFIX = re.compile(r"^\s*(?:目录|Contents?)(?:\s|$)", re.IGNORECASE)
_EPUB_MIN_SECTION_CHINESE = 500
_EPUB_MIN_SECTION_NONSPACE = 800


@dataclass(frozen=True, slots=True)
class SelectionSource:
    path: Path
    title: str
    author: str = ""


@dataclass(frozen=True, slots=True)
class _CanonicalSelectionSource:
    content: bytes
    suffix: str
    encoding: str
    provenance: dict[str, Any]


def _epub_selection_markdown(raw: bytes, source_name: str) -> _CanonicalSelectionSource:
    """Project content-bearing EPUB spine sections to deterministic Markdown chapters.

    EPUB ZIP/OPF/spine/XHTML parsing is delegated to the already-tested MF-1 importer.
    This thin MF-0 projection discards known front/tail matter and sections too small to
    be useful for the frozen selection chunk policy.  Chapter markers are synthetic,
    but every boundary comes from one original spine resource and no source body text
    is normalized after the MF-1 canonical extraction.
    """

    try:
        extracted = extract_epub_text(raw, DEFAULT_LIMITS)
    except (ElementTree.ParseError, ResourceLimitError, SourceImportError) as error:
        raise SelectionPreparationError(
            f"cannot extract EPUB source {source_name}: {error}"
        ) from error
    headings = list(_EPUB_SECTION_HEADING.finditer(extracted.text))
    selected: list[tuple[str, str]] = []
    body_started = False
    for index, heading in enumerate(headings):
        title = heading.group(2).strip()
        end = headings[index + 1].start() if index + 1 < len(headings) else len(extracted.text)
        body = extracted.text[heading.end() : end].strip()
        if body_started and _EPUB_TAIL_TITLE.search(title):
            break
        chinese = sum(
            "\u3400" <= char <= "\u4dbf"
            or "\u4e00" <= char <= "\u9fff"
            or "\uf900" <= char <= "\ufaff"
            for char in body
        )
        non_space = sum(not char.isspace() for char in body)
        if (
            _EPUB_NON_BODY_TITLE.search(title)
            or _EPUB_NON_BODY_PREFIX.search(body)
            or chinese < _EPUB_MIN_SECTION_CHINESE
            or non_space < _EPUB_MIN_SECTION_NONSPACE
        ):
            continue
        body_started = True
        selected.append((title, body))
    if len(selected) < 3:
        raise SelectionPreparationError(
            f"EPUB has fewer than 3 trustworthy content-bearing spine sections: {source_name}"
        )
    canonical = "\n\n".join(
        f"## 第{ordinal}章 {title}\n{body}"
        for ordinal, (title, body) in enumerate(selected, start=1)
    )
    return _CanonicalSelectionSource(
        content=canonical.encode("utf-8"),
        suffix=".md",
        encoding="utf-8",
        provenance={
            "source_format": "epub",
            "canonicalizer_id": EPUB_SELECTION_CANONICALIZER,
            "original_sha256": hashlib.sha256(raw).hexdigest(),
            "original_size": len(raw),
            "spine_member_count": len(extracted.spine_members),
            "selected_spine_section_count": len(selected),
        },
    )


def _canonical_selection_source(raw: bytes, source_path: Path) -> _CanonicalSelectionSource:
    if source_path.suffix.lower() == ".epub":
        return _epub_selection_markdown(raw, source_path.name)
    return _CanonicalSelectionSource(
        content=raw,
        suffix=source_path.suffix.lower(),
        encoding=_decode_encoding(raw, source_path.name),
        provenance={
            "source_format": "plain_text",
            "original_sha256": hashlib.sha256(raw).hexdigest(),
            "original_size": len(raw),
        },
    )


def get_selection_generation(
    output_root: Path,
    generation_id: str,
    *,
    require_current: bool = False,
) -> dict[str, Any]:
    """Load one generation only after revalidating every frozen member.

    The returned manifest is never trusted from the directory name alone.  This
    helper is shared by Gold authoring and the future A/B runner so neither can
    accidentally consume a superseded or corrupted selection generation.
    """

    if not GENERATION_ID_PATTERN.fullmatch(generation_id):
        raise SelectionPreparationError("invalid model-selection generation id")
    manifest_path = output_root.expanduser().resolve() / generation_id / "manifest.json"
    if not filesystem_path(manifest_path).is_file():
        raise SelectionPreparationError("model-selection generation does not exist")
    validation = validate_selection_generation(manifest_path)
    try:
        payload = json.loads(filesystem_path(manifest_path).read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SelectionPreparationError(f"cannot read selection manifest: {error}") from error
    if payload.get("generation_id") != generation_id or manifest_path.parent.name != generation_id:
        raise SelectionPreparationError("model-selection generation identity mismatch")
    contract_status = "superseded"
    if _matches_current_contracts(payload) and not _has_newer_matching_generation(
        output_root, generation_id
    ):
        contract_status = "current"
    if require_current and contract_status != "current":
        raise SelectionPreparationError(
            "superseded model-selection generation cannot author Gold or run formal A/B"
        )
    return {
        "manifest_path": manifest_path,
        "manifest": payload,
        "validation": validation,
        "contract_status": contract_status,
    }


def _matches_current_contracts(payload: dict[str, Any]) -> bool:
    """Return whether a v2 generation binds exactly to today's frozen contracts."""

    frozen_contracts = payload.get("contracts")
    expected_contracts = current_selection_contract_hashes()
    return (
        payload.get("schema") == GENERATION_SCHEMA
        and isinstance(frozen_contracts, dict)
        and all(
            isinstance(frozen_contracts.get(name), dict)
            and frozen_contracts[name].get("sha256") == digest
            for name, digest in expected_contracts.items()
        )
    )


def _has_newer_matching_generation(output_root: Path, generation_id: str) -> bool:
    """Return whether a later valid generation supersedes an already validated target.

    Generation IDs sort by their UTC timestamp prefix.  The target has already passed
    full validation in ``get_selection_generation``, so only lexically newer candidates
    can change its status.  This keeps the current-authority gate fail closed without
    revalidating the target or every historical generation on each request.
    """

    if not filesystem_path(output_root).is_dir():
        return False
    manifest_paths = sorted(filesystem_path(output_root).glob("*/manifest.json"), reverse=True)
    for manifest_path in manifest_paths:
        candidate_id = manifest_path.parent.name
        if candidate_id <= generation_id:
            break
        if not GENERATION_ID_PATTERN.fullmatch(candidate_id):
            continue
        try:
            validate_selection_generation(manifest_path)
            payload = json.loads(filesystem_path(manifest_path).read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, SelectionPreparationError):
            continue
        if isinstance(payload, dict) and _matches_current_contracts(payload):
            return True
    return False


def _decode_encoding(raw: bytes, source_name: str) -> str:
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            raw.decode("utf-8-sig")
            return "utf-8-sig"
        except UnicodeDecodeError as error:
            raise SelectionPreparationError(f"invalid UTF-8 BOM source: {source_name}") from error
    try:
        raw.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        try:
            raw.decode("gb18030")
            return "gb18030"
        except UnicodeDecodeError as error:
            raise SelectionPreparationError(
                f"source encoding must be UTF-8 or GB18030: {source_name}"
            ) from error


def _generation_id() -> str:
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return f"mf0-selection-{timestamp}-{uuid.uuid4().hex[:8]}"


def create_selection_generation(
    *,
    sources: Sequence[SelectionSource],
    output_root: Path,
    target_chunks: int = 200,
) -> dict[str, Any]:
    gate = load_selection_gate()
    if len(sources) < gate["minimum_works"]:
        raise SelectionPreparationError(
            f"at least {gate['minimum_works']} distinct works are required"
        )
    if len(sources) > target_chunks:
        raise SelectionPreparationError("target_chunks must allocate at least one chunk per work")

    generation_id = _generation_id()
    output_root = output_root.expanduser().resolve()
    staging_root = output_root.parent / "source-staging" / f".p-{uuid.uuid4().hex}"
    sources_root = staging_root / "sources"
    works: list[dict[str, str]] = []
    try:
        filesystem_path(sources_root).mkdir(parents=True)
        for index, source in enumerate(sources, start=1):
            source_path = source.path.expanduser().resolve()
            if not filesystem_path(source_path).is_file():
                raise SelectionPreparationError(f"source file does not exist: {source_path}")
            suffix = source_path.suffix.lower()
            if suffix not in ALLOWED_SELECTION_SUFFIXES:
                raise SelectionPreparationError(
                    f"MF-0 model selection only accepts TXT, Markdown or EPUB: {source_path.name}"
                )
            raw = filesystem_path(source_path).read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            canonical = _canonical_selection_source(raw, source_path)
            relative_path = f"sources/{index:03d}-{digest[:12]}{canonical.suffix}"
            filesystem_path(staging_root / relative_path).write_bytes(canonical.content)
            works.append(
                {
                    "work_id": f"work-{digest[:16]}",
                    "title": source.title.strip() or source_path.stem,
                    "author": source.author.strip(),
                    "path": relative_path,
                    "encoding": canonical.encoding,
                    "source_provenance": canonical.provenance,
                }
            )

        spec_path = staging_root / "source-set.json"
        filesystem_path(spec_path).write_bytes(
            canonical_json(
                {
                    "schema": "model-factory-mf0-source-set/v1",
                    "generation_id": generation_id,
                    "works": works,
                }
            )
            + b"\n"
        )
        manifest_path = prepare_selection_generation(
            source_root=staging_root,
            spec_path=spec_path,
            output_root=output_root,
            target_chunks=target_chunks,
        )
        validation = validate_selection_generation(manifest_path)
        return {
            **validation,
            "contract_status": "current",
            "manifest_path": str(manifest_path),
        }
    except OSError as error:
        raise SelectionPreparationError(
            f"cannot prepare model-selection generation: {error}"
        ) from error
    finally:
        shutil.rmtree(filesystem_path(staging_root), ignore_errors=True)


def list_selection_generations(output_root: Path) -> list[dict[str, Any]]:
    output_root = output_root.expanduser().resolve()
    if not filesystem_path(output_root).is_dir():
        return []
    summaries: list[dict[str, Any]] = []
    current_elected = False
    for manifest_path in sorted(filesystem_path(output_root).glob("*/manifest.json"), reverse=True):
        try:
            validation = validate_selection_generation(manifest_path)
            payload = json.loads(filesystem_path(manifest_path).read_bytes().decode("utf-8"))
        except (
            OSError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            SelectionPreparationError,
        ):
            continue
        if payload.get("schema") not in SUPPORTED_GENERATION_SCHEMAS:
            continue
        if manifest_path.parent.name != validation["generation_id"]:
            continue
        contract_status = "superseded"
        if not current_elected and _matches_current_contracts(payload):
            contract_status = "current"
            current_elected = True
        summaries.append(
            {
                "generation_id": validation["generation_id"],
                "state": validation["state"],
                "partition": validation["partition"],
                "training_eligibility": validation["training_eligibility"],
                "work_count": validation["work_count"],
                "chunk_count": validation["chunk_count"],
                "root_sha256": validation["root_sha256"],
                "contract_status": contract_status,
                "manifest_path": str(manifest_path),
            }
        )
    return summaries
