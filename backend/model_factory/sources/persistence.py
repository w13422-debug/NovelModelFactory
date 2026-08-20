"""MF-1A durable source-import sessions.

The preflight projection is deliberately rebuilt from the canonical CAS asset
and JSON session metadata.  No Python object graph is serialized into SQLite.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import asdict
from itertools import groupby
from pathlib import Path
from typing import Any

from model_factory.projects.errors import Mf1DataError
from model_factory.projects.service import get_project
from model_factory.provenance import (
    body_leakage_fingerprint,
    canonical_json_bytes,
    content_sha256,
    normalize_body_for_leakage,
    stable_id,
    work_metadata_fingerprint,
)
from model_factory.mf0.selection import (
    SelectionPreparationError,
    validate_selection_generation,
)

from .assets import ContentAddressedAssetStore, StoredAsset
from .models import ParserOptions, SourceInput, SourcePreflight
from .service import SourceImportService


def _json(value: Any) -> str:
    return canonical_json_bytes(value).decode("utf-8")


def _mapping(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def _error(code: str, message: str, status: int = 409, **details: Any) -> Mf1DataError:
    return Mf1DataError(code, message, status_code=status, details=details)


def _sha(value: str) -> str:
    return content_sha256(value)


def leakage_fingerprint(text: str) -> str:
    """MF-0-compatible body fingerprint; never derive it from bibliographic metadata."""

    return body_leakage_fingerprint(text)


class SourceImportPersistence:
    def __init__(self, connection: sqlite3.Connection, data_home: Path) -> None:
        self.connection = connection
        self.home = data_home.expanduser().resolve()
        self.assets = ContentAddressedAssetStore(self.home)
        self.service = SourceImportService(self.assets)

    def preflight(
        self,
        *,
        project_id: str,
        request_key: str,
        file_path: str | Path,
        title: str = "",
        author: str = "",
        source_format: str | None = None,
        options: ParserOptions | None = None,
    ) -> dict[str, Any]:
        get_project(self.connection, project_id)
        if not request_key or len(request_key) > 200:
            raise _error("import_request_key_invalid", "request_key 无效", 422)
        path = Path(file_path)
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise _error("source_file_read_failed", "无法读取本地来源文件", 422) from exc
        source = SourceInput(
            raw,
            path.name,
            source_format=source_format,
            title=title,
            author=author,
        )
        input_hash = content_sha256(
            canonical_json_bytes(
                {
                    "project_id": project_id,
                    "file_name": source.file_name,
                    "raw_sha256": source.raw_sha256,
                    "title": title.strip(),
                    "author": author.strip(),
                    "source_format": source_format,
                    "options": asdict(options or ParserOptions()),
                }
            )
        )
        existing = self.connection.execute(
            "SELECT * FROM mf_import_session WHERE request_key = ?", (request_key,)
        ).fetchone()
        if existing is not None:
            if existing["input_sha256"] != input_hash:
                raise _error("import_request_key_conflict", "request_key 对应不同输入")
            return self.get_session(str(existing["id"]))

        session_id = f"import-{uuid.uuid4().hex}"
        try:
            raw_asset, preflight = self.service.preflight(
                scope_id=session_id, source=source, options=options
            )
            # A canonical UTF-8 asset is distinct from raw even if bytes happen
            # to match.  It makes every formal range a Python code-point slice.
            canonical_bytes = preflight.document.canonical_text.encode("utf-8")
            canonical_asset = self.assets.put(session_id, "canonical.txt", canonical_bytes)
        except (ValueError, OSError) as exc:
            self._remove_unreferenced_scope(session_id)
            raise _error("source_preflight_failed", "来源预检失败", 422) from exc
        document = preflight.document
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            self.connection.execute(
                """
                INSERT INTO mf_import_session(
                    id, project_id, request_key, input_sha256, state, file_name, source_format,
                    title, author, raw_asset_relpath, raw_sha256, raw_byte_count,
                    canonical_asset_relpath, canonical_sha256, canonical_byte_count, document_id,
                    encoding, parser_name, parser_version, parser_options_json, metadata_json
                ) VALUES (?, ?, ?, ?, 'preflight', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id, project_id, request_key, input_hash, source.file_name,
                    document.source_format, document.title, document.author, raw_asset.relpath,
                    raw_asset.sha256, raw_asset.byte_count, canonical_asset.relpath,
                    content_sha256(document.canonical_text), len(canonical_bytes),
                    document.id, document.encoding, document.parser_name, document.parser_version,
                    _json(asdict(options or ParserOptions())), _json(document.metadata),
                ),
            )
            for node in document.nodes:
                self.connection.execute(
                    """INSERT INTO mf_import_node(
                        id, session_id, parent_id, kind, ordinal, title, char_start, char_end,
                        body_start, body_end, confidence, locator_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (node.id, session_id, node.parent_id, node.kind, node.ordinal, node.title,
                     node.char_start, node.char_end, node.body_start, node.body_end,
                     node.confidence, _json(node.locator)),
                )
            for ordinal, issue in enumerate(document.issues, 1):
                self.connection.execute(
                    """INSERT INTO mf_import_issue(
                        id, session_id, ordinal, code, severity, message, char_start, char_end
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (stable_id("import-issue", {"session_id": session_id, "ordinal": ordinal}),
                     session_id, ordinal, issue.code, issue.severity, issue.message,
                     issue.char_start, issue.char_end),
                )
            self.connection.commit()
        except sqlite3.Error as exc:
            self.connection.rollback()
            self._remove_unreferenced_scope(session_id)
            raise _error("import_session_create_failed", "无法保存导入预检") from exc
        return self.get_session(session_id)

    def get_session(self, session_id: str) -> dict[str, Any]:
        session = self._session(session_id)
        result = self._session_dict(session)
        result["nodes"] = [
            self._node_dict(row) for row in self.connection.execute(
                "SELECT * FROM mf_import_node WHERE session_id = ? ORDER BY ordinal", (session_id,)
            )
        ]
        result["issues"] = [
            self._issue_dict(row) for row in self.connection.execute(
                "SELECT * FROM mf_import_issue WHERE session_id = ? ORDER BY ordinal", (session_id,)
            )
        ]
        return result

    def update_node(
        self, session_id: str, node_id: str, expected_revision: int, **changes: Any
    ) -> dict[str, Any]:
        if "kind" in changes:
            raise _error(
                "import_node_kind_immutable",
                "MF-1A 审核阶段不允许修改节点类型",
                422,
            )
        session = self._require_preflight(session_id, expected_revision)
        allowed = {key: changes[key] for key in ("title", "confidence") if key in changes}
        if not allowed:
            raise _error("import_node_change_required", "必须提供节点修改", 422)
        if "confidence" in allowed and allowed["confidence"] not in {"confirmed", "uncertain"}:
            raise _error("import_node_confidence_invalid", "节点置信度无效", 422)
        if "title" in allowed and not str(allowed["title"]).strip():
            raise _error("import_node_title_required", "节点标题不能为空", 422)
        assignments = ", ".join(f"{key} = ?" for key in allowed)
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            cursor = self.connection.execute(
                f"UPDATE mf_import_node SET {assignments} WHERE id = ? AND session_id = ?",
                (*[str(value).strip() for value in allowed.values()], node_id, session_id),
            )
            if cursor.rowcount != 1:
                raise _error("import_node_not_found", "导入节点不存在", 404)
            self._bump(session_id, int(session["revision"]))
            self.connection.commit()
        except Mf1DataError:
            self.connection.rollback()
            raise
        except sqlite3.Error as exc:
            self.connection.rollback()
            raise _error("import_node_update_failed", "无法更新导入节点") from exc
        return self.get_session(session_id)

    def decide_issue(
        self,
        session_id: str,
        issue_id: str,
        expected_revision: int,
        decision: str,
        note: str = "",
    ) -> dict[str, Any]:
        session = self._require_preflight(session_id, expected_revision)
        if decision not in {"open", "accepted", "dismissed"}:
            raise _error("import_issue_decision_invalid", "问题决策无效", 422)
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            cursor = self.connection.execute(
                "UPDATE mf_import_issue SET decision = ?, decision_note = ? "
                "WHERE id = ? AND session_id = ?",
                (decision, note.strip(), issue_id, session_id),
            )
            if cursor.rowcount != 1:
                raise _error("import_issue_not_found", "导入问题不存在", 404)
            self._bump(session_id, int(session["revision"]))
            self.connection.commit()
        except Mf1DataError:
            self.connection.rollback()
            raise
        except sqlite3.Error as exc:
            self.connection.rollback()
            raise _error("import_issue_update_failed", "无法更新导入问题") from exc
        return self.get_session(session_id)

    def discard(self, session_id: str, expected_revision: int) -> dict[str, Any]:
        session = self._session(session_id)
        if session["state"] == "discarded":
            return self.get_session(session_id)
        if session["state"] == "committed":
            raise _error("import_session_committed", "已提交会话不能丢弃")
        self._require_preflight(session_id, expected_revision)
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            self.connection.execute(
                "UPDATE mf_import_session SET state = 'discarded', revision = revision + 1, "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
                (session_id,),
            )
            self.connection.commit()
        except sqlite3.Error as exc:
            self.connection.rollback()
            raise _error("import_discard_failed", "无法丢弃导入会话") from exc
        return self.get_session(session_id)

    def commit(self, session_id: str, expected_revision: int) -> dict[str, Any]:
        session = self._session(session_id)
        if session["state"] == "committed":
            return self.get_session(session_id)
        session = self._require_preflight(session_id, expected_revision)
        if self.connection.execute(
            "SELECT 1 FROM mf_import_issue WHERE session_id = ? "
            "AND severity = 'block' AND decision = 'open'",
            (session_id,),
        ).fetchone():
            raise _error("import_blocking_issue_open", "存在未处理的阻断问题", 422)
        preflight = self._rebuild(session)
        nodes = self.connection.execute(
            "SELECT * FROM mf_import_node WHERE session_id = ? ORDER BY ordinal", (session_id,)
        ).fetchall()
        node_by_id = {str(node["id"]): node for node in nodes}
        work_id = f"work-{uuid.uuid4().hex}"
        alias_id = f"alias-{uuid.uuid4().hex}"
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            self._register_verified_mf0_generations()
            existing = self.connection.execute(
                "SELECT id FROM mf_source_document WHERE project_id = ? AND canonical_sha256 = ?",
                (session["project_id"], session["canonical_sha256"]),
            ).fetchone()
            if existing is not None:
                document_id = str(existing["id"])
                existing_work = self.connection.execute(
                    "SELECT work_id FROM mf_source_document WHERE id = ?", (document_id,)
                ).fetchone()
                work_id = str(existing_work["work_id"])
            else:
                # Work identity is editorial metadata, not a body digest: one
                # work can own a volume set or multiple source editions.
                identity_key = work_metadata_fingerprint(
                    str(session["title"]), str(session["author"])
                )
                same_work = self.connection.execute(
                    "SELECT id FROM mf_source_work WHERE project_id = ? AND identity_key = ?",
                    (session["project_id"], identity_key),
                ).fetchone()
                if same_work is not None:
                    work_id = str(same_work["id"])
                else:
                    self.connection.execute(
                        "INSERT INTO mf_source_work(id, project_id, title, author, identity_key) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (
                            work_id,
                            session["project_id"],
                            session["title"],
                            session["author"],
                            identity_key,
                        ),
                    )
                self.connection.execute(
                    "INSERT INTO mf_source_alias(id, project_id, work_id, display_name, "
                    "raw_asset_relpath, raw_sha256) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        alias_id,
                        session["project_id"],
                        work_id,
                        session["file_name"],
                        session["raw_asset_relpath"],
                        session["raw_sha256"],
                    ),
                )
                self.connection.execute(
                    """INSERT INTO mf_source_document(
                        id, project_id, work_id, alias_id, title, author, source_format,
                        raw_asset_relpath, raw_sha256, canonical_asset_relpath, canonical_sha256,
                        leakage_fingerprint, canonical_codepoints, encoding,
                        parser_name, parser_version, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        session["document_id"],
                        session["project_id"],
                        work_id,
                        alias_id,
                        session["title"],
                        session["author"],
                        session["source_format"],
                        session["raw_asset_relpath"],
                        session["raw_sha256"],
                        session["canonical_asset_relpath"],
                        session["canonical_sha256"],
                        leakage_fingerprint(preflight.document.canonical_text),
                        len(preflight.document.canonical_text),
                        session["encoding"],
                        session["parser_name"],
                        session["parser_version"],
                        session["metadata_json"],
                    ),
                )
                document_id = str(session["document_id"])
                self._record_mf0_content_matches(
                    document_id, preflight.document.canonical_text
                )
                self._insert_formal_projection(document_id, preflight, node_by_id)
            self.connection.execute(
                """UPDATE mf_import_session SET state = 'committed', revision = revision + 1,
                   committed_work_id = ?, committed_document_id = ?,
                   updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?""",
                (work_id, document_id, session_id),
            )
            self.connection.commit()
        except sqlite3.Error as exc:
            self.connection.rollback()
            raise _error("import_commit_failed", "正式导入提交失败") from exc
        return self.get_session(session_id)

    def _register_verified_mf0_generations(self) -> None:
        """Synchronize immutable MF-0 reservations before a source becomes formal.

        This catches source imports after a validated MF-0 generation without
        requiring an in-memory process to survive.  The same registry is also
        synchronized by partition API operations for existing imports.
        """

        from model_factory.partitions.service import sync_mf0_selection_reservations

        sync_mf0_selection_reservations(
            self.connection,
            self.home / "workspace" / "mf0" / "model-selection" / "generations",
        )

    def _record_mf0_content_matches(
        self,
        document_id: str,
        text: str,
        *,
        strict: bool = False,
        verified_sources: list[tuple[str, str, str, str]] | None = None,
    ) -> None:
        """Bind an imported volume to validated MF-0 books by exact content.

        There are only a handful of permanent model-selection works.  A direct
        normalized substring comparison at import time is simpler and stronger
        than keeping a general similarity index: it handles arbitrary renamed
        volume splits, stores only positive witnesses, and never runs during
        ordinary partition reads.
        """

        normalized = normalize_body_for_leakage(text)
        if len(normalized) < 1024:
            return
        sources = verified_sources
        if sources is None:
            sources = self._load_verified_mf0_sources(strict=strict)
        for mf0_work_id, generation_id, selection_root_sha256, reserved in sources:
            if normalized == reserved:
                match_kind = "exact_body"
            elif normalized in reserved or reserved in normalized:
                match_kind = "exact_fragment"
            else:
                continue
            self.connection.execute(
                """INSERT INTO mf_source_document_mf0_match(
                    document_id, mf0_work_id, selection_generation_id,
                    selection_root_sha256, match_kind, matched_codepoints
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(document_id, selection_generation_id, mf0_work_id) DO NOTHING""",
                (
                    document_id,
                    mf0_work_id,
                    generation_id,
                    selection_root_sha256,
                    match_kind,
                    len(normalized),
                ),
            )

    def _load_verified_mf0_sources(
        self, *, strict: bool
    ) -> list[tuple[str, str, str, str]]:
        reservations = self.connection.execute(
            """SELECT mf0_work_id, selection_generation_id, selection_root_sha256
               FROM mf_mf0_reserved_work
               WHERE fingerprint_kind = 'body'
               ORDER BY selection_generation_id, mf0_work_id"""
        ).fetchall()
        generation_root = (
            self.home / "workspace" / "mf0" / "model-selection" / "generations"
        ).resolve()
        def group_key(row: sqlite3.Row) -> tuple[str, str]:
            return (
                str(row["selection_generation_id"]),
                str(row["selection_root_sha256"]),
            )
        sources: list[tuple[str, str, str, str]] = []
        for (generation_id, selection_root_sha256), generation_rows in groupby(
            reservations, key=group_key
        ):
            manifest_path = (
                generation_root / generation_id / "manifest.json"
            ).resolve()
            if generation_root not in manifest_path.parents or not manifest_path.is_file():
                if strict:
                    raise _error(
                        "mf0_selection_evidence_unavailable",
                        "MF-0 保留作品证据不可用，不能安全确认作品分区",
                    )
                continue
            try:
                if validate_selection_generation(manifest_path).get("status") != "pass":
                    raise SelectionPreparationError("selection generation validation failed")
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if manifest.get("root_sha256") != selection_root_sha256:
                    raise SelectionPreparationError("selection root changed after registration")
                work_by_id = {
                    str(item["work_id"]): item
                    for item in manifest.get("works", [])
                    if isinstance(item, dict) and isinstance(item.get("work_id"), str)
                }
            except (
                OSError,
                json.JSONDecodeError,
                KeyError,
                SelectionPreparationError,
            ) as error:
                if strict:
                    raise _error(
                        "mf0_selection_evidence_unavailable",
                        "MF-0 保留作品证据未通过复验，不能安全确认作品分区",
                    ) from error
                continue
            for reservation in generation_rows:
                try:
                    work = work_by_id[str(reservation["mf0_work_id"])]
                    relpath = work["decoded_utf8_asset"]["relpath"]
                    if not isinstance(relpath, str):
                        raise TypeError("decoded asset relpath")
                    source_path = (manifest_path.parent / relpath).resolve()
                    if manifest_path.parent not in source_path.parents:
                        raise ValueError("decoded asset path escapes generation")
                    source_text = source_path.read_bytes().decode("utf-8")
                except (OSError, UnicodeDecodeError, KeyError, TypeError, ValueError) as error:
                    if strict:
                        raise _error(
                            "mf0_selection_evidence_unavailable",
                            "MF-0 保留作品正文证据不可用，不能安全确认作品分区",
                        ) from error
                    continue
                sources.append(
                    (
                        str(reservation["mf0_work_id"]),
                        generation_id,
                        selection_root_sha256,
                        normalize_body_for_leakage(source_text),
                    )
                )
        return sources

    def backfill_mf0_content_matches(self, *, strict: bool = True) -> int:
        """Re-evaluate every formal document after MF-0 reservation sync.

        This closes the valid product order where users import source books
        before freezing the model-selection set.  Positive witnesses remain
        immutable; repeated calls are idempotent.
        """

        before = int(
            self.connection.execute(
                "SELECT COUNT(*) FROM mf_source_document_mf0_match"
            ).fetchone()[0]
        )
        verified_sources = self._load_verified_mf0_sources(strict=strict)
        for document in self.connection.execute(
            "SELECT id, canonical_asset_relpath, canonical_sha256, canonical_codepoints "
            "FROM mf_source_document ORDER BY id"
        ).fetchall():
            text = self._canonical_text(document)
            self._record_mf0_content_matches(
                str(document["id"]),
                text,
                strict=strict,
                verified_sources=verified_sources,
            )
        self.connection.commit()
        after = int(
            self.connection.execute(
                "SELECT COUNT(*) FROM mf_source_document_mf0_match"
            ).fetchone()[0]
        )
        return after - before

    def tree(self, document_id: str) -> dict[str, Any]:
        document = self._document(document_id)
        text = self._canonical_text(document)
        nodes = []
        for row in self.connection.execute(
            "SELECT * FROM mf_source_node WHERE document_id = ? ORDER BY ordinal", (document_id,)
        ):
            self._verify_slice(
                text,
                int(row["char_start"]),
                int(row["char_end"]),
                row["source_slice_sha256"],
            )
            nodes.append(self._node_dict(row))
        paragraphs = []
        for row in self.connection.execute(
            """
            SELECT * FROM mf_source_paragraph
            WHERE document_id = ? ORDER BY char_start, char_end, id
            """,
            (document_id,),
        ):
            start, end = int(row["char_start"]), int(row["char_end"])
            quote = text[start:end]
            self._verify_slice(text, start, end, str(row["content_sha256"]))
            paragraphs.append(
                {
                    "id": row["id"],
                    "document_id": row["document_id"],
                    "node_id": row["node_id"],
                    "ordinal": row["ordinal"],
                    "char_start": start,
                    "char_end": end,
                    "text": quote,
                    "content_sha256": row["content_sha256"],
                    "locator": json.loads(row["locator_json"]),
                }
            )
        chunks = []
        for row in self.connection.execute(
            """
            SELECT * FROM mf_source_chunk
            WHERE document_id = ? ORDER BY char_start, char_end, ordinal, id
            """,
            (document_id,),
        ):
            start, end = int(row["char_start"]), int(row["char_end"])
            self._verify_slice(text, start, end, str(row["source_slice_sha256"]))
            member_ids = [
                str(member["paragraph_id"])
                for member in self.connection.execute(
                    """
                    SELECT paragraph_id FROM mf_source_chunk_member
                    WHERE chunk_id = ? ORDER BY ordinal
                    """,
                    (row["id"],),
                )
            ]
            chunks.append(
                {
                    "id": row["id"],
                    "document_id": row["document_id"],
                    "node_id": row["node_id"],
                    "chunk_plan_id": row["chunk_plan_id"],
                    "ordinal": row["ordinal"],
                    "char_start": start,
                    "char_end": end,
                    "source_slice_sha256": row["source_slice_sha256"],
                    "paragraph_ids": member_ids,
                }
            )
        return {
            "document": self._document_dict(document),
            "nodes": nodes,
            "paragraphs": paragraphs,
            "chunks": chunks,
        }

    def paragraph(self, paragraph_id: str) -> dict[str, Any]:
        row = self.connection.execute(
            """SELECT p.*, d.canonical_asset_relpath, d.canonical_sha256, d.canonical_codepoints
               FROM mf_source_paragraph p JOIN mf_source_document d ON d.id = p.document_id
               WHERE p.id = ?""", (paragraph_id,)
        ).fetchone()
        if row is None:
            raise _error("source_paragraph_not_found", "来源段落不存在", 404)
        text = self._canonical_text(row)
        start, end = int(row["char_start"]), int(row["char_end"])
        quote = text[start:end]
        self._verify_slice(text, start, end, row["content_sha256"])
        return {"id": row["id"], "document_id": row["document_id"], "node_id": row["node_id"],
                "ordinal": row["ordinal"], "char_start": start, "char_end": end,
                "text": quote, "content_sha256": row["content_sha256"],
                "locator": json.loads(row["locator_json"])}

    def _insert_formal_projection(
        self,
        document_id: str,
        preflight: SourcePreflight,
        edited: dict[str, sqlite3.Row],
    ) -> None:
        for node in preflight.document.nodes:
            revised = edited[node.id]
            title = str(revised["title"])
            kind = str(revised["kind"])
            confidence = str(revised["confidence"])
            node_slice = preflight.document.canonical_text[node.char_start:node.char_end]
            self.connection.execute(
                """INSERT INTO mf_source_node(
                    id, document_id, parent_id, kind, ordinal, title, char_start, char_end,
                    body_start, body_end, confidence, source_slice_sha256, locator_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (node.id, document_id, node.parent_id, kind, node.ordinal, title, node.char_start,
                 node.char_end, node.body_start, node.body_end, confidence, _sha(node_slice),
                 revised["locator_json"]),
            )
        for paragraph in preflight.document.paragraphs:
            self.connection.execute(
                """INSERT INTO mf_source_paragraph(
                    id, document_id, node_id, ordinal, char_start, char_end,
                    content_sha256, locator_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    paragraph.id,
                    document_id,
                    paragraph.node_id,
                    paragraph.ordinal,
                    paragraph.char_start,
                    paragraph.char_end,
                    _sha(paragraph.text),
                    _json(paragraph.locator),
                ),
            )
        plans: set[str] = set()
        for chunk in preflight.document.chunks:
            if chunk.chunk_plan_id not in plans:
                self.connection.execute(
                    "INSERT OR IGNORE INTO mf_source_chunk_plan("
                    "id, algorithm, min_chars, max_chars) "
                    "VALUES (?, 'paragraph-overlap-v1', ?, ?)",
                    (chunk.chunk_plan_id, 600, 900),
                )
                plans.add(chunk.chunk_plan_id)
            self.connection.execute(
                """INSERT INTO mf_source_chunk(
                    id, document_id, node_id, chunk_plan_id, ordinal, char_start, char_end,
                    content_sha256, source_slice_sha256, token_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (chunk.id, document_id, chunk.node_id, chunk.chunk_plan_id, chunk.ordinal,
                 chunk.char_start, chunk.char_end, chunk.content_sha256, chunk.source_slice_sha256,
                 chunk.token_count),
            )
            for ordinal, paragraph_id in enumerate(chunk.paragraph_ids, 1):
                self.connection.execute(
                    "INSERT INTO mf_source_chunk_member(chunk_id, paragraph_id, ordinal) "
                    "VALUES (?, ?, ?)",
                    (chunk.id, paragraph_id, ordinal),
                )

    def _rebuild(self, session: sqlite3.Row) -> SourcePreflight:
        asset = StoredAsset(
            str(session["source_format"]),
            str(session["file_name"]),
            str(session["raw_asset_relpath"]),
            str(session["raw_sha256"]),
            int(session["raw_byte_count"]),
        )
        try:
            raw = self.assets.read(str(session["id"]), asset)
        except (OSError, ValueError) as exc:
            raise _error("import_raw_asset_invalid", "原始来源资产校验失败") from exc
        source = SourceInput(
            raw,
            str(session["file_name"]),
            str(session["source_format"]),
            str(session["title"]),
            str(session["author"]),
        )
        options = ParserOptions(**json.loads(str(session["parser_options_json"])))
        try:
            _, rebuilt = self.service.preflight(
                scope_id=str(session["id"]), source=source, options=options
            )
        except (OSError, ValueError) as exc:
            raise _error("import_projection_corrupt", "预检投影重建失败") from exc
        canonical = self._canonical_text(session)
        if (
            rebuilt.document.id != session["document_id"]
            or rebuilt.document.canonical_text != canonical
        ):
            raise _error("import_projection_corrupt", "预检投影与持久资产不一致")
        return rebuilt

    def _canonical_text(self, row: sqlite3.Row) -> str:
        relpath, digest = str(row["canonical_asset_relpath"]), str(row["canonical_sha256"])
        path = (self.home / relpath).resolve()
        root = (self.home / "source-assets").resolve()
        if not path.is_relative_to(root):
            raise _error("source_asset_path_invalid", "来源资产路径无效")
        try:
            raw = path.read_bytes()
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise _error("source_asset_unreadable", "无法读取 canonical UTF-8 资产") from exc
        codepoints_mismatch = (
            "canonical_codepoints" in row.keys()
            and len(text) != int(row["canonical_codepoints"])
        )
        if content_sha256(text) != digest or codepoints_mismatch:
            raise _error("source_asset_hash_mismatch", "canonical 资产校验失败")
        return text

    def _remove_unreferenced_scope(self, session_id: str) -> None:
        """Best-effort cleanup only before a session record exists.

        A committed/preflight record is the authority for CAS retention; never
        delete its scope while handling an unrelated database failure.
        """

        try:
            referenced = self.connection.execute(
                "SELECT 1 FROM mf_import_session WHERE id = ?", (session_id,)
            ).fetchone()
            if referenced is None:
                self.assets.remove_scope(session_id)
        except (OSError, sqlite3.Error, ValueError):
            # Cleanup is intentionally a small best effort.  Its failure must
            # not mask the primary parse/database error.
            pass

    @staticmethod
    def _verify_slice(text: str, start: int, end: int, digest: str) -> None:
        if not 0 <= start <= end <= len(text) or _sha(text[start:end]) != digest:
            raise _error("source_slice_verification_failed", "来源切片复验失败")

    def _session(self, session_id: str) -> sqlite3.Row:
        row = self.connection.execute(
            "SELECT * FROM mf_import_session WHERE id = ?", (session_id,)
        ).fetchone()
        if row is None:
            raise _error("import_session_not_found", "导入会话不存在", 404)
        return row

    def _document(self, document_id: str) -> sqlite3.Row:
        row = self.connection.execute(
            "SELECT * FROM mf_source_document WHERE id = ?", (document_id,)
        ).fetchone()
        if row is None:
            raise _error("source_document_not_found", "来源文档不存在", 404)
        return row

    def _require_preflight(self, session_id: str, expected_revision: int) -> sqlite3.Row:
        session = self._session(session_id)
        if session["state"] != "preflight":
            raise _error("import_session_not_preflight", "导入会话不在预检状态")
        if int(session["revision"]) != expected_revision:
            raise _error("import_session_stale", "导入会话版本已过期")
        return session

    def _bump(self, session_id: str, expected_revision: int) -> None:
        cursor = self.connection.execute(
            "UPDATE mf_import_session SET revision = revision + 1, "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
            "WHERE id = ? AND revision = ?",
            (session_id, expected_revision),
        )
        if cursor.rowcount != 1:
            raise _error("import_session_stale", "导入会话版本已过期")

    @staticmethod
    def _node_dict(row: sqlite3.Row) -> dict[str, Any]:
        result = _mapping(row)
        result["locator"] = json.loads(result.pop("locator_json"))
        return result

    @staticmethod
    def _issue_dict(row: sqlite3.Row) -> dict[str, Any]:
        return _mapping(row)

    @staticmethod
    def _session_dict(row: sqlite3.Row) -> dict[str, Any]:
        result = _mapping(row)
        for key in ("parser_options_json", "metadata_json"):
            result[key[:-5]] = json.loads(result.pop(key))
        return result

    @staticmethod
    def _document_dict(row: sqlite3.Row) -> dict[str, Any]:
        result = _mapping(row)
        result["metadata"] = json.loads(result.pop("metadata_json"))
        return result
    body_leakage_fingerprint,
