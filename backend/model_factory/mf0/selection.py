from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from model_factory.mf0.contracts import (
    CONFIG_DIR,
    PROMPT_PATH,
    RESPONSE_SCHEMA_PATH,
    STRUCTURE_POLICY_PATH,
    load_model_lock,
    load_selection_gate,
    load_structure_policy,
    sha256_file,
)
from model_factory.mf0.novel_structure import (
    ChapterSpan,
    NovelStructureError,
    chapter_chunk_spans,
    detect_chapters,
)


SOURCE_SCHEMA = "model-factory-mf0-source-set/v1"
LEGACY_GENERATION_SCHEMA = "model-factory-mf0-selection-generation/v1"
GENERATION_SCHEMA = "model-factory-mf0-selection-generation/v2"
SUPPORTED_GENERATION_SCHEMAS = {LEGACY_GENERATION_SCHEMA, GENERATION_SCHEMA}
SUPPORTED_SUFFIXES = {".txt", ".md", ".markdown"}
SUPPORTED_ENCODINGS = {"utf-8", "utf-8-sig", "gb18030"}
GENERATION_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{2,79}$")
BOUNDARIES = frozenset("\n。！？!?；;")


class SelectionPreparationError(RuntimeError):
    """Raised when a model-selection generation cannot be safely frozen."""


@dataclass(frozen=True)
class Work:
    work_id: str
    title: str
    author: str
    relative_path: str
    encoding: str
    source_path: Path
    raw: bytes
    text: str
    decoded_sha256: str
    identity_sha256: str


def filesystem_path(path: Path) -> Path:
    """Use a Windows extended-length path without leaking its prefix into manifests."""
    resolved = path.expanduser().resolve()
    if os.name != "nt":
        return resolved
    value = str(resolved)
    if value.startswith("\\\\?\\"):
        return resolved
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _ensure_jcs_subset(value: Any) -> None:
    if value is None or isinstance(value, (bool, int, str)):
        return
    if isinstance(value, float):
        raise SelectionPreparationError("floating-point values are not allowed in frozen manifests")
    if isinstance(value, list):
        for item in value:
            _ensure_jcs_subset(item)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or not key.isascii():
                raise SelectionPreparationError("frozen manifest keys must be ASCII strings")
            _ensure_jcs_subset(item)
        return
    raise SelectionPreparationError(f"unsupported frozen manifest value: {type(value).__name__}")


def canonical_json(value: Any) -> bytes:
    """Encode the integer/ASCII-key subset used here identically to RFC 8785 JCS."""

    _ensure_jcs_subset(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def _resolve_relative_file(root: Path, relative_path: str) -> Path:
    supplied = Path(relative_path)
    if supplied.is_absolute() or ".." in supplied.parts:
        raise SelectionPreparationError(
            f"source path must be relative and contain no '..': {relative_path}"
        )
    resolved_root = root.resolve()
    resolved = (resolved_root / supplied).resolve()
    if resolved != resolved_root and resolved_root not in resolved.parents:
        raise SelectionPreparationError(f"source path escapes source root: {relative_path}")
    if not filesystem_path(resolved).is_file():
        raise SelectionPreparationError(f"source file does not exist: {relative_path}")
    if resolved.suffix.lower() not in SUPPORTED_SUFFIXES:
        raise SelectionPreparationError(
            f"MF-0 selection accepts only TXT/Markdown: {relative_path}"
        )
    return resolved


def _decode(raw: bytes, encoding: str, relative_path: str) -> str:
    if encoding not in SUPPORTED_ENCODINGS:
        raise SelectionPreparationError(f"unsupported encoding for {relative_path}: {encoding}")
    try:
        text = raw.decode(encoding)
    except UnicodeDecodeError as error:
        raise SelectionPreparationError(
            f"cannot decode {relative_path} as {encoding}: {error}"
        ) from error
    if "\x00" in text:
        raise SelectionPreparationError(
            f"source contains NUL and is not plain text: {relative_path}"
        )
    return text


def _chinese_character_count(text: str) -> int:
    return sum(
        1
        for char in text
        if "\u3400" <= char <= "\u4dbf"
        or "\u4e00" <= char <= "\u9fff"
        or "\uf900" <= char <= "\ufaff"
    )


def _cjk_extension_a_count(text: str) -> int:
    return sum("\u3400" <= char <= "\u4dbf" for char in text)


def _identity_text(text: str) -> str:
    without_bom = text.removeprefix("\ufeff")
    normalized = unicodedata.normalize("NFC", without_bom)
    return "".join(normalized.split())


def load_source_set(source_root: Path, spec_path: Path) -> tuple[str, list[Work]]:
    try:
        payload = json.loads(filesystem_path(spec_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SelectionPreparationError(f"cannot read source-set spec: {error}") from error
    if payload.get("schema") != SOURCE_SCHEMA:
        raise SelectionPreparationError("unsupported source-set schema")
    generation_id = payload.get("generation_id")
    if not isinstance(generation_id, str) or not GENERATION_ID_PATTERN.fullmatch(generation_id):
        raise SelectionPreparationError("generation_id must be a stable lowercase identifier")
    entries = payload.get("works")
    if not isinstance(entries, list):
        raise SelectionPreparationError("works must be an array")
    gate = load_selection_gate()
    source_quality = load_structure_policy()["source_quality"]
    if len(entries) < gate["minimum_works"]:
        raise SelectionPreparationError(f"at least {gate['minimum_works']} works are required")

    works: list[Work] = []
    seen_ids: set[str] = set()
    seen_raw_hashes: set[str] = set()
    seen_decoded_hashes: set[str] = set()
    seen_identity_hashes: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise SelectionPreparationError("each work must be an object")
        work_id = entry.get("work_id")
        title = entry.get("title")
        author = entry.get("author", "")
        relative_path = entry.get("path")
        encoding = entry.get("encoding", "utf-8")
        if not all(
            isinstance(value, str) for value in (work_id, title, author, relative_path, encoding)
        ):
            raise SelectionPreparationError("work_id/title/author/path/encoding must be strings")
        if not work_id or work_id in seen_ids:
            raise SelectionPreparationError(f"duplicate or empty work_id: {work_id}")
        source_path = _resolve_relative_file(source_root, relative_path)
        raw = filesystem_path(source_path).read_bytes()
        raw_hash = _sha256_bytes(raw)
        if raw_hash in seen_raw_hashes:
            raise SelectionPreparationError(f"duplicate source bytes across works: {relative_path}")
        text = _decode(raw, encoding, relative_path)
        decoded_sha256 = _sha256_bytes(text.encode("utf-8"))
        identity_sha256 = _sha256_bytes(_identity_text(text).encode("utf-8"))
        if decoded_sha256 in seen_decoded_hashes:
            raise SelectionPreparationError(
                f"duplicate decoded source across works: {relative_path}"
            )
        if identity_sha256 in seen_identity_hashes:
            raise SelectionPreparationError(
                f"duplicate normalized source identity across works: {relative_path}"
            )
        non_space = sum(1 for char in text if not char.isspace())
        chinese = _chinese_character_count(text)
        if non_space < 10000 or chinese < 5000 or chinese * 4 < non_space:
            raise SelectionPreparationError(
                f"source is too short or not predominantly a Chinese novel: {relative_path}"
            )
        extension_a = _cjk_extension_a_count(text)
        if (
            extension_a >= source_quality["minimum_extension_a_count_for_ratio_check"]
            and extension_a
            > chinese * source_quality["maximum_extension_a_share_of_chinese"]
        ):
            raise SelectionPreparationError(
                "source has a suspicious CJK Extension-A ratio and may be mojibake: "
                f"{relative_path}"
            )
        works.append(
            Work(
                work_id,
                title,
                author,
                relative_path,
                encoding,
                source_path,
                raw,
                text,
                decoded_sha256,
                identity_sha256,
            )
        )
        seen_ids.add(work_id)
        seen_raw_hashes.add(raw_hash)
        seen_decoded_hashes.add(decoded_sha256)
        seen_identity_hashes.add(identity_sha256)
    return generation_id, works


def _trimmed_span(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def candidate_spans(
    text: str, *, target_chars: int = 2400, minimum_chars: int = 1200, maximum_chars: int = 3600
) -> list[tuple[int, int]]:
    if not (0 < minimum_chars <= target_chars <= maximum_chars):
        raise ValueError("invalid chunk size policy")
    spans: list[tuple[int, int]] = []
    cursor = 0
    length = len(text)
    while cursor < length:
        while cursor < length and text[cursor].isspace():
            cursor += 1
        if cursor >= length:
            break
        remaining = length - cursor
        if remaining <= maximum_chars:
            start, end = _trimmed_span(text, cursor, length)
            if end - start >= minimum_chars:
                spans.append((start, end))
            break

        lower = min(length, cursor + minimum_chars)
        desired = min(length, cursor + target_chars)
        upper = min(length, cursor + maximum_chars)
        end = next((index + 1 for index in range(desired, upper) if text[index] in BOUNDARIES), 0)
        if not end:
            end = next(
                (
                    index + 1
                    for index in range(desired - 1, lower - 1, -1)
                    if text[index] in BOUNDARIES
                ),
                upper,
            )
        start, trimmed_end = _trimmed_span(text, cursor, end)
        if trimmed_end - start >= minimum_chars:
            spans.append((start, trimmed_end))
        cursor = max(end, cursor + 1)
    return spans


def structured_candidate_spans(
    work: Work,
) -> tuple[str, list[ChapterSpan], list[tuple[int, int, ChapterSpan]]]:
    """Return chapter-local, paragraph-bounded source slices or fail closed."""

    algorithm_id = load_structure_policy()["algorithm_id"]
    try:
        detector, chapters = detect_chapters(
            work.text,
            work.work_id,
            algorithm_id=algorithm_id,
        )
    except NovelStructureError as error:
        raise SelectionPreparationError(str(error)) from error
    candidates = [
        (chunk.start_cp, chunk.end_cp, chapter)
        for chapter in chapters
        for chunk in chapter_chunk_spans(work.text, chapter, algorithm_id=algorithm_id)
    ]
    if not candidates:
        raise SelectionPreparationError(f"work has no usable chapter-local chunks: {work.work_id}")
    return detector, chapters, candidates


def _even_indices(candidate_count: int, requested: int) -> list[int]:
    if candidate_count < requested:
        raise SelectionPreparationError(
            f"work has only {candidate_count} usable chunks but needs {requested}"
        )
    if requested == 1:
        return [candidate_count // 2]
    return [round(index * (candidate_count - 1) / (requested - 1)) for index in range(requested)]


def _allocations(work_count: int, target_chunks: int) -> list[int]:
    base, remainder = divmod(target_chunks, work_count)
    return [base + (1 if index < remainder else 0) for index in range(work_count)]


def paragraph_segments(text: str, work_id: str, start_cp: int, end_cp: int) -> list[dict[str, Any]]:
    paragraphs: list[dict[str, Any]] = []
    cursor = start_cp
    for line in text[start_cp:end_cp].splitlines(keepends=True):
        line_end = cursor + len(line)
        paragraph_start, paragraph_end = _trimmed_span(text, cursor, line_end)
        if paragraph_start < paragraph_end:
            quote = text[paragraph_start:paragraph_end]
            quote_sha256 = _sha256_bytes(quote.encode("utf-8"))
            paragraph_id = hashlib.sha256(
                f"{work_id}\0{paragraph_start}\0{paragraph_end}\0{quote_sha256}".encode("utf-8")
            ).hexdigest()[:32]
            paragraphs.append(
                {
                    "paragraph_id": paragraph_id,
                    "start_cp": paragraph_start,
                    "end_cp": paragraph_end,
                    "quote_sha256": quote_sha256,
                    "text": quote,
                }
            )
        cursor = line_end
    if cursor < end_cp:
        paragraph_start, paragraph_end = _trimmed_span(text, cursor, end_cp)
        if paragraph_start < paragraph_end:
            quote = text[paragraph_start:paragraph_end]
            quote_sha256 = _sha256_bytes(quote.encode("utf-8"))
            paragraph_id = hashlib.sha256(
                f"{work_id}\0{paragraph_start}\0{paragraph_end}\0{quote_sha256}".encode("utf-8")
            ).hexdigest()[:32]
            paragraphs.append(
                {
                    "paragraph_id": paragraph_id,
                    "start_cp": paragraph_start,
                    "end_cp": paragraph_end,
                    "quote_sha256": quote_sha256,
                    "text": quote,
                }
            )
    if not paragraphs:
        raise SelectionPreparationError(f"chunk contains no non-empty paragraphs: {work_id}")
    return paragraphs


def _copy_asset(path: Path, content: bytes) -> dict[str, Any]:
    digest = _sha256_bytes(content)
    destination = filesystem_path(path / digest)
    if not destination.exists():
        destination.write_bytes(content)
    return {"relpath": f"assets/{digest}", "sha256": digest, "size": len(content)}


def prepare_selection_generation(
    *, source_root: Path, spec_path: Path, output_root: Path, target_chunks: int = 200
) -> Path:
    gate = load_selection_gate()
    if not gate["minimum_chunks"] <= target_chunks <= gate["maximum_chunks"]:
        raise SelectionPreparationError(
            f"target_chunks must be within {gate['minimum_chunks']}..{gate['maximum_chunks']}"
        )
    generation_id, works = load_source_set(source_root, spec_path)
    final_dir = output_root.resolve() / generation_id
    if filesystem_path(final_dir).exists():
        raise SelectionPreparationError(
            f"generation already exists and cannot be replaced: {final_dir}"
        )
    filesystem_path(output_root).mkdir(parents=True, exist_ok=True)
    partial_dir = output_root.resolve() / f".p-{uuid.uuid4().hex[:8]}"
    filesystem_path(partial_dir).mkdir()
    try:
        assets_dir = partial_dir / "assets"
        chunks_dir = partial_dir / "chunks"
        inputs_dir = partial_dir / "inputs"
        contracts_dir = partial_dir / "contracts"
        filesystem_path(assets_dir).mkdir()
        filesystem_path(chunks_dir).mkdir()
        filesystem_path(inputs_dir).mkdir()
        filesystem_path(contracts_dir).mkdir()
        allocations = _allocations(len(works), target_chunks)
        manifest_works: list[dict[str, Any]] = []
        manifest_chunks: list[dict[str, Any]] = []
        member_hashes: list[dict[str, str]] = []
        paragraph_count = 0

        for work, requested in zip(works, allocations, strict=True):
            raw_asset = _copy_asset(assets_dir, work.raw)
            decoded_bytes = work.text.encode("utf-8")
            decoded_asset = _copy_asset(assets_dir, decoded_bytes)
            detector, chapters, candidates = structured_candidate_spans(work)
            selected_indices = _even_indices(len(candidates), requested)
            work_chunks: list[str] = []
            for ordinal, candidate_index in enumerate(selected_indices):
                start_cp, end_cp, chapter = candidates[candidate_index]
                quote = work.text[start_cp:end_cp]
                quote_bytes = quote.encode("utf-8")
                quote_sha = _sha256_bytes(quote_bytes)
                chunk_id = hashlib.sha256(
                    f"{work.work_id}\0{start_cp}\0{end_cp}\0{quote_sha}".encode("utf-8")
                ).hexdigest()[:32]
                chunk_relpath = f"chunks/{chunk_id}.txt"
                filesystem_path(partial_dir / chunk_relpath).write_bytes(quote_bytes)
                member_hashes.append({"relpath": chunk_relpath, "sha256": quote_sha})
                paragraphs = paragraph_segments(work.text, work.work_id, start_cp, end_cp)
                paragraph_count += len(paragraphs)
                input_payload = {
                    "schema": "model-factory-mf0-model-input/v1",
                    "language": "zh-CN",
                    "capability": "book_atom_extraction",
                    "work_id": work.work_id,
                    "chunk_id": chunk_id,
                    "coordinate_space": "decoded_source_unicode_codepoint_v1",
                    "chapter": {
                        "chapter_id": chapter.chapter_id,
                        "ordinal": chapter.ordinal,
                        "sequence": chapter.sequence,
                        "title": chapter.title,
                        "heading_start_cp": chapter.heading_start_cp,
                        "heading_end_cp": chapter.heading_end_cp,
                        "body_start_cp": chapter.body_start_cp,
                        "body_end_cp": chapter.body_end_cp,
                        "detector": chapter.detector,
                    },
                    "paragraphs": paragraphs,
                }
                input_bytes = canonical_json(input_payload) + b"\n"
                input_sha256 = _sha256_bytes(input_bytes)
                input_relpath = f"inputs/{chunk_id}.json"
                filesystem_path(partial_dir / input_relpath).write_bytes(input_bytes)
                member_hashes.append({"relpath": input_relpath, "sha256": input_sha256})
                manifest_chunks.append(
                    {
                        "chunk_id": chunk_id,
                        "work_id": work.work_id,
                        "ordinal": ordinal,
                        "start_cp": start_cp,
                        "end_cp": end_cp,
                        "quote_sha256": quote_sha,
                        "relpath": chunk_relpath,
                        "input_relpath": input_relpath,
                        "input_sha256": input_sha256,
                        "paragraph_ids": [item["paragraph_id"] for item in paragraphs],
                        "chapter_id": chapter.chapter_id,
                        "chapter_ordinal": chapter.ordinal,
                        "chapter_sequence": chapter.sequence,
                        "chapter_title": chapter.title,
                        "chapter_heading_start_cp": chapter.heading_start_cp,
                        "chapter_heading_end_cp": chapter.heading_end_cp,
                        "chapter_body_start_cp": chapter.body_start_cp,
                        "chapter_body_end_cp": chapter.body_end_cp,
                        "chapter_detector": chapter.detector,
                        "partition": "model_selection",
                        "training_eligibility": "never",
                    }
                )
                work_chunks.append(chunk_id)
            for asset in (raw_asset, decoded_asset):
                member_hashes.append({"relpath": asset["relpath"], "sha256": asset["sha256"]})
            manifest_works.append(
                {
                    "work_id": work.work_id,
                    "title": work.title,
                    "author": work.author,
                    "input_relpath": work.relative_path.replace("\\", "/"),
                    "input_encoding": work.encoding,
                    "raw_asset": raw_asset,
                    "decoded_utf8_asset": decoded_asset,
                    "decoded_sha256": work.decoded_sha256,
                    "identity_sha256": work.identity_sha256,
                    "decoded_codepoints": len(work.text),
                    "structure_detector": detector,
                    "chapter_count": len(chapters),
                    "chunk_ids": work_chunks,
                    "partition": "model_selection",
                    "training_eligibility": "never",
                }
            )

        model_lock = load_model_lock()
        frozen_contracts = {
            "model_lock": CONFIG_DIR / "model-candidates.lock.json",
            "selection_gate": CONFIG_DIR / "model-selection-gate.v1.json",
            "response_schema": RESPONSE_SCHEMA_PATH,
            "prompt": PROMPT_PATH,
            "structure_policy": STRUCTURE_POLICY_PATH,
            "source_set": spec_path,
        }
        contract_members: dict[str, dict[str, str]] = {}
        for name, source in frozen_contracts.items():
            suffix = source.suffix or ".bin"
            relpath = f"contracts/{name}{suffix}"
            content = filesystem_path(source).read_bytes()
            filesystem_path(partial_dir / relpath).write_bytes(content)
            digest = _sha256_bytes(content)
            member_hashes.append({"relpath": relpath, "sha256": digest})
            contract_members[name] = {"relpath": relpath, "sha256": digest}
        manifest_without_root: dict[str, Any] = {
            "schema": GENERATION_SCHEMA,
            "generation_id": generation_id,
            "state": "frozen",
            "language": "zh-CN",
            "capability": "book_atom_extraction",
            "partition": "model_selection",
            "training_eligibility": "never",
            "forbidden_uses": ["train", "validation", "evaluation_test", "few_shot"],
            "work_count": len(works),
            "chunk_count": len(manifest_chunks),
            "paragraph_count": paragraph_count,
            "chunk_policy": {"target_chars": 2400, "minimum_chars": 1200, "maximum_chars": 3600},
            "structure_policy_sha256": sha256_file(STRUCTURE_POLICY_PATH),
            "coordinate_contract": {
                "paragraph_id": "sha256(work_id,NUL,start_cp,NUL,end_cp,NUL,quote_sha256)[:32]",
                "offset_space": "Unicode code-point offset in decoded UTF-8 canonical source",
                "model_quote_scope": "one input paragraph only",
                "paragraph_id_hint": "non-authoritative model hint",
                "binder": "exact unique search across every declared input paragraph",
            },
            "model_lock_sha256": sha256_file(CONFIG_DIR / "model-candidates.lock.json"),
            "selection_gate_sha256": sha256_file(CONFIG_DIR / "model-selection-gate.v1.json"),
            "response_schema_sha256": sha256_file(RESPONSE_SCHEMA_PATH),
            "prompt_sha256": sha256_file(PROMPT_PATH),
            "candidate_ids": [item["id"] for item in model_lock["candidates"]],
            "contracts": contract_members,
            "works": manifest_works,
            "chunks": manifest_chunks,
            "members": sorted(
                {item["relpath"]: item for item in member_hashes}.values(),
                key=lambda item: item["relpath"],
            ),
            "root_algorithm": "sha256(jcs(manifest_without_root_sha256))",
        }
        root_sha256 = _sha256_bytes(canonical_json(manifest_without_root))
        manifest = {**manifest_without_root, "root_sha256": root_sha256}
        manifest_path = partial_dir / "manifest.json"
        filesystem_path(manifest_path).write_bytes(canonical_json(manifest) + b"\n")
        validate_selection_generation(manifest_path)
        filesystem_path(partial_dir).rename(filesystem_path(final_dir))
    except BaseException:
        shutil.rmtree(filesystem_path(partial_dir), ignore_errors=True)
        raise
    return final_dir / "manifest.json"


def _safe_member_path(generation_dir: Path, relpath: str) -> Path:
    supplied = Path(relpath)
    if supplied.is_absolute() or ".." in supplied.parts or supplied.as_posix() != relpath:
        raise SelectionPreparationError(f"invalid generation member path: {relpath}")
    resolved = (generation_dir / supplied).resolve()
    if generation_dir.resolve() not in resolved.parents:
        raise SelectionPreparationError(f"generation member escapes root: {relpath}")
    return filesystem_path(resolved)


def validate_selection_generation(manifest_path: Path) -> dict[str, Any]:
    manifest_path = manifest_path.expanduser().resolve()
    try:
        manifest = json.loads(filesystem_path(manifest_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SelectionPreparationError(f"cannot read selection manifest: {error}") from error
    generation_schema = manifest.get("schema")
    if generation_schema not in SUPPORTED_GENERATION_SCHEMAS or manifest.get("state") != "frozen":
        raise SelectionPreparationError("selection generation is not a supported frozen manifest")
    legacy_generation = generation_schema == LEGACY_GENERATION_SCHEMA
    if manifest.get("language") != "zh-CN" or manifest.get("capability") != "book_atom_extraction":
        raise SelectionPreparationError("selection generation scope mismatch")
    if manifest.get("partition") != "model_selection":
        raise SelectionPreparationError("selection generation has the wrong partition")
    if manifest.get("training_eligibility") != "never":
        raise SelectionPreparationError("selection generation is not permanently never-train")
    expected_forbidden_uses = ["train", "validation", "evaluation_test", "few_shot"]
    if manifest.get("forbidden_uses") != expected_forbidden_uses:
        raise SelectionPreparationError("selection generation forbidden uses are incomplete")
    expected_root = manifest.get("root_sha256")
    without_root = {key: value for key, value in manifest.items() if key != "root_sha256"}
    if expected_root != _sha256_bytes(canonical_json(without_root)):
        raise SelectionPreparationError("selection generation root hash mismatch")

    generation_dir = manifest_path.resolve().parent
    members = manifest.get("members")
    if not isinstance(members, list):
        raise SelectionPreparationError("selection generation members must be an array")
    member_map: dict[str, str] = {}
    for member in members:
        if not isinstance(member, dict):
            raise SelectionPreparationError("selection generation member must be an object")
        relpath = member.get("relpath")
        digest = member.get("sha256")
        if not isinstance(relpath, str) or not isinstance(digest, str) or len(digest) != 64:
            raise SelectionPreparationError("selection generation member is malformed")
        if relpath in member_map:
            raise SelectionPreparationError(f"duplicate generation member: {relpath}")
        path = _safe_member_path(generation_dir, relpath)
        if not path.is_file() or sha256_file(path) != digest:
            raise SelectionPreparationError(f"generation member hash mismatch: {relpath}")
        member_map[relpath] = digest

    io_generation_dir = filesystem_path(generation_dir)
    actual_files = {
        path.relative_to(io_generation_dir).as_posix()
        for path in io_generation_dir.rglob("*")
        if path.is_file() and path.relative_to(io_generation_dir).as_posix() != "manifest.json"
    }
    if actual_files != set(member_map):
        raise SelectionPreparationError("generation contains unlisted or missing member files")

    contracts = manifest.get("contracts")
    if not isinstance(contracts, dict):
        raise SelectionPreparationError("frozen contracts are missing")
    for contract in contracts.values():
        if not isinstance(contract, dict):
            raise SelectionPreparationError("frozen contract entry is malformed")
        relpath = contract.get("relpath")
        digest = contract.get("sha256")
        if member_map.get(relpath) != digest:
            raise SelectionPreparationError(f"frozen contract is not a bound member: {relpath}")
    contract_hash_fields = {
        "model_lock": "model_lock_sha256",
        "selection_gate": "selection_gate_sha256",
        "response_schema": "response_schema_sha256",
        "prompt": "prompt_sha256",
    }
    if not legacy_generation:
        contract_hash_fields["structure_policy"] = "structure_policy_sha256"
    for name, field in contract_hash_fields.items():
        contract = contracts.get(name)
        if not isinstance(contract, dict) or manifest.get(field) != contract.get("sha256"):
            raise SelectionPreparationError(f"frozen contract hash mismatch: {name}")

    works = manifest.get("works")
    chunks = manifest.get("chunks")
    if not isinstance(works, list) or len(works) != manifest.get("work_count"):
        raise SelectionPreparationError("work count mismatch")
    if not isinstance(chunks, list) or len(chunks) != manifest.get("chunk_count"):
        raise SelectionPreparationError("chunk count mismatch")
    gate_contract = contracts.get("selection_gate")
    if not isinstance(gate_contract, dict) or not isinstance(gate_contract.get("relpath"), str):
        raise SelectionPreparationError("frozen selection gate is missing")
    gate_path = _safe_member_path(generation_dir, gate_contract["relpath"])
    gate = json.loads(gate_path.read_text(encoding="utf-8"))
    if gate.get("partition") != "model_selection" or gate.get("training_eligibility") != "never":
        raise SelectionPreparationError("frozen selection gate does not enforce never-train")
    if not gate["minimum_works"] <= len(works):
        raise SelectionPreparationError("generation has fewer works than its frozen gate")
    if not gate["minimum_chunks"] <= len(chunks) <= gate["maximum_chunks"]:
        raise SelectionPreparationError("generation chunk count is outside its frozen gate")

    work_map: dict[str, tuple[str, dict[str, Any]]] = {}
    work_chapters: dict[str, tuple[str, list[ChapterSpan]]] = {}
    decoded_hashes: set[str] = set()
    identity_hashes: set[str] = set()
    for work in works:
        work_id = work.get("work_id")
        decoded = work.get("decoded_utf8_asset") or {}
        if not isinstance(work_id, str) or not isinstance(decoded, dict) or work_id in work_map:
            raise SelectionPreparationError("work entry is malformed or duplicated")
        if (
            work.get("partition") != "model_selection"
            or work.get("training_eligibility") != "never"
        ):
            raise SelectionPreparationError(f"work is not model-selection never-train: {work_id}")
        decoded_relpath = decoded.get("relpath")
        if not isinstance(decoded_relpath, str):
            raise SelectionPreparationError(f"decoded asset path is malformed: {work_id}")
        if member_map.get(decoded_relpath) != decoded.get("sha256"):
            raise SelectionPreparationError(f"decoded asset is not a bound member: {work_id}")
        # Path.read_text() enables universal-newline translation on Windows.
        # Frozen offsets and hashes are defined over the exact decoded source,
        # so CRLF must remain two Unicode code points when it was present in
        # the original bytes.
        decoded_text = _safe_member_path(generation_dir, decoded_relpath).read_bytes().decode(
            "utf-8"
        )
        raw = work.get("raw_asset") or {}
        if not isinstance(raw, dict) or not isinstance(raw.get("relpath"), str):
            raise SelectionPreparationError(f"raw asset path is malformed: {work_id}")
        raw_relpath = raw["relpath"]
        if member_map.get(raw_relpath) != raw.get("sha256"):
            raise SelectionPreparationError(f"raw asset is not a bound member: {work_id}")
        raw_bytes = _safe_member_path(generation_dir, raw_relpath).read_bytes()
        try:
            redecode = raw_bytes.decode(work.get("input_encoding"))
        except (LookupError, UnicodeDecodeError, TypeError) as error:
            raise SelectionPreparationError(f"raw asset cannot be decoded: {work_id}") from error
        if redecode != decoded_text:
            raise SelectionPreparationError(f"raw-to-decoded mapping mismatch: {work_id}")
        decoded_sha256 = _sha256_bytes(decoded_text.encode("utf-8"))
        identity_sha256 = _sha256_bytes(_identity_text(decoded_text).encode("utf-8"))
        if work.get("decoded_sha256") != decoded_sha256 or decoded.get("sha256") != decoded_sha256:
            raise SelectionPreparationError(f"decoded source hash mismatch: {work_id}")
        if work.get("identity_sha256") != identity_sha256:
            raise SelectionPreparationError(f"source identity hash mismatch: {work_id}")
        if decoded_sha256 in decoded_hashes or identity_sha256 in identity_hashes:
            raise SelectionPreparationError(f"duplicate decoded source identity: {work_id}")
        decoded_hashes.add(decoded_sha256)
        identity_hashes.add(identity_sha256)
        work_map[work_id] = (decoded_text, work)
        if not legacy_generation:
            structure_contract = contracts.get("structure_policy")
            structure_relpath = (
                structure_contract.get("relpath")
                if isinstance(structure_contract, dict)
                else None
            )
            try:
                frozen_structure = json.loads(
                    filesystem_path(manifest_path.parent / structure_relpath).read_text(
                        encoding="utf-8"
                    )
                )
            except (TypeError, OSError, json.JSONDecodeError) as error:
                raise SelectionPreparationError(
                    f"cannot read frozen structure policy: {error}"
                ) from error
            algorithm_id = frozen_structure.get("algorithm_id")
            if not isinstance(algorithm_id, str):
                raise SelectionPreparationError("frozen structure algorithm is missing")
            try:
                detector, chapters = detect_chapters(
                    decoded_text,
                    work_id,
                    algorithm_id=algorithm_id,
                )
            except NovelStructureError as error:
                raise SelectionPreparationError(str(error)) from error
            if (
                work.get("structure_detector") != detector
                or work.get("chapter_count") != len(chapters)
            ):
                raise SelectionPreparationError(f"work structure provenance mismatch: {work_id}")
            work_chapters[work_id] = (detector, chapters)

    seen_chunks: set[str] = set()
    seen_paragraphs: set[str] = set()
    valid_chapter_chunks: dict[tuple[str, int], set[tuple[int, int]]] = {}
    chunks_by_work: dict[str, list[str]] = {work_id: [] for work_id in work_map}
    for chunk in chunks:
        chunk_id = chunk.get("chunk_id")
        work_id = chunk.get("work_id")
        relpath = chunk.get("relpath")
        if not isinstance(chunk_id, str) or chunk_id in seen_chunks or work_id not in work_map:
            raise SelectionPreparationError("chunk id is duplicated or references an unknown work")
        if (
            chunk.get("partition") != "model_selection"
            or chunk.get("training_eligibility") != "never"
        ):
            raise SelectionPreparationError(f"chunk is not model-selection never-train: {chunk_id}")
        if member_map.get(relpath) != chunk.get("quote_sha256"):
            raise SelectionPreparationError(f"chunk file is not a bound member: {chunk_id}")
        input_relpath = chunk.get("input_relpath")
        if not isinstance(input_relpath, str) or member_map.get(input_relpath) != chunk.get(
            "input_sha256"
        ):
            raise SelectionPreparationError(f"chunk input is not a bound member: {chunk_id}")
        source = work_map[work_id][0]
        start_cp = chunk.get("start_cp")
        end_cp = chunk.get("end_cp")
        if not isinstance(start_cp, int) or not isinstance(end_cp, int):
            raise SelectionPreparationError(f"chunk offsets are not integers: {chunk_id}")
        quote = _safe_member_path(generation_dir, relpath).read_bytes().decode("utf-8")
        if not 0 <= start_cp < end_cp <= len(source) or source[start_cp:end_cp] != quote:
            raise SelectionPreparationError(f"chunk is not an exact source slice: {chunk_id}")
        try:
            input_payload = json.loads(
                _safe_member_path(generation_dir, input_relpath).read_text(encoding="utf-8")
            )
        except json.JSONDecodeError as error:
            raise SelectionPreparationError(f"chunk input JSON is invalid: {chunk_id}") from error
        if (
            input_payload.get("schema") != "model-factory-mf0-model-input/v1"
            or input_payload.get("language") != "zh-CN"
            or input_payload.get("capability") != "book_atom_extraction"
            or input_payload.get("work_id") != work_id
            or input_payload.get("chunk_id") != chunk_id
            or input_payload.get("coordinate_space") != "decoded_source_unicode_codepoint_v1"
        ):
            raise SelectionPreparationError(f"chunk input scope mismatch: {chunk_id}")
        if not legacy_generation:
            chapter_payload = input_payload.get("chapter")
            if not isinstance(chapter_payload, dict):
                raise SelectionPreparationError(f"chunk chapter provenance is missing: {chunk_id}")
            detector, chapters = work_chapters[work_id]
            chapter_ordinal = chunk.get("chapter_ordinal")
            if not isinstance(chapter_ordinal, int) or not 0 <= chapter_ordinal < len(chapters):
                raise SelectionPreparationError(f"chunk chapter ordinal is invalid: {chunk_id}")
            chapter = chapters[chapter_ordinal]
            expected_chapter = {
                "chapter_id": chapter.chapter_id,
                "ordinal": chapter.ordinal,
                "sequence": chapter.sequence,
                "title": chapter.title,
                "heading_start_cp": chapter.heading_start_cp,
                "heading_end_cp": chapter.heading_end_cp,
                "body_start_cp": chapter.body_start_cp,
                "body_end_cp": chapter.body_end_cp,
                "detector": chapter.detector,
            }
            if chapter_payload != expected_chapter:
                raise SelectionPreparationError(f"chunk chapter provenance mismatch: {chunk_id}")
            chapter_fields = {
                "chapter_id": chapter.chapter_id,
                "chapter_ordinal": chapter.ordinal,
                "chapter_sequence": chapter.sequence,
                "chapter_title": chapter.title,
                "chapter_heading_start_cp": chapter.heading_start_cp,
                "chapter_heading_end_cp": chapter.heading_end_cp,
                "chapter_body_start_cp": chapter.body_start_cp,
                "chapter_body_end_cp": chapter.body_end_cp,
                "chapter_detector": detector,
            }
            if any(chunk.get(field) != value for field, value in chapter_fields.items()):
                raise SelectionPreparationError(f"chunk chapter manifest mismatch: {chunk_id}")
            if not chapter.body_start_cp <= start_cp < end_cp <= chapter.body_end_cp:
                raise SelectionPreparationError(f"chunk crosses its chapter boundary: {chunk_id}")
            cache_key = (work_id, chapter_ordinal)
            valid_spans = valid_chapter_chunks.setdefault(
                cache_key,
                {
                    (item.start_cp, item.end_cp)
                    for item in chapter_chunk_spans(
                        source,
                        chapter,
                        algorithm_id=algorithm_id,
                    )
                },
            )
            if (start_cp, end_cp) not in valid_spans:
                raise SelectionPreparationError(
                    f"chunk is not a deterministic chapter-local span: {chunk_id}"
                )
        paragraphs = input_payload.get("paragraphs")
        if not isinstance(paragraphs, list) or not paragraphs:
            raise SelectionPreparationError(f"chunk paragraphs are missing: {chunk_id}")
        expected_paragraphs = paragraph_segments(source, work_id, start_cp, end_cp)
        if paragraphs != expected_paragraphs:
            raise SelectionPreparationError(f"chunk paragraphs are not deterministic: {chunk_id}")
        paragraph_ids: list[str] = []
        for paragraph in paragraphs:
            if not isinstance(paragraph, dict):
                raise SelectionPreparationError(f"paragraph is malformed: {chunk_id}")
            paragraph_id = paragraph.get("paragraph_id")
            paragraph_start = paragraph.get("start_cp")
            paragraph_end = paragraph.get("end_cp")
            text = paragraph.get("text")
            if (
                not isinstance(paragraph_id, str)
                or paragraph_id in seen_paragraphs
                or not isinstance(paragraph_start, int)
                or not isinstance(paragraph_end, int)
                or not isinstance(text, str)
            ):
                raise SelectionPreparationError(f"paragraph identity is invalid: {chunk_id}")
            if not start_cp <= paragraph_start < paragraph_end <= end_cp:
                raise SelectionPreparationError(f"paragraph is outside its chunk: {paragraph_id}")
            if source[paragraph_start:paragraph_end] != text:
                raise SelectionPreparationError(
                    f"paragraph is not an exact source slice: {paragraph_id}"
                )
            paragraph_sha256 = _sha256_bytes(text.encode("utf-8"))
            expected_id = hashlib.sha256(
                f"{work_id}\0{paragraph_start}\0{paragraph_end}\0{paragraph_sha256}".encode("utf-8")
            ).hexdigest()[:32]
            if paragraph.get("quote_sha256") != paragraph_sha256 or paragraph_id != expected_id:
                raise SelectionPreparationError(f"paragraph hash/id mismatch: {paragraph_id}")
            seen_paragraphs.add(paragraph_id)
            paragraph_ids.append(paragraph_id)
        if chunk.get("paragraph_ids") != paragraph_ids:
            raise SelectionPreparationError(f"chunk paragraph order mismatch: {chunk_id}")
        seen_chunks.add(chunk_id)
        chunks_by_work[work_id].append(chunk_id)

    for work_id, (_source, work) in work_map.items():
        if work.get("chunk_ids") != chunks_by_work[work_id]:
            raise SelectionPreparationError(f"work chunk order mismatch: {work_id}")
    if manifest.get("paragraph_count") != len(seen_paragraphs):
        raise SelectionPreparationError("paragraph count mismatch")
    return {
        "schema": "model-factory-mf0-selection-validation/v1",
        "status": "pass",
        "generation_id": manifest["generation_id"],
        "state": "frozen",
        "partition": "model_selection",
        "training_eligibility": "never",
        "forbidden_uses": expected_forbidden_uses,
        "root_sha256": expected_root,
        "work_count": len(works),
        "chunk_count": len(chunks),
        "member_count": len(member_map),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Freeze an MF-0 model-selection generation")
    parser.add_argument("--source-root", required=True, type=Path)
    parser.add_argument("--spec", required=True, type=Path)
    parser.add_argument("--output-root", required=True, type=Path)
    parser.add_argument("--target-chunks", type=int, default=200)
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    arguments = _parser().parse_args(list(argv) if argv is not None else None)
    manifest = prepare_selection_generation(
        source_root=arguments.source_root,
        spec_path=arguments.spec,
        output_root=arguments.output_root,
        target_chunks=arguments.target_chunks,
    )
    print(manifest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
