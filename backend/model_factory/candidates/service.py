from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

from pydantic import ValidationError

from model_factory.projects.errors import Mf1DataError
from model_factory.projects.service import get_project
from model_factory.provenance import canonical_json_bytes, content_sha256
from model_factory.sources.binder import bind_quote
from model_factory.sources.models import BindingResult, SourceParagraph

from .assets import CandidateAsset, CandidateAssetStore
from .models import BookAtomCandidateItem, BookAtomCandidateResponse


def _error(
    code: str,
    message: str,
    status_code: int = 409,
    **details: Any,
) -> Mf1DataError:
    return Mf1DataError(code, message, status_code=status_code, details=details)


def _row(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def _json(value: Any) -> str:
    return canonical_json_bytes(value).decode("utf-8")


def _validation_diagnostics(error: ValidationError) -> list[dict[str, Any]]:
    return [
        {"location": list(item["loc"]), "message": item["msg"], "type": item["type"]}
        for item in error.errors(include_url=False)
    ]


@contextmanager
def _atomic(connection: sqlite3.Connection) -> Iterator[None]:
    """Use a savepoint when candidate ingestion joins a wider transaction."""

    nested = connection.in_transaction
    savepoint = f"candidate_{uuid.uuid4().hex}"
    if nested:
        connection.execute(f"SAVEPOINT {savepoint}")
    else:
        connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        if nested:
            connection.execute(f"RELEASE SAVEPOINT {savepoint}")
        else:
            connection.commit()
    except BaseException:
        if nested:
            connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            connection.execute(f"RELEASE SAVEPOINT {savepoint}")
        else:
            connection.rollback()
        raise


class CandidateService:
    """Persistence boundary for MF-1B candidate attempts, lineage and review."""

    def __init__(self, connection: sqlite3.Connection, data_home: Path) -> None:
        self.connection = connection
        self.data_home = data_home.expanduser().resolve()
        self.assets = CandidateAssetStore(self.data_home)

    # ------------------------------------------------------------------
    # Attempt ingestion

    def import_attempt(
        self,
        *,
        project_id: str,
        document_id: str,
        chunk_id: str,
        origin: str,
        model_ref: str,
        raw_response: Any,
        attempt_id: str | None = None,
    ) -> dict[str, Any]:
        get_project(self.connection, project_id)
        chunk, paragraphs = self._chunk_context(chunk_id, expected_project_id=project_id)
        if str(chunk["document_id"]) != document_id:
            raise _error(
                "candidate_chunk_document_mismatch",
                "来源 chunk 不属于请求中的 document",
                409,
            )
        if origin not in {"manual", "single_teacher_stub", "teacher_batch"}:
            raise _error("candidate_origin_invalid", "候选来源类型无效", 422)
        clean_model_ref = model_ref.strip()
        if origin in {"single_teacher_stub", "teacher_batch"} and not clean_model_ref:
            raise _error("candidate_model_ref_required", "教师候选必须记录 model_ref", 422)

        raw, decoded, parse_error_code, diagnostics = self._decode_response(raw_response)
        raw_asset = self.assets.write_bytes("raw", raw)
        stable_attempt_id = (
            f"atom-attempt-{uuid.uuid4().hex}" if attempt_id is None else attempt_id.strip()
        )
        if not stable_attempt_id or len(stable_attempt_id) > 160:
            raise _error("candidate_attempt_id_invalid", "候选 attempt ID 无效", 422)
        if parse_error_code is not None:
            self._insert_failed_attempt(
                attempt_id=stable_attempt_id,
                project_id=project_id,
                document_id=str(chunk["document_id"]),
                chunk_id=chunk_id,
                origin=origin,
                model_ref=clean_model_ref,
                raw_asset=raw_asset,
                error_code=parse_error_code,
                diagnostics=diagnostics,
            )
            return self.get_attempt(stable_attempt_id)

        assert decoded is not None
        parsed_mapping = decoded.model_dump(by_alias=True)
        parsed_asset = self.assets.write_json("parsed", parsed_mapping)
        candidates: list[tuple[BookAtomCandidateItem, BindingResult, CandidateAsset]] = []
        for item in decoded.items:
            binding = self._bind(item.model_quote, paragraphs, str(chunk["document_id"]))
            payload_asset = self.assets.write_json("payload", item.model_dump())
            candidates.append((item, binding, payload_asset))

        with _atomic(self.connection):
            if self._return_existing_attempt(
                attempt_id=stable_attempt_id,
                project_id=project_id,
                document_id=str(chunk["document_id"]),
                chunk_id=chunk_id,
                origin=origin,
                model_ref=clean_model_ref,
                raw_sha256=raw_asset.sha256,
            ):
                return self.get_attempt(stable_attempt_id)
            self.connection.execute(
                """
                INSERT INTO mf_atom_attempt(
                    id, project_id, document_id, chunk_id, origin, model_ref,
                    raw_asset_relpath, raw_sha256, raw_byte_count,
                    parsed_asset_relpath, parsed_sha256, parsed_byte_count,
                    state, parse_error_code, parse_error_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'bound', NULL, '{}')
                """,
                (
                    stable_attempt_id,
                    project_id,
                    chunk["document_id"],
                    chunk_id,
                    origin,
                    clean_model_ref,
                    raw_asset.relpath,
                    raw_asset.sha256,
                    raw_asset.byte_count,
                    parsed_asset.relpath,
                    parsed_asset.sha256,
                    parsed_asset.byte_count,
                ),
            )
            for ordinal, (item, binding, asset) in enumerate(candidates, 1):
                candidate_id = f"atom-candidate-{uuid.uuid4().hex}"
                self.connection.execute(
                    """
                    INSERT INTO mf_atom_candidate(
                        id, attempt_id, project_id, document_id, chunk_id, root_id,
                        parent_revision_id, revision_no, ordinal, payload_asset_relpath,
                        payload_sha256, payload_byte_count, binding_status,
                        review_state, review_revision
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, 1, ?, ?, ?, ?, ?, 'pending', 1)
                    """,
                    (
                        candidate_id,
                        stable_attempt_id,
                        project_id,
                        chunk["document_id"],
                        chunk_id,
                        candidate_id,
                        ordinal,
                        asset.relpath,
                        asset.sha256,
                        asset.byte_count,
                        binding.status,
                    ),
                )
                self._insert_bindings(candidate_id, item.model_quote, binding)
        return self.get_attempt(stable_attempt_id)

    def list_attempts(self, project_id: str) -> list[dict[str, Any]]:
        get_project(self.connection, project_id)
        rows = self.connection.execute(
            "SELECT * FROM mf_atom_attempt WHERE project_id = ? ORDER BY created_at DESC, id DESC",
            (project_id,),
        ).fetchall()
        return [self._attempt_dict(row) for row in rows]

    def get_attempt(self, attempt_id: str) -> dict[str, Any]:
        row = self.connection.execute(
            "SELECT * FROM mf_atom_attempt WHERE id = ?", (attempt_id,)
        ).fetchone()
        if row is None:
            raise _error("candidate_attempt_not_found", "候选导入尝试不存在", 404)
        result = self._attempt_dict(row)
        result["candidates"] = [
            self._candidate_summary(candidate)
            for candidate in self.connection.execute(
                """
                SELECT * FROM mf_atom_candidate
                WHERE attempt_id = ? ORDER BY ordinal, revision_no, id
                """,
                (attempt_id,),
            )
        ]
        return result

    # ------------------------------------------------------------------
    # Candidate reads

    def list_candidates(
        self,
        project_id: str,
        *,
        binding_status: str | None = None,
        review_state: str | None = None,
    ) -> list[dict[str, Any]]:
        get_project(self.connection, project_id)
        filters = [
            "c.project_id = ?",
            "c.revision_no = (SELECT MAX(x.revision_no) FROM mf_atom_candidate x "
            "WHERE x.root_id = c.root_id)",
        ]
        params: list[Any] = [project_id]
        if binding_status is not None:
            filters.append("c.binding_status = ?")
            params.append(binding_status)
        if review_state is not None:
            filters.append("c.review_state = ?")
            params.append(review_state)
        rows = self.connection.execute(
            f"SELECT c.* FROM mf_atom_candidate c WHERE {' AND '.join(filters)} "
            "ORDER BY c.created_at DESC, c.id DESC",
            params,
        ).fetchall()
        return [self._candidate_summary(row) for row in rows]

    def get_candidate(self, candidate_id: str) -> dict[str, Any]:
        row = self._candidate(candidate_id)
        result = self._candidate_summary(row)
        result["payload"] = self._candidate_payload(row).model_dump()
        attempt = self.connection.execute(
            "SELECT * FROM mf_atom_attempt WHERE id = ?", (row["attempt_id"],)
        ).fetchone()
        if attempt is None:
            raise _error("candidate_attempt_not_found", "候选导入尝试不存在", 404)
        result["attempt"] = self._attempt_dict(attempt)
        result["bindings"] = self._verified_bindings(row)
        result["decisions"] = [
            self._decision_dict(decision)
            for decision in self.connection.execute(
                "SELECT * FROM mf_atom_decision WHERE candidate_id = ? ORDER BY created_at, id",
                (candidate_id,),
            )
        ]
        result["lineage"] = [
            self._candidate_summary(item)
            for item in self.connection.execute(
                "SELECT * FROM mf_atom_candidate WHERE root_id = ? ORDER BY revision_no, id",
                (row["root_id"],),
            )
        ]
        return result

    def get_evidence(self, candidate_id: str) -> dict[str, Any]:
        row = self._candidate(candidate_id)
        payload = self._candidate_payload(row)
        return {
            "bindings": self._verified_bindings(row),
            "metadata": {
                "candidate_id": candidate_id,
                "root_id": str(row["root_id"]),
                "revision_no": int(row["revision_no"]),
                "binding_status": str(row["binding_status"]),
                "model_quote": payload.model_quote,
                "model_quote_sha256": content_sha256(payload.model_quote),
            },
        }

    def list_paragraph_backlinks(
        self, paragraph_id: str, *, include_history: bool = False
    ) -> list[dict[str, Any]]:
        """Return verified candidate bindings that point back to one formal paragraph."""

        paragraph = self.connection.execute(
            "SELECT id FROM mf_source_paragraph WHERE id = ?", (paragraph_id,)
        ).fetchone()
        if paragraph is None:
            raise _error("source_paragraph_not_found", "来源段落不存在", 404)

        filters = ["b.paragraph_id = ?"]
        if not include_history:
            filters.append(
                "c.revision_no = (SELECT MAX(x.revision_no) FROM mf_atom_candidate x "
                "WHERE x.root_id = c.root_id)"
            )
        rows = self.connection.execute(
            f"""
            SELECT c.id AS candidate_id, b.id AS binding_id
            FROM mf_atom_binding b
            JOIN mf_atom_candidate c ON c.id = b.candidate_id
            WHERE {" AND ".join(filters)}
            ORDER BY c.root_id, c.revision_no DESC, b.ordinal, b.id
            """,
            (paragraph_id,),
        ).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            candidate = self._candidate(str(row["candidate_id"]))
            binding = next(
                (
                    item
                    for item in self._verified_bindings(candidate)
                    if str(item["id"]) == str(row["binding_id"])
                ),
                None,
            )
            if binding is None:
                raise _error(
                    "candidate_backlink_projection_invalid",
                    "候选反向证据投影无法复验",
                )
            results.append({"candidate": self._candidate_summary(candidate), "binding": binding})
        return results

    # ------------------------------------------------------------------
    # Immutable revision lineage

    def select_binding(
        self,
        candidate_id: str,
        *,
        expected_revision_no: int,
        binding_ordinal: int,
    ) -> dict[str, Any]:
        parent = self._candidate(candidate_id)
        if str(parent["binding_status"]) != "exact_ambiguous":
            raise _error(
                "candidate_binding_selection_not_allowed",
                "只有 exact_ambiguous 候选允许人工选择证据",
                409,
            )
        return self._create_revision(
            parent,
            expected_revision_no=expected_revision_no,
            payload=self._candidate_payload(parent),
            selected_binding_ordinal=binding_ordinal,
        )

    def revise_candidate(
        self,
        candidate_id: str,
        *,
        expected_revision_no: int,
        payload: BookAtomCandidateItem,
        binding_ordinal: int | None = None,
    ) -> dict[str, Any]:
        parent = self._candidate(candidate_id)
        return self._create_revision(
            parent,
            expected_revision_no=expected_revision_no,
            payload=payload,
            selected_binding_ordinal=binding_ordinal,
        )

    def _create_revision(
        self,
        parent: sqlite3.Row,
        *,
        expected_revision_no: int,
        payload: BookAtomCandidateItem,
        selected_binding_ordinal: int | None,
    ) -> dict[str, Any]:
        payload_asset = self.assets.write_json("payload", payload.model_dump())
        document_id = str(parent["document_id"])
        if selected_binding_ordinal is None:
            _chunk, paragraphs = self._chunk_context(
                str(parent["chunk_id"]), expected_project_id=str(parent["project_id"])
            )
            binding = self._bind(payload.model_quote, paragraphs, document_id)
        else:
            binding = self._manual_binding(parent, selected_binding_ordinal, payload.model_quote)

        new_id = f"atom-candidate-{uuid.uuid4().hex}"
        with _atomic(self.connection):
            current = self.connection.execute(
                """
                SELECT * FROM mf_atom_candidate WHERE root_id = ?
                ORDER BY revision_no DESC LIMIT 1
                """,
                (parent["root_id"],),
            ).fetchone()
            if (
                current is None
                or str(current["id"]) != str(parent["id"])
                or int(current["revision_no"]) != expected_revision_no
                or int(parent["revision_no"]) != expected_revision_no
            ):
                raise _error(
                    "candidate_revision_conflict",
                    "候选已有更新 revision，请刷新后重试",
                    409,
                    expected=expected_revision_no,
                    actual=int(current["revision_no"]) if current is not None else None,
                )
            new_revision = expected_revision_no + 1
            self.connection.execute(
                """
                INSERT INTO mf_atom_candidate(
                    id, attempt_id, project_id, document_id, chunk_id, root_id,
                    parent_revision_id, revision_no, ordinal, payload_asset_relpath,
                    payload_sha256, payload_byte_count, binding_status,
                    review_state, review_revision
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 1)
                """,
                (
                    new_id,
                    parent["attempt_id"],
                    parent["project_id"],
                    parent["document_id"],
                    parent["chunk_id"],
                    parent["root_id"],
                    parent["id"],
                    new_revision,
                    parent["ordinal"],
                    payload_asset.relpath,
                    payload_asset.sha256,
                    payload_asset.byte_count,
                    binding.status,
                ),
            )
            self._insert_bindings(new_id, payload.model_quote, binding)
        return self.get_candidate(new_id)

    # ------------------------------------------------------------------
    # Append-only review decisions with a CAS projection

    def decide(
        self,
        candidate_id: str,
        *,
        expected_review_revision: int,
        decision: str,
        reason: str,
        authority_kind: str,
        local_reviewer_ref: str,
        confirmation: str,
    ) -> dict[str, Any]:
        normalized = {"accept": "accepted", "reject": "rejected", "revoke": "revoked"}.get(
            decision, decision
        )
        if normalized not in {"accepted", "rejected", "revoked"}:
            raise _error("candidate_decision_invalid", "候选审核决定无效", 422)
        reviewer = local_reviewer_ref.strip()
        if authority_kind != "human_local" or not reviewer:
            raise _error(
                "candidate_human_authority_required",
                "候选审核必须由具名的本地人工完成",
                422,
            )
        row = self._candidate(candidate_id)
        self._require_current(row)
        if normalized == "accepted":
            if str(row["review_state"]) != "pending":
                raise _error(
                    "candidate_accept_state_invalid",
                    "只有 pending 候选可以接受；已接受或已拒绝候选必须先按契约处理",
                    409,
                )
            if confirmation != "accept-human-local-candidate":
                raise _error(
                    "candidate_accept_confirmation_invalid",
                    "接受候选必须提供明确的本地人工确认",
                    422,
                )
            self._require_accept_evidence(row)
        elif normalized == "rejected" and str(row["review_state"]) != "pending":
            raise _error(
                "candidate_reject_state_invalid",
                "只有 pending 候选可以拒绝",
                409,
            )
        elif normalized == "revoked" and str(row["review_state"]) not in {"accepted", "rejected"}:
            raise _error(
                "candidate_revoke_without_active_decision",
                "只有当前已有人工审核结论的候选可以撤销",
                409,
            )
        decision_id = f"atom-decision-{uuid.uuid4().hex}"
        new_state = "pending" if normalized == "revoked" else normalized
        with _atomic(self.connection):
            current = self.connection.execute(
                "SELECT * FROM mf_atom_candidate WHERE id = ?", (candidate_id,)
            ).fetchone()
            if current is None:
                raise _error("candidate_not_found", "候选不存在", 404)
            latest = self.connection.execute(
                "SELECT id FROM mf_atom_candidate WHERE root_id = ? "
                "ORDER BY revision_no DESC LIMIT 1",
                (current["root_id"],),
            ).fetchone()
            if latest is None or str(latest["id"]) != candidate_id:
                raise _error("candidate_revision_stale", "只能审核当前最新 candidate revision", 409)
            actual_review_revision = int(current["review_revision"])
            if actual_review_revision != expected_review_revision:
                raise _error(
                    "candidate_review_conflict",
                    "候选审核状态已变化，请刷新后重试",
                    409,
                    expected=expected_review_revision,
                    actual=actual_review_revision,
                )
            if normalized in {"accepted", "rejected"} and str(current["review_state"]) != "pending":
                raise _error(
                    "candidate_decision_state_invalid",
                    "当前候选审核状态不允许该决定",
                    409,
                )
            if normalized == "revoked" and str(current["review_state"]) not in {
                "accepted",
                "rejected",
            }:
                raise _error(
                    "candidate_revoke_without_active_decision",
                    "只有当前已有人工审核结论的候选可以撤销",
                    409,
                )
            self.connection.execute(
                """
                INSERT INTO mf_atom_decision(
                    id, candidate_id, decision, reason, authority_kind,
                    local_reviewer_ref, expected_review_revision
                ) VALUES (?, ?, ?, ?, 'human_local', ?, ?)
                """,
                (
                    decision_id,
                    candidate_id,
                    normalized,
                    reason.strip(),
                    reviewer,
                    expected_review_revision,
                ),
            )
            changed = self.connection.execute(
                """
                UPDATE mf_atom_candidate
                SET review_state = ?, review_revision = review_revision + 1
                WHERE id = ? AND review_revision = ?
                """,
                (new_state, candidate_id, expected_review_revision),
            ).rowcount
            if changed != 1:
                raise _error("candidate_review_conflict", "候选审核状态已变化，请刷新后重试", 409)
        return self.get_candidate(candidate_id)

    # ------------------------------------------------------------------
    # Binding and source verification

    def _chunk_context(
        self, chunk_id: str, *, expected_project_id: str
    ) -> tuple[sqlite3.Row, tuple[SourceParagraph, ...]]:
        chunk = self.connection.execute(
            """
            SELECT c.*, d.project_id, d.canonical_asset_relpath,
                   d.canonical_sha256 AS document_canonical_sha256,
                   d.canonical_codepoints
            FROM mf_source_chunk c
            JOIN mf_source_document d ON d.id = c.document_id
            WHERE c.id = ?
            """,
            (chunk_id,),
        ).fetchone()
        if chunk is None:
            raise _error("source_chunk_not_found", "来源 chunk 不存在", 404)
        if str(chunk["project_id"]) != expected_project_id:
            raise _error("candidate_chunk_project_mismatch", "来源 chunk 不属于目标项目", 409)
        text = self._canonical_source_text(chunk)
        start, end = int(chunk["char_start"]), int(chunk["char_end"])
        if not 0 <= start <= end <= len(text) or content_sha256(text[start:end]) != str(
            chunk["source_slice_sha256"]
        ):
            raise _error("source_chunk_verification_failed", "来源 chunk 切片复验失败")

        rows = self.connection.execute(
            """
            SELECT p.*, m.ordinal AS member_ordinal
            FROM mf_source_chunk_member m
            JOIN mf_source_paragraph p ON p.id = m.paragraph_id
            WHERE m.chunk_id = ? ORDER BY m.ordinal
            """,
            (chunk_id,),
        ).fetchall()
        paragraphs: list[SourceParagraph] = []
        for row in rows:
            paragraph_start, paragraph_end = int(row["char_start"]), int(row["char_end"])
            quote = text[paragraph_start:paragraph_end]
            if (
                str(row["document_id"]) != str(chunk["document_id"])
                or not 0 <= paragraph_start <= paragraph_end <= len(text)
                or content_sha256(quote) != str(row["content_sha256"])
            ):
                raise _error("source_paragraph_verification_failed", "来源段落切片复验失败")
            # A long paragraph can be split into several chunks while every
            # chunk retains the same paragraph member ID.  Binding must search
            # only the source interval that was actually presented in this
            # chunk, never the rest of that paragraph.
            visible_start = max(paragraph_start, start)
            visible_end = min(paragraph_end, end)
            if visible_end <= visible_start:
                raise _error("source_chunk_member_outside_range", "来源 chunk 成员越过 chunk 范围")
            paragraphs.append(
                SourceParagraph(
                    id=str(row["id"]),
                    document_id=str(row["document_id"]),
                    node_id=str(row["node_id"]),
                    ordinal=int(row["ordinal"]),
                    text=text[visible_start:visible_end],
                    char_start=visible_start,
                    char_end=visible_end,
                    locator=json.loads(str(row["locator_json"])),
                )
            )
        if not paragraphs:
            raise _error("source_chunk_members_missing", "来源 chunk 没有权威段落成员")
        return chunk, tuple(paragraphs)

    def _canonical_source_text(self, row: sqlite3.Row) -> str:
        relpath = str(row["canonical_asset_relpath"])
        pure = PurePosixPath(relpath)
        if pure.is_absolute() or ".." in pure.parts or "\\" in relpath or ":" in relpath:
            raise _error("source_asset_path_invalid", "来源 canonical 资产路径无效")
        path = (self.data_home / Path(*pure.parts)).resolve()
        source_root = (self.data_home / "source-assets").resolve()
        if not path.is_relative_to(source_root):
            raise _error("source_asset_path_invalid", "来源 canonical 资产路径无效")
        try:
            text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise _error("source_asset_unreadable", "无法读取来源 canonical UTF-8 资产") from error
        digest_key = (
            "document_canonical_sha256"
            if "document_canonical_sha256" in row.keys()
            else "canonical_sha256"
        )
        if content_sha256(text) != str(row[digest_key]) or len(text) != int(
            row["canonical_codepoints"]
        ):
            raise _error("source_asset_hash_mismatch", "来源 canonical 资产校验失败")
        return text

    def _bind(
        self,
        model_quote: str,
        paragraphs: tuple[SourceParagraph, ...],
        document_id: str,
    ) -> BindingResult:
        return bind_quote(model_quote, paragraphs, document_id)

    def _manual_binding(
        self, parent: sqlite3.Row, binding_ordinal: int, model_quote: str
    ) -> BindingResult:
        bindings = self._verified_bindings(parent)
        selected = next((item for item in bindings if item["ordinal"] == binding_ordinal), None)
        if selected is None:
            raise _error("candidate_binding_not_found", "指定的真实证据候选不存在", 404)
        if selected["source_quote"] != model_quote:
            raise _error(
                "candidate_manual_quote_mismatch",
                "修订后的 model_quote 必须逐字等于所选来源切片",
                422,
            )
        from model_factory.sources.models import BindingCandidate

        candidate = BindingCandidate(
            document_id=str(parent["document_id"]),
            paragraph_id=str(selected["paragraph_id"]),
            char_start=int(selected["char_start"]),
            char_end=int(selected["char_end"]),
            source_quote=str(selected["source_quote"]),
            source_quote_sha256=str(selected["quote_sha256"]),
            model_quote=model_quote,
            method="exact",
            score=1.0,
            requires_human_selection=False,
        )
        return BindingResult("manual", model_quote, (candidate,))  # type: ignore[arg-type]

    def _insert_bindings(self, candidate_id: str, model_quote: str, binding: BindingResult) -> None:
        for ordinal, candidate in enumerate(binding.candidates, 1):
            method = "manual" if binding.status == "manual" else candidate.method
            self.connection.execute(
                """
                INSERT INTO mf_atom_binding(
                    id, candidate_id, ordinal, paragraph_id, char_start, char_end,
                    quote_sha256, model_quote_sha256, method, score,
                    requires_human_selection
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"atom-binding-{uuid.uuid4().hex}",
                    candidate_id,
                    ordinal,
                    candidate.paragraph_id,
                    candidate.char_start,
                    candidate.char_end,
                    candidate.source_quote_sha256,
                    content_sha256(model_quote),
                    method,
                    candidate.score,
                    int(candidate.requires_human_selection),
                ),
            )

    def _verified_bindings(self, candidate: sqlite3.Row) -> list[dict[str, Any]]:
        payload = self._candidate_payload(candidate)
        text = self._source_text_for_document(str(candidate["document_id"]))
        results: list[dict[str, Any]] = []
        for binding in self.connection.execute(
            """
            SELECT b.*, p.document_id AS paragraph_document_id,
                   p.char_start AS paragraph_start, p.char_end AS paragraph_end
            FROM mf_atom_binding b
            JOIN mf_source_paragraph p ON p.id = b.paragraph_id
            WHERE b.candidate_id = ? ORDER BY b.ordinal
            """,
            (candidate["id"],),
        ):
            start, end = int(binding["char_start"]), int(binding["char_end"])
            paragraph_start = int(binding["paragraph_start"])
            paragraph_end = int(binding["paragraph_end"])
            source_quote = text[start:end]
            if (
                str(binding["paragraph_document_id"]) != str(candidate["document_id"])
                or not paragraph_start <= start <= end <= paragraph_end
                or content_sha256(source_quote) != str(binding["quote_sha256"])
                or content_sha256(payload.model_quote) != str(binding["model_quote_sha256"])
            ):
                raise _error("candidate_binding_verification_failed", "候选证据切片复验失败")
            if (
                str(binding["method"]) in {"exact", "manual"}
                and source_quote != payload.model_quote
            ):
                raise _error(
                    "candidate_binding_verification_failed",
                    "候选逐字证据与模型引文不一致",
                )
            item = _row(binding)
            item.pop("paragraph_document_id", None)
            item.pop("paragraph_start", None)
            item.pop("paragraph_end", None)
            item["document_id"] = str(candidate["document_id"])
            item["requires_human_selection"] = bool(item["requires_human_selection"])
            item["source_quote"] = source_quote
            results.append(item)
        status = str(candidate["binding_status"])
        if (
            (status in {"exact_unique", "manual"} and len(results) != 1)
            or (status == "exact_ambiguous" and len(results) < 2)
            or (status == "not_found" and results)
        ):
            raise _error("candidate_binding_cardinality_invalid", "候选证据数量与绑定状态不一致")
        return results

    def _source_text_for_document(self, document_id: str) -> str:
        row = self.connection.execute(
            """
            SELECT canonical_asset_relpath, canonical_sha256, canonical_codepoints
            FROM mf_source_document WHERE id = ?
            """,
            (document_id,),
        ).fetchone()
        if row is None:
            raise _error("source_document_not_found", "来源文档不存在", 404)
        return self._canonical_source_text(row)

    # ------------------------------------------------------------------
    # Row/asset helpers

    def _decode_response(
        self, raw_response: Any
    ) -> tuple[bytes, BookAtomCandidateResponse | None, str | None, Any]:
        if isinstance(raw_response, str):
            raw = raw_response.encode("utf-8")
            try:
                value = json.loads(raw_response)
            except json.JSONDecodeError as error:
                return (
                    raw,
                    None,
                    "candidate_response_json_invalid",
                    {"line": error.lineno, "column": error.colno, "message": error.msg},
                )
        else:
            try:
                raw = canonical_json_bytes(raw_response)
            except (TypeError, ValueError) as error:
                raise _error(
                    "candidate_response_not_json", "候选响应不是可持久化 JSON", 422
                ) from error
            value = raw_response
        try:
            return raw, BookAtomCandidateResponse.model_validate(value), None, None
        except ValidationError as error:
            return raw, None, "candidate_response_schema_invalid", _validation_diagnostics(error)

    def _insert_failed_attempt(
        self,
        *,
        attempt_id: str,
        project_id: str,
        document_id: str,
        chunk_id: str,
        origin: str,
        model_ref: str,
        raw_asset: CandidateAsset,
        error_code: str,
        diagnostics: Any,
    ) -> None:
        with _atomic(self.connection):
            if self._return_existing_attempt(
                attempt_id=attempt_id,
                project_id=project_id,
                document_id=document_id,
                chunk_id=chunk_id,
                origin=origin,
                model_ref=model_ref,
                raw_sha256=raw_asset.sha256,
            ):
                return
            self.connection.execute(
                """
                INSERT INTO mf_atom_attempt(
                    id, project_id, document_id, chunk_id, origin, model_ref,
                    raw_asset_relpath, raw_sha256, raw_byte_count,
                    parsed_asset_relpath, parsed_sha256, parsed_byte_count,
                    state, parse_error_code, parse_error_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL,
                          'parse_failed', ?, ?)
                """,
                (
                    attempt_id,
                    project_id,
                    document_id,
                    chunk_id,
                    origin,
                    model_ref,
                    raw_asset.relpath,
                    raw_asset.sha256,
                    raw_asset.byte_count,
                    error_code,
                    _json(diagnostics),
                ),
            )

    def _return_existing_attempt(
        self,
        *,
        attempt_id: str,
        project_id: str,
        document_id: str,
        chunk_id: str,
        origin: str,
        model_ref: str,
        raw_sha256: str,
    ) -> bool:
        existing = self.connection.execute(
            "SELECT * FROM mf_atom_attempt WHERE id = ?", (attempt_id,)
        ).fetchone()
        if existing is None:
            return False
        fingerprint = (
            project_id,
            document_id,
            chunk_id,
            origin,
            model_ref,
            raw_sha256,
        )
        stored = tuple(
            str(existing[key])
            for key in (
                "project_id",
                "document_id",
                "chunk_id",
                "origin",
                "model_ref",
                "raw_sha256",
            )
        )
        if stored != fingerprint:
            raise _error(
                "candidate_attempt_idempotency_conflict",
                "候选 attempt ID 已绑定到不同输入",
                409,
                attempt_id=attempt_id,
            )
        return True

    def _attempt_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        result = _row(row)
        raw = self.assets.read(
            CandidateAsset(
                str(row["raw_asset_relpath"]), str(row["raw_sha256"]), int(row["raw_byte_count"])
            )
        )
        try:
            result["raw_response"] = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise _error("candidate_raw_asset_invalid", "候选 raw 资产不是 UTF-8") from error
        result["parsed_response"] = None
        if row["parsed_asset_relpath"] is not None:
            parsed = self.assets.read(
                CandidateAsset(
                    str(row["parsed_asset_relpath"]),
                    str(row["parsed_sha256"]),
                    int(row["parsed_byte_count"]),
                )
            )
            try:
                result["parsed_response"] = json.loads(parsed.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise _error(
                    "candidate_parsed_asset_invalid", "候选 parsed 资产不是有效 JSON"
                ) from error
        result["parse_error"] = (
            json.loads(str(row["parse_error_json"]))
            if row["parse_error_code"] is not None
            else None
        )
        result.pop("parse_error_json", None)
        return result

    def _candidate(self, candidate_id: str) -> sqlite3.Row:
        row = self.connection.execute(
            "SELECT * FROM mf_atom_candidate WHERE id = ?", (candidate_id,)
        ).fetchone()
        if row is None:
            raise _error("candidate_not_found", "候选不存在", 404)
        return row

    def _candidate_payload(self, row: sqlite3.Row) -> BookAtomCandidateItem:
        raw = self.assets.read(
            CandidateAsset(
                str(row["payload_asset_relpath"]),
                str(row["payload_sha256"]),
                int(row["payload_byte_count"]),
            )
        )
        try:
            return BookAtomCandidateItem.model_validate_json(raw)
        except ValidationError as error:
            raise _error("candidate_payload_invalid", "候选 payload 资产不符合冻结契约") from error

    def _candidate_summary(self, row: sqlite3.Row) -> dict[str, Any]:
        result = _row(row)
        payload = self._candidate_payload(row)
        result["title"] = payload.title
        result["atom_kind"] = payload.atom_kind
        result["model_quote"] = payload.model_quote
        result["is_current"] = (
            self.connection.execute(
                "SELECT id FROM mf_atom_candidate WHERE root_id = ? "
                "ORDER BY revision_no DESC LIMIT 1",
                (row["root_id"],),
            ).fetchone()["id"]
            == row["id"]
        )
        return result

    def _decision_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return _row(row)

    def _require_current(self, row: sqlite3.Row) -> None:
        current = self.connection.execute(
            "SELECT id FROM mf_atom_candidate WHERE root_id = ? ORDER BY revision_no DESC LIMIT 1",
            (row["root_id"],),
        ).fetchone()
        if current is None or str(current["id"]) != str(row["id"]):
            raise _error("candidate_revision_stale", "只能操作当前最新 candidate revision", 409)

    def _require_accept_evidence(self, row: sqlite3.Row) -> None:
        status = str(row["binding_status"])
        if status not in {"exact_unique", "manual"}:
            raise _error(
                "candidate_not_accept_ready",
                "只有 exact_unique 或人工选择后 manual/resolved 的候选可以接受",
                409,
                binding_status=status,
            )
        bindings = self._verified_bindings(row)
        if len(bindings) != 1 or bindings[0]["requires_human_selection"]:
            raise _error("candidate_not_accept_ready", "候选缺少唯一且已复验的真实证据", 409)
