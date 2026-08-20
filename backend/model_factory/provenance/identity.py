from __future__ import annotations

import hashlib
import json
import unicodedata
from typing import Any


def canonical_json_bytes(value: Any) -> bytes:
    """Return the repository's small deterministic JSON profile.

    This is deliberately not presented as RFC 8785.  MF-1 IDs only contain
    strings, integers, booleans, lists and dictionaries, for which sorted
    compact UTF-8 JSON is sufficient and independently reproducible.
    """

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def content_sha256(value: bytes | str) -> str:
    raw = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(raw).hexdigest()


def stable_id(namespace: str, payload: Any) -> str:
    if not namespace or any(character.isspace() for character in namespace):
        raise ValueError("stable ID namespace must be a non-empty token")
    digest = content_sha256(canonical_json_bytes(payload))
    return f"{namespace}-{digest[:24]}"


def work_metadata_fingerprint(title: str, author: str) -> str:
    """Identify an editorial work independently from any one volume/file body.

    MF-1 deliberately groups multiple volumes or editions under one work.  A
    body hash therefore cannot by itself carry MF-0's permanent never-train
    reservation across a later split import.  This fingerprint uses the same
    normalized bibliographic tuple as ``mf_source_work.identity_key`` so that
    the reservation also follows the whole editorial work.
    """

    return content_sha256(
        canonical_json_bytes({"title": title.strip(), "author": author.strip()})
    )


def normalize_body_for_leakage(text: str) -> str:
    """Match MF-0 source identity while ignoring BOM and whitespace layout."""

    normalized = unicodedata.normalize("NFC", text.removeprefix("\ufeff"))
    return "".join(normalized.split())


def body_leakage_fingerprint(text: str) -> str:
    return content_sha256(normalize_body_for_leakage(text))
