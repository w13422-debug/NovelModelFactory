from __future__ import annotations

import json
import math
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from pydantic import ValidationError

from model_factory.autodl.credentials import CredentialStore
from model_factory.candidates.models import BookAtomCandidateResponse
from model_factory.candidates.service import CandidateService
from model_factory.partitions.service import get_partition_plan
from model_factory.projects.service import get_project
from model_factory.provenance import canonical_json_bytes, content_sha256

from .assets import TeacherAsset, TeacherAssetStore
from .errors import TeacherError
from .models import (
    ClassificationReview,
    DistillationBatchRequest,
    FinalJudgeReview,
    ProviderProfileRequest,
    QuoteSupportReview,
    RoleBindingRequest,
    TeacherProfileRequest,
)
from .provider import ClientFactory, complete_json, discover_models, validated_base_url


PROMPT_PATH = (
    Path(__file__).resolve().parents[1] / "mf0" / "prompts" / "book-atom-extraction.v2.txt"
)
SCHEMA_PATH = (
    Path(__file__).resolve().parents[1] / "mf0" / "config" / "book-atom-candidate.v1.schema.json"
)
POLICY = {
    "schema": "model-factory-mf3-risk-policy/v1",
    "human_authority": "human_local",
    "risk": ["low", "medium", "high"],
}
VALIDATORS = {
    "schema": "model-factory-mf3-validator-bundle/v1",
    "validators": ["strict_schema", "closed_world_exact_quote", "source_identity"],
}

DIFFICULT_SAMPLE_INSTRUCTIONS = (
    "\n\n困难样本生成附加要求：重点检查长章节、跨段边界、无可提取原子的空样本，"
    "以及重复或相互冲突的叙述。仍须遵守同一 book-atom-candidate/v1 严格结构；"
    "model_quote 只能逐字复制单个输入段落中的连续原文，禁止跨段拼接、改写或伪造引用；"
    "没有可靠逐字证据时必须返回空 items，不得为了构造困难样本而补充原文之外的事实。"
)

REVIEW_MODELS = {
    "quote_verifier": QuoteSupportReview,
    "classification_reviewer": ClassificationReview,
    "final_judge": FinalJudgeReview,
}
RISK_REASON_ORDER = (
    "binding_not_exact_unique",
    "deterministic_validator_failed",
    "reviewer_disagree",
    "reviewer_uncertain",
    "observation_conflict",
    "interpretation_uncertain",
    "interpretation_conflict",
    "atom_kind_other",
)


def score_candidate_risk(
    candidate: dict[str, Any], review_receipts: list[dict[str, Any]]
) -> tuple[str, list[str], bool]:
    """Versioned deterministic MF-3 review priority; it never grants approval."""
    reasons: set[str] = set()
    if candidate["binding_status"] != "exact_unique":
        reasons.add("binding_not_exact_unique")
    if candidate.get("deterministic_failed"):
        reasons.add("deterministic_validator_failed")
    verdicts = {str(receipt["verdict"]) for receipt in review_receipts}
    if "disagree" in verdicts:
        reasons.add("reviewer_disagree")
    if "uncertain" in verdicts or "needs_human" in verdicts:
        reasons.add("reviewer_uncertain")
    payload = candidate["payload"]
    if payload["observation_confidence"] == "conflict":
        reasons.add("observation_conflict")
    if payload["interpretation_confidence"] == "uncertain":
        reasons.add("interpretation_uncertain")
    if payload["interpretation_confidence"] == "conflict":
        reasons.add("interpretation_conflict")
    if payload["atom_kind"] == "other":
        reasons.add("atom_kind_other")
    hard = reasons & {
        "binding_not_exact_unique",
        "deterministic_validator_failed",
        "reviewer_disagree",
        "reviewer_uncertain",
        "observation_conflict",
    }
    risk = "high" if hard else "medium" if reasons else "low"
    ordered = [reason for reason in RISK_REASON_ORDER if reason in reasons]
    return risk, ordered, bool(hard)


@contextmanager
def _atomic(connection: sqlite3.Connection) -> Iterator[None]:
    nested = connection.in_transaction
    savepoint = f"mf3_{uuid.uuid4().hex}"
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


def _row(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def _required_row(
    connection: sqlite3.Connection,
    table: str,
    identifier: str,
    code: str,
    message: str,
) -> sqlite3.Row:
    row = connection.execute(f"SELECT * FROM {table} WHERE id = ?", (identifier,)).fetchone()
    if row is None:
        raise TeacherError(code, message, status_code=404)
    return row


def _public_provider(row: sqlite3.Row) -> dict[str, Any]:
    result = _row(row)
    result["has_credential"] = bool(result.pop("credential_ref"))
    result["config"] = json.loads(result.pop("config_json"))
    return result


class TeacherService:
    """MF-3 persistence and execution boundary."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        data_home: Path,
        credentials: CredentialStore,
        *,
        client_factory: ClientFactory | None = None,
    ) -> None:
        self.connection = connection
        self.data_home = data_home.expanduser().resolve()
        self.credentials = credentials
        self.assets = TeacherAssetStore(self.data_home)
        self.client_factory = client_factory

    # -------------------------------------------------------------- providers

    def create_provider(self, payload: ProviderProfileRequest) -> dict[str, Any]:
        provider_id = f"provider-{uuid.uuid4().hex}"
        base_url = validated_base_url(payload.kind, payload.base_url or None)
        config = {"protocol": "openai-compatible/v1"}
        credential_ref = ""
        secret = payload.api_key.get_secret_value() if payload.api_key else ""
        if payload.kind != "ollama" and not secret:
            raise TeacherError(
                "provider_credential_required", "远程 Provider 必须提供 API Key", status_code=422
            )
        if secret:
            credential_ref = self.credentials.put(f"provider/{provider_id}", secret)
        try:
            self.connection.execute(
                """
                INSERT INTO mf_provider_profile(
                    id, name, kind, deployment, base_url, credential_ref,
                    config_json, config_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    provider_id,
                    payload.name.strip(),
                    payload.kind,
                    payload.deployment,
                    base_url,
                    credential_ref,
                    canonical_json_bytes(config).decode("utf-8"),
                    content_sha256(canonical_json_bytes(config)),
                ),
            )
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            if credential_ref:
                self.credentials.delete(credential_ref)
            raise
        return self.get_provider(provider_id)

    def get_provider(self, provider_id: str) -> dict[str, Any]:
        return _public_provider(
            _required_row(
                self.connection,
                "mf_provider_profile",
                provider_id,
                "provider_not_found",
                "Provider 配置不存在",
            )
        )

    def list_providers(self) -> list[dict[str, Any]]:
        return [
            _public_provider(row)
            for row in self.connection.execute(
                "SELECT * FROM mf_provider_profile ORDER BY created_at, id"
            )
        ]

    def discover_provider_models(self, provider_id: str, transient_key: str = "") -> dict[str, Any]:
        provider = _required_row(
            self.connection,
            "mf_provider_profile",
            provider_id,
            "provider_not_found",
            "Provider 配置不存在",
        )
        if not int(provider["enabled"]):
            raise TeacherError("provider_disabled", "Provider 配置已禁用")
        key = transient_key
        if not key and provider["credential_ref"]:
            key = self.credentials.get(str(provider["credential_ref"]))
        discovered = discover_models(
            str(provider["kind"]),
            str(provider["base_url"]),
            key,
            client_factory=self.client_factory,
        )
        raw_asset = self.assets.write_bytes("catalog", discovered.raw_body)
        models_json = canonical_json_bytes(list(discovered.models)).decode("utf-8")
        snapshot_id = f"model-snapshot-{uuid.uuid4().hex}"
        # Snapshot identity includes the mutable provider revision and the
        # resolved base URL; a later profile edit cannot rewrite old teachers.
        try:
            self.connection.execute(
                """
                INSERT INTO mf_provider_model_snapshot(
                    id, provider_profile_id, provider_revision, resolved_base_url,
                    models_json, models_sha256, raw_asset_relpath, raw_sha256,
                    raw_byte_count, discovered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                """,
                (
                    snapshot_id,
                    provider_id,
                    int(provider["revision"]),
                    discovered.base_url,
                    models_json,
                    content_sha256(models_json),
                    raw_asset.relpath,
                    raw_asset.sha256,
                    raw_asset.byte_count,
                ),
            )
            self.connection.commit()
        except sqlite3.IntegrityError:
            self.connection.rollback()
            existing = self.connection.execute(
                """
                SELECT id FROM mf_provider_model_snapshot
                WHERE provider_profile_id = ? AND raw_sha256 = ?
                """,
                (provider_id, raw_asset.sha256),
            ).fetchone()
            if existing is None:
                raise
            snapshot_id = str(existing["id"])
        return self.get_model_snapshot(snapshot_id)

    def get_model_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        row = _required_row(
            self.connection,
            "mf_provider_model_snapshot",
            snapshot_id,
            "provider_model_snapshot_not_found",
            "模型目录快照不存在",
        )
        result = _row(row)
        result["models"] = json.loads(result.pop("models_json"))
        return result

    # --------------------------------------------------------------- teachers

    def create_teacher(self, payload: TeacherProfileRequest) -> dict[str, Any]:
        provider = _required_row(
            self.connection,
            "mf_provider_profile",
            payload.provider_profile_id,
            "provider_not_found",
            "Provider 配置不存在",
        )
        snapshot = _required_row(
            self.connection,
            "mf_provider_model_snapshot",
            payload.model_snapshot_id,
            "provider_model_snapshot_not_found",
            "模型目录快照不存在",
        )
        if str(snapshot["provider_profile_id"]) != payload.provider_profile_id:
            raise TeacherError("teacher_snapshot_provider_mismatch", "模型快照不属于该 Provider")
        models = json.loads(str(snapshot["models_json"]))
        resolved = next(
            (item for item in models if item.casefold() == payload.requested_model.casefold()),
            None,
        )
        if resolved is None:
            raise TeacherError(
                "teacher_model_not_in_snapshot", "指定模型不在冻结目录快照中", status_code=422
            )
        if not int(provider["enabled"]):
            raise TeacherError("provider_disabled", "Provider 配置已禁用")
        params = {
            "temperature": payload.temperature,
            "max_output_tokens": payload.max_output_tokens,
            "response_format": "json_object",
        }
        teacher_id = f"teacher-{uuid.uuid4().hex}"
        self.connection.execute(
            """
            INSERT INTO mf_teacher_profile(
                id, provider_profile_id, model_snapshot_id, requested_model,
                resolved_model, model_revision, model_family, params_json, params_sha256
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                teacher_id,
                payload.provider_profile_id,
                payload.model_snapshot_id,
                payload.requested_model,
                resolved,
                payload.model_revision,
                payload.model_family.strip(),
                canonical_json_bytes(params).decode("utf-8"),
                content_sha256(canonical_json_bytes(params)),
            ),
        )
        self.connection.commit()
        return self.get_teacher(teacher_id)

    def get_teacher(self, teacher_id: str) -> dict[str, Any]:
        row = _required_row(
            self.connection,
            "mf_teacher_profile",
            teacher_id,
            "teacher_not_found",
            "教师配置不存在",
        )
        result = _row(row)
        result["params"] = json.loads(result.pop("params_json"))
        return result

    def list_teachers(self) -> list[dict[str, Any]]:
        return [
            self.get_teacher(str(row["id"]))
            for row in self.connection.execute(
                "SELECT id FROM mf_teacher_profile ORDER BY created_at, id"
            )
        ]

    # ---------------------------------------------------------------- batches

    def create_batch(self, project_id: str, payload: DistillationBatchRequest) -> dict[str, Any]:
        get_project(self.connection, project_id)
        plan = get_partition_plan(self.connection, payload.partition_plan_id)
        if plan["project_id"] != project_id or plan["state"] != "frozen":
            raise TeacherError("batch_partition_invalid", "蒸馏批次必须绑定本项目的冻结作品分区")
        required_partition = {
            "train_candidate": "train",
            "validation_candidate": "validation",
        }[payload.purpose]
        works = [
            item["work_id"]
            for item in plan["assignments"]
            if item["partition"] == required_partition
        ]
        if not works:
            raise TeacherError("batch_partition_empty", "目标分区没有可蒸馏作品", status_code=422)
        scope = {
            "partition_plan_id": plan["id"],
            "partition_root_sha256": plan["root_sha256"],
            "purpose": payload.purpose,
            "work_ids": sorted(works),
        }
        pricing = {
            "currency": payload.budget_currency,
            "input_cost_micros_per_million": payload.input_cost_micros_per_million,
            "output_cost_micros_per_million": payload.output_cost_micros_per_million,
        }
        prompt_sha = content_sha256(PROMPT_PATH.read_bytes())
        schema_sha = content_sha256(SCHEMA_PATH.read_bytes())
        policy_sha = content_sha256(canonical_json_bytes(POLICY))
        validator_sha = content_sha256(canonical_json_bytes(VALIDATORS))
        batch_id = f"distillation-batch-{uuid.uuid4().hex}"
        self.connection.execute(
            """
            INSERT INTO mf_distillation_batch(
                id, project_id, partition_plan_id, purpose, dataset_scope_sha256,
                prompt_bundle_sha256, schema_sha256, policy_sha256,
                validator_bundle_sha256, max_calls, max_input_tokens,
                max_output_tokens, max_cost_micros, budget_currency,
                pricing_json, pricing_snapshot_sha256, max_attempts_per_cell
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_id,
                project_id,
                payload.partition_plan_id,
                payload.purpose,
                content_sha256(canonical_json_bytes(scope)),
                prompt_sha,
                schema_sha,
                policy_sha,
                validator_sha,
                payload.max_calls,
                payload.max_input_tokens,
                payload.max_output_tokens,
                payload.max_cost_micros,
                payload.budget_currency,
                canonical_json_bytes(pricing).decode("utf-8"),
                content_sha256(canonical_json_bytes(pricing)),
                payload.max_attempts_per_cell,
            ),
        )
        self.connection.commit()
        return self.get_batch(batch_id)

    def add_role_binding(self, batch_id: str, payload: RoleBindingRequest) -> dict[str, Any]:
        batch = self._batch_row(batch_id)
        if str(batch["state"]) != "draft":
            raise TeacherError("batch_not_draft", "只有草稿批次可以绑定教师")
        self.get_teacher(payload.teacher_profile_id)
        prompt_id = f"book-atom-extraction/{payload.role}/v1"
        prompt_sha = content_sha256(
            canonical_json_bytes(
                {
                    "base_prompt_sha256": content_sha256(PROMPT_PATH.read_bytes()),
                    "role": payload.role,
                    "prompt_id": prompt_id,
                }
            )
        )
        binding_id = f"teacher-role-{uuid.uuid4().hex}"
        self.connection.execute(
            """
            INSERT INTO mf_teacher_role_binding(
                id, batch_id, teacher_profile_id, role, prompt_id,
                prompt_sha256, ordinal, required
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                binding_id,
                batch_id,
                payload.teacher_profile_id,
                payload.role,
                prompt_id,
                prompt_sha,
                payload.ordinal,
                1 if payload.required else 0,
            ),
        )
        self.connection.commit()
        return _row(
            _required_row(
                self.connection,
                "mf_teacher_role_binding",
                binding_id,
                "role_binding_not_found",
                "教师角色绑定不存在",
            )
        )

    def transition_batch(
        self,
        batch_id: str,
        *,
        expected_revision: int,
        action: str,
        confirmation: str,
    ) -> dict[str, Any]:
        row = self._batch_row(batch_id)
        transitions = {
            ("draft", "freeze"): ("frozen", "freeze-distillation-batch"),
            ("frozen", "start"): ("running", ""),
            ("running", "pause"): ("paused", ""),
            ("paused", "resume"): ("running", ""),
            ("draft", "cancel"): ("cancelled", "cancel-distillation-batch"),
            ("frozen", "cancel"): ("cancelled", "cancel-distillation-batch"),
            ("running", "cancel"): ("cancelled", "cancel-distillation-batch"),
            ("paused", "cancel"): ("cancelled", "cancel-distillation-batch"),
        }
        try:
            next_state, expected_confirmation = transitions[(str(row["state"]), action)]
        except KeyError as error:
            raise TeacherError("batch_transition_invalid", "当前批次状态不允许该操作") from error
        if expected_confirmation and confirmation != expected_confirmation:
            raise TeacherError(
                "batch_confirmation_invalid", "批次操作需要明确确认", status_code=422
            )
        with _atomic(self.connection):
            changed = self.connection.execute(
                """
                UPDATE mf_distillation_batch
                SET state = ?, revision = revision + 1,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ? AND revision = ?
                """,
                (next_state, batch_id, expected_revision),
            ).rowcount
        if changed != 1:
            self.connection.rollback()
            raise TeacherError("batch_revision_conflict", "批次状态已变化，请刷新后重试")
        return self.get_batch(batch_id)

    def _batch_row(self, batch_id: str) -> sqlite3.Row:
        return _required_row(
            self.connection,
            "mf_distillation_batch",
            batch_id,
            "batch_not_found",
            "蒸馏批次不存在",
        )

    def get_batch(self, batch_id: str) -> dict[str, Any]:
        result = _row(self._batch_row(batch_id))
        result["pricing"] = json.loads(result.pop("pricing_json"))
        result["role_bindings"] = [
            _row(row)
            for row in self.connection.execute(
                """
                SELECT * FROM mf_teacher_role_binding
                WHERE batch_id = ? ORDER BY role, ordinal, id
                """,
                (batch_id,),
            )
        ]
        result["attempts"] = [
            self._attempt_dict(row)
            for row in self.connection.execute(
                """
                SELECT * FROM mf_distillation_attempt
                WHERE batch_id = ? ORDER BY created_at DESC, id DESC
                """,
                (batch_id,),
            )
        ]
        result["budget"] = self._budget_summary(batch_id)
        result["worklist"] = [
            _row(row)
            for row in self.connection.execute(
                "SELECT * FROM mf_distillation_batch_chunk WHERE batch_id=? ORDER BY ordinal",
                (batch_id,),
            )
        ]
        return result

    def list_batches(self, project_id: str) -> list[dict[str, Any]]:
        get_project(self.connection, project_id)
        return [
            self.get_batch(str(row["id"]))
            for row in self.connection.execute(
                """
            SELECT id FROM mf_distillation_batch
            WHERE project_id = ? ORDER BY created_at DESC, id DESC
            """,
                (project_id,),
            )
        ]

    # -------------------------------------------------------------- execution

    def generate_chunk(
        self,
        batch_id: str,
        *,
        chunk_id: str,
        role_binding_id: str,
        request_id: str | None,
    ) -> dict[str, Any]:
        batch = self._batch_row(batch_id)
        binding = _required_row(
            self.connection,
            "mf_teacher_role_binding",
            role_binding_id,
            "role_binding_not_found",
            "教师角色绑定不存在",
        )
        role = str(binding["role"])
        if str(binding["batch_id"]) != batch_id or role not in {
            "candidate_generator",
            "difficult_sample_generator",
        }:
            raise TeacherError("role_binding_not_generator", "该角色绑定不是候选生成教师")
        frozen_cell = self.connection.execute(
            "SELECT 1 FROM mf_distillation_batch_chunk "
            "WHERE batch_id=? AND chunk_id=? AND generator_role_binding_id=?",
            (batch_id, chunk_id, role_binding_id),
        ).fetchone()
        if frozen_cell is None:
            raise TeacherError(
                "generation_cell_not_in_frozen_worklist",
                "该生成教师与来源 chunk 不属于批次冻结工作清单",
                status_code=409,
            )
        teacher = _required_row(
            self.connection,
            "mf_teacher_profile",
            str(binding["teacher_profile_id"]),
            "teacher_not_found",
            "教师配置不存在",
        )
        provider = _required_row(
            self.connection,
            "mf_provider_profile",
            str(teacher["provider_profile_id"]),
            "provider_not_found",
            "Provider 配置不存在",
        )
        snapshot = _required_row(
            self.connection,
            "mf_provider_model_snapshot",
            str(teacher["model_snapshot_id"]),
            "provider_model_snapshot_not_found",
            "模型目录快照不存在",
        )
        if str(snapshot["provider_profile_id"]) != str(provider["id"]):
            raise TeacherError(
                "teacher_snapshot_provider_mismatch", "教师冻结模型快照不属于该 Provider"
            )
        if not int(teacher["enabled"]) or not int(provider["enabled"]):
            raise TeacherError("teacher_disabled", "教师或 Provider 已禁用")
        chunk, prompt_input = self._chunk_prompt(str(batch["project_id"]), chunk_id)
        prompt = PROMPT_PATH.read_text(encoding="utf-8")
        if role == "difficult_sample_generator":
            prompt += DIFFICULT_SAMPLE_INSTRUCTIONS
        messages = [
            {"role": "system", "content": prompt},
            {"role": "user", "content": json.dumps(prompt_input, ensure_ascii=False)},
        ]
        params = json.loads(str(teacher["params_json"]))
        request_payload = {
            "schema": "model-factory-mf3-teacher-request/v1",
            "batch_id": batch_id,
            "role_binding_id": role_binding_id,
            "role": role,
            "teacher_profile_id": teacher["id"],
            "model": teacher["resolved_model"],
            "messages": messages,
            "params": params,
        }
        request_asset = self.assets.write_json("request", request_payload)
        stable_request_id = request_id or f"teacher-request-{uuid.uuid4().hex}"
        input_estimate = self._estimate_tokens(messages)
        max_output = int(params["max_output_tokens"])
        reserve_cost = self._estimate_cost(batch, input_estimate, max_output)
        source_sha = str(chunk["document_canonical_sha256"])
        chunk_plan_sha = content_sha256(
            canonical_json_bytes(
                {
                    "chunk_plan_id": chunk["chunk_plan_id"],
                    "chunk_id": chunk_id,
                    "source_slice_sha256": chunk["source_slice_sha256"],
                }
            )
        )
        existing = self._request_attempt(stable_request_id)
        if existing is not None:
            self._require_same_request(
                existing,
                batch_id=batch_id,
                role_binding_id=role_binding_id,
                chunk_id=chunk_id,
                request_sha256=request_asset.sha256,
            )
            return self._resume_attempt(
                existing,
                batch=batch,
                chunk=chunk,
                reserved=(input_estimate, max_output, reserve_cost),
            )
        if str(batch["state"]) != "running":
            raise TeacherError("batch_not_running", "只有运行中的批次可以生成教师响应")

        attempt_id = f"distillation-attempt-{uuid.uuid4().hex}"
        try:
            with _atomic(self.connection):
                raced = self._request_attempt(stable_request_id)
                if raced is not None:
                    self._require_same_request(
                        raced,
                        batch_id=batch_id,
                        role_binding_id=role_binding_id,
                        chunk_id=chunk_id,
                        request_sha256=request_asset.sha256,
                    )
                    attempt_id = str(raced["id"])
                    return self._resume_attempt(
                        raced,
                        batch=batch,
                        chunk=chunk,
                        reserved=(input_estimate, max_output, reserve_cost),
                    )
                attempt_no, retry_of = self._next_attempt_identity(
                    batch, role_binding_id=role_binding_id, chunk_id=chunk_id
                )
                self.connection.execute(
                    """
                    INSERT INTO mf_distillation_attempt(
                        id, batch_id, role_binding_id, teacher_profile_id, chunk_id,
                        attempt_no, retry_of_attempt_id, request_id, request_asset_relpath,
                        request_sha256, request_byte_count, resolved_model, model_revision,
                        source_sha256, chunk_plan_sha256, prompt_sha256, schema_sha256,
                        params_sha256
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        attempt_id,
                        batch_id,
                        role_binding_id,
                        teacher["id"],
                        chunk_id,
                        attempt_no,
                        retry_of,
                        stable_request_id,
                        request_asset.relpath,
                        request_asset.sha256,
                        request_asset.byte_count,
                        teacher["resolved_model"],
                        teacher["model_revision"],
                        source_sha,
                        chunk_plan_sha,
                        binding["prompt_sha256"],
                        batch["schema_sha256"],
                        teacher["params_sha256"],
                    ),
                )
                self.connection.execute(
                    """
                    UPDATE mf_distillation_attempt SET state = 'reserved', revision = 2
                    WHERE id = ? AND state = 'queued' AND revision = 1
                    """,
                    (attempt_id,),
                )
                self.connection.execute(
                    """
                    INSERT INTO mf_distillation_budget_event(
                        id, batch_id, attempt_id, event, calls, input_tokens,
                        output_tokens, cost_micros, currency, pricing_snapshot_sha256
                    ) VALUES (?, ?, ?, 'reserve', 1, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"budget-{uuid.uuid4().hex}",
                        batch_id,
                        attempt_id,
                        input_estimate,
                        max_output,
                        reserve_cost,
                        batch["budget_currency"],
                        batch["pricing_snapshot_sha256"],
                    ),
                )
                self.connection.execute(
                    """
                    UPDATE mf_distillation_attempt
                    SET state = 'running', revision = 3,
                        started_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    WHERE id = ? AND state = 'reserved' AND revision = 2
                    """,
                    (attempt_id,),
                )
        except sqlite3.IntegrityError as error:
            if "budget" in str(error):
                self._mark_budget_exhausted(batch_id)
                raise TeacherError(
                    "batch_budget_exhausted", "批次预算不足，未发出教师请求"
                ) from error
            raise
        key = (
            self.credentials.get(str(provider["credential_ref"]))
            if provider["credential_ref"]
            else ""
        )
        failure_stage = "provider"
        actual = (input_estimate, max_output, reserve_cost)
        try:
            result = complete_json(
                base_url=str(snapshot["resolved_base_url"]),
                api_key=key,
                model=str(teacher["resolved_model"]),
                messages=messages,
                temperature=float(params["temperature"]),
                max_output_tokens=max_output,
                client_factory=self.client_factory,
            )
            raw_asset = self.assets.write_bytes("raw", result.raw_body)
            parsed_asset = self.assets.write_bytes("parsed", result.content.encode("utf-8"))
            actual_input = (
                result.input_tokens if result.input_tokens is not None else input_estimate
            )
            actual_output = result.output_tokens if result.output_tokens is not None else max_output
            actual_cost = self._estimate_cost(batch, actual_input, actual_output)
            actual = (actual_input, actual_output, actual_cost)

            failure_stage = "parse"
            try:
                decoded_json = json.loads(result.content)
            except json.JSONDecodeError as error:
                self._record_provider_receipt(
                    attempt_id,
                    batch=batch,
                    result=result,
                    raw_asset=raw_asset,
                    parsed_asset=parsed_asset,
                    filtered_asset=None,
                    parse_status="failed",
                    validation_status="not_run",
                    actual=actual,
                )
                raise TeacherError(
                    "teacher_candidate_json_invalid",
                    "教师正文不是有效候选 JSON",
                    status_code=502,
                ) from error

            failure_stage = "validation"
            try:
                decoded = BookAtomCandidateResponse.model_validate(decoded_json)
            except ValidationError as error:
                self._record_provider_receipt(
                    attempt_id,
                    batch=batch,
                    result=result,
                    raw_asset=raw_asset,
                    parsed_asset=parsed_asset,
                    filtered_asset=None,
                    parse_status="passed",
                    validation_status="failed",
                    actual=actual,
                )
                raise TeacherError(
                    "teacher_candidate_schema_invalid",
                    "教师候选未通过严格 schema 校验",
                    status_code=502,
                    details={"diagnostic_count": len(error.errors(include_url=False))},
                ) from error

            filtered_asset = self.assets.write_bytes(
                "filtered", canonical_json_bytes(decoded.model_dump(by_alias=True))
            )
            self._record_provider_receipt(
                attempt_id,
                batch=batch,
                result=result,
                raw_asset=raw_asset,
                parsed_asset=parsed_asset,
                filtered_asset=filtered_asset,
                parse_status="passed",
                validation_status="passed",
                actual=actual,
            )
            failure_stage = "candidate_import"
            self._finalize_generator_attempt(
                attempt_id,
                batch=batch,
                chunk=chunk,
                filtered_asset=filtered_asset,
                actual=actual,
            )
        except BaseException as error:
            row = self.connection.execute(
                "SELECT * FROM mf_distillation_attempt WHERE id = ?", (attempt_id,)
            ).fetchone()
            if row is not None and row["state"] == "running":
                self._persist_failed_attempt(
                    row,
                    batch=batch,
                    failure_stage=failure_stage,
                    error=error,
                    actual=actual,
                )
            raise
        return self.get_attempt(attempt_id)

    def _request_attempt(self, request_id: str) -> sqlite3.Row | None:
        return self.connection.execute(
            "SELECT * FROM mf_distillation_attempt WHERE request_id = ?", (request_id,)
        ).fetchone()

    @staticmethod
    def _require_same_request(
        row: sqlite3.Row,
        *,
        batch_id: str,
        role_binding_id: str,
        chunk_id: str,
        request_sha256: str,
    ) -> None:
        if (
            str(row["batch_id"]) != batch_id
            or str(row["role_binding_id"]) != role_binding_id
            or str(row["chunk_id"]) != chunk_id
            or str(row["request_sha256"]) != request_sha256
        ):
            raise TeacherError(
                "teacher_request_id_conflict",
                "教师 request_id 已绑定到不同请求",
                status_code=409,
            )

    def _next_attempt_identity(
        self,
        batch: sqlite3.Row,
        *,
        role_binding_id: str,
        chunk_id: str,
        review_unit_id: str | None = None,
    ) -> tuple[int, str | None]:
        previous = self.connection.execute(
            """
            SELECT id, state, attempt_no FROM mf_distillation_attempt
            WHERE batch_id = ? AND role_binding_id = ? AND chunk_id = ?
              AND review_unit_id IS ?
            ORDER BY attempt_no DESC LIMIT 1
            """,
            (batch["id"], role_binding_id, chunk_id, review_unit_id),
        ).fetchone()
        attempt_no = 1 if previous is None else int(previous["attempt_no"]) + 1
        if attempt_no > int(batch["max_attempts_per_cell"]):
            raise TeacherError("attempt_limit_reached", "该教师×chunk 已达到最大尝试次数")
        if previous is None:
            return attempt_no, None
        if str(previous["state"]) not in {"failed", "cancelled"}:
            raise TeacherError("attempt_retry_not_allowed", "上一尝试尚未进入可重试终态")
        return attempt_no, str(previous["id"])

    def _resume_attempt(
        self,
        row: sqlite3.Row,
        *,
        batch: sqlite3.Row,
        chunk: sqlite3.Row,
        reserved: tuple[int, int, int],
    ) -> dict[str, Any]:
        if str(row["state"]) != "running" or row["filtered_asset_relpath"] is None:
            return self.get_attempt(str(row["id"]))
        filtered_asset = TeacherAsset(
            str(row["filtered_asset_relpath"]),
            str(row["filtered_sha256"]),
            int(row["filtered_byte_count"]),
        )
        actual = (
            int(row["input_tokens"]) if row["input_tokens"] is not None else reserved[0],
            int(row["output_tokens"]) if row["output_tokens"] is not None else reserved[1],
            int(row["cost_micros"]) if row["cost_micros"] is not None else reserved[2],
        )
        self._finalize_generator_attempt(
            str(row["id"]),
            batch=batch,
            chunk=chunk,
            filtered_asset=filtered_asset,
            actual=actual,
        )
        return self.get_attempt(str(row["id"]))

    def _record_provider_receipt(
        self,
        attempt_id: str,
        *,
        batch: sqlite3.Row,
        result: Any,
        raw_asset: TeacherAsset,
        parsed_asset: TeacherAsset,
        filtered_asset: TeacherAsset | None,
        parse_status: str,
        validation_status: str,
        actual: tuple[int, int, int],
    ) -> None:
        with _atomic(self.connection):
            changed = self.connection.execute(
                """
                UPDATE mf_distillation_attempt
                SET revision = revision + 1, parse_status = ?, validation_status = ?,
                    provider_request_id = ?, raw_asset_relpath = ?, raw_sha256 = ?,
                    raw_byte_count = ?, parsed_asset_relpath = ?, parsed_sha256 = ?,
                    parsed_byte_count = ?, filtered_asset_relpath = ?, filtered_sha256 = ?,
                    filtered_byte_count = ?, input_tokens = ?, output_tokens = ?,
                    cost_micros = ?, cost_currency = ?, latency_ms = ?
                WHERE id = ? AND state = 'running'
                """,
                (
                    parse_status,
                    validation_status,
                    result.provider_request_id,
                    raw_asset.relpath,
                    raw_asset.sha256,
                    raw_asset.byte_count,
                    parsed_asset.relpath,
                    parsed_asset.sha256,
                    parsed_asset.byte_count,
                    filtered_asset.relpath if filtered_asset else None,
                    filtered_asset.sha256 if filtered_asset else None,
                    filtered_asset.byte_count if filtered_asset else None,
                    actual[0],
                    actual[1],
                    actual[2],
                    batch["budget_currency"],
                    result.latency_ms,
                    attempt_id,
                ),
            ).rowcount
            if changed != 1:
                raise TeacherError("attempt_state_conflict", "教师尝试状态已变化")

    def _finalize_generator_attempt(
        self,
        attempt_id: str,
        *,
        batch: sqlite3.Row,
        chunk: sqlite3.Row,
        filtered_asset: TeacherAsset,
        actual: tuple[int, int, int],
    ) -> None:
        filtered = self.assets.read(filtered_asset).decode("utf-8", errors="strict")
        atom_attempt_id = "atom-attempt-" + content_sha256(f"mf3:{attempt_id}")[:32]
        with _atomic(self.connection):
            candidate_attempt = CandidateService(self.connection, self.data_home).import_attempt(
                project_id=str(batch["project_id"]),
                document_id=str(chunk["document_id"]),
                chunk_id=str(chunk["id"]),
                origin="teacher_batch",
                model_ref=str(
                    self.connection.execute(
                        "SELECT resolved_model FROM mf_distillation_attempt WHERE id = ?",
                        (attempt_id,),
                    ).fetchone()[0]
                ),
                raw_response=filtered,
                attempt_id=atom_attempt_id,
            )
            if str(candidate_attempt["state"]) != "bound":
                raise TeacherError(
                    "teacher_candidate_import_failed", "教师候选无法形成 canonical atom attempt"
                )
            link = self.connection.execute(
                """
                SELECT atom_attempt_id FROM mf_distillation_attempt_atom_attempt
                WHERE distillation_attempt_id = ?
                """,
                (attempt_id,),
            ).fetchone()
            if link is None:
                self.connection.execute(
                    """
                    INSERT INTO mf_distillation_attempt_atom_attempt(
                        distillation_attempt_id, atom_attempt_id
                    ) VALUES (?, ?)
                    """,
                    (attempt_id, atom_attempt_id),
                )
            elif str(link["atom_attempt_id"]) != atom_attempt_id:
                raise TeacherError(
                    "teacher_atom_link_conflict", "教师尝试已绑定到不同 atom attempt"
                )
            for candidate in candidate_attempt["candidates"]:
                unit_id = "cross-review-" + content_sha256(f"{batch['id']}:{candidate['id']}")[:32]
                self.connection.execute(
                    """
                    INSERT OR IGNORE INTO mf_cross_review_unit(
                        id,batch_id,target_candidate_id,policy_sha256
                    ) VALUES (?,?,?,?)
                    """,
                    (unit_id, batch["id"], candidate["id"], batch["policy_sha256"]),
                )
            changed = self.connection.execute(
                """
                UPDATE mf_distillation_attempt
                SET state = 'succeeded', revision = revision + 1,
                    failure_stage = NULL, error_code = NULL,
                    finished_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ? AND state = 'running'
                  AND parse_status = 'passed' AND validation_status = 'passed'
                """,
                (attempt_id,),
            ).rowcount
            if changed != 1:
                current = self.connection.execute(
                    "SELECT state FROM mf_distillation_attempt WHERE id = ?", (attempt_id,)
                ).fetchone()
                if current is None or str(current["state"]) != "succeeded":
                    raise TeacherError("attempt_state_conflict", "教师尝试状态已变化")
            self._settle_budget(batch, attempt_id, actual=actual)

    def _persist_failed_attempt(
        self,
        row: sqlite3.Row,
        *,
        batch: sqlite3.Row,
        failure_stage: str,
        error: BaseException,
        actual: tuple[int, int, int],
    ) -> None:
        receipt = getattr(error, "receipt", {})
        raw_body = receipt.get("raw_body") if isinstance(receipt, dict) else None
        error_asset = self.assets.write_json(
            "error",
            {
                "schema": "model-factory-mf3-error-receipt/v1",
                "stage": failure_stage,
                "code": getattr(error, "code", type(error).__name__),
                "message": str(error),
                "details": getattr(error, "details", {}),
                "retryable": bool(getattr(error, "retryable", False)),
                "provider_status": receipt.get("provider_status")
                if isinstance(receipt, dict)
                else None,
            },
        )
        raw_asset: TeacherAsset | None = None
        if row["raw_asset_relpath"] is None:
            raw_asset = (
                self.assets.write_bytes("raw", bytes(raw_body))
                if isinstance(raw_body, (bytes, bytearray))
                else error_asset
            )
        with _atomic(self.connection):
            changed = self.connection.execute(
                """
                UPDATE mf_distillation_attempt
                SET state = 'failed', revision = revision + 1,
                    failure_stage = ?, error_code = ?,
                    provider_request_id = COALESCE(provider_request_id, ?),
                    raw_asset_relpath = COALESCE(raw_asset_relpath, ?),
                    raw_sha256 = COALESCE(raw_sha256, ?),
                    raw_byte_count = COALESCE(raw_byte_count, ?),
                    input_tokens = COALESCE(input_tokens, ?),
                    output_tokens = COALESCE(output_tokens, ?),
                    cost_micros = COALESCE(cost_micros, ?),
                    cost_currency = COALESCE(cost_currency, ?),
                    latency_ms = COALESCE(latency_ms, ?),
                    error_asset_relpath = ?, error_sha256 = ?, error_byte_count = ?,
                    finished_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE id = ? AND state = 'running'
                """,
                (
                    failure_stage,
                    getattr(error, "code", type(error).__name__),
                    receipt.get("provider_request_id") if isinstance(receipt, dict) else None,
                    raw_asset.relpath if raw_asset else None,
                    raw_asset.sha256 if raw_asset else None,
                    raw_asset.byte_count if raw_asset else None,
                    actual[0],
                    actual[1],
                    actual[2],
                    batch["budget_currency"],
                    receipt.get("latency_ms") if isinstance(receipt, dict) else None,
                    error_asset.relpath,
                    error_asset.sha256,
                    error_asset.byte_count,
                    row["id"],
                ),
            ).rowcount
            if changed != 1:
                raise TeacherError("attempt_state_conflict", "教师失败终态写入冲突")
            self._settle_budget(batch, str(row["id"]), actual=actual)

    def get_attempt(self, attempt_id: str) -> dict[str, Any]:
        return self._attempt_dict(
            _required_row(
                self.connection,
                "mf_distillation_attempt",
                attempt_id,
                "attempt_not_found",
                "教师尝试不存在",
            )
        )

    def resolve_attempt_outcome(
        self,
        attempt_id: str,
        *,
        decision: str,
        reason: str,
    ) -> dict[str, Any]:
        row = _required_row(
            self.connection,
            "mf_distillation_attempt",
            attempt_id,
            "attempt_not_found",
            "教师尝试不存在",
        )
        if str(row["state"]) != "outcome_unknown":
            raise TeacherError(
                "outcome_resolution_not_allowed",
                "只有结果未知的教师尝试可以人工核对",
                status_code=409,
            )
        batch = self._batch_row(str(row["batch_id"]))
        if decision == "confirmed_succeeded":
            self._require_unknown_success_evidence(row)
            actual = self._attempt_actual_or_reservation(row)
            with _atomic(self.connection):
                changed = self.connection.execute(
                    "UPDATE mf_distillation_attempt SET state='succeeded',revision=revision+1,"
                    "failure_stage=NULL,error_code=NULL,"
                    "finished_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                    "WHERE id=? AND state='outcome_unknown'",
                    (attempt_id,),
                ).rowcount
                if changed != 1:
                    raise TeacherError("outcome_resolution_conflict", "教师尝试状态已变化")
                self._settle_budget(batch, attempt_id, actual=actual)
            return self.get_attempt(attempt_id)
        if decision != "confirmed_failed":
            raise TeacherError("outcome_resolution_invalid", "未知的结果核对结论", status_code=422)

        resolution = self.assets.write_json(
            "error",
            {
                "schema": "model-factory-mf3-outcome-resolution/v1",
                "attempt_id": attempt_id,
                "decision": decision,
                "reason": reason,
                "authority": "human_or_external_confirmation",
            },
        )
        with _atomic(self.connection):
            changed = self.connection.execute(
                "UPDATE mf_distillation_attempt SET state='failed',revision=revision+1,"
                "failure_stage='outcome_reconciliation',error_code='outcome_confirmed_failed',"
                "error_asset_relpath=?,error_sha256=?,error_byte_count=?,"
                "finished_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                "WHERE id=? AND state='outcome_unknown'",
                (resolution.relpath, resolution.sha256, resolution.byte_count, attempt_id),
            ).rowcount
            if changed != 1:
                raise TeacherError("outcome_resolution_conflict", "教师尝试状态已变化")
            self._release_outstanding_reservation(batch, attempt_id)
        return self.get_attempt(attempt_id)

    def _require_unknown_success_evidence(self, row: sqlite3.Row) -> None:
        required = (
            str(row["parse_status"]) == "passed"
            and str(row["validation_status"]) == "passed"
            and all(
                row[column] is not None
                for column in (
                    "raw_asset_relpath",
                    "parsed_asset_relpath",
                    "filtered_asset_relpath",
                )
            )
        )
        binding = self.connection.execute(
            "SELECT role FROM mf_teacher_role_binding WHERE id=?", (row["role_binding_id"],)
        ).fetchone()
        role = str(binding["role"]) if binding is not None else ""
        if role in {"candidate_generator", "difficult_sample_generator"}:
            proof = self.connection.execute(
                "SELECT 1 FROM mf_distillation_attempt_atom_attempt "
                "WHERE distillation_attempt_id=?",
                (row["id"],),
            ).fetchone()
        else:
            proof = self.connection.execute(
                "SELECT 1 FROM mf_cross_review_receipt WHERE reviewer_attempt_id=? AND role=?",
                (row["id"], role),
            ).fetchone()
        if not required or proof is None:
            raise TeacherError(
                "outcome_success_evidence_incomplete",
                "缺少通过校验的产物或角色成功凭据，不能确认成功",
                status_code=409,
            )
        self._attempt_dict(row)

    def _attempt_actual_or_reservation(self, row: sqlite3.Row) -> tuple[int, int, int]:
        reserve = self.connection.execute(
            "SELECT input_tokens,output_tokens,cost_micros FROM mf_distillation_budget_event "
            "WHERE attempt_id=? AND event='reserve'",
            (row["id"],),
        ).fetchone()
        if reserve is None:
            raise TeacherError("outcome_budget_reservation_missing", "结果未知尝试缺少预算预留")
        return tuple(
            int(row[column]) if row[column] is not None else int(reserve[column])
            for column in ("input_tokens", "output_tokens", "cost_micros")
        )

    def _release_outstanding_reservation(self, batch: sqlite3.Row, attempt_id: str) -> None:
        reserve = self.connection.execute(
            "SELECT 1 FROM mf_distillation_budget_event WHERE attempt_id=? AND event='reserve'",
            (attempt_id,),
        ).fetchone()
        terminal = self.connection.execute(
            "SELECT 1 FROM mf_distillation_budget_event "
            "WHERE attempt_id=? AND event IN ('settle','release')",
            (attempt_id,),
        ).fetchone()
        if reserve is None or terminal is not None:
            return
        self.connection.execute(
            "INSERT INTO mf_distillation_budget_event("
            "id,batch_id,attempt_id,event,calls,input_tokens,output_tokens,cost_micros,"
            "currency,pricing_snapshot_sha256) VALUES (?, ?, ?, 'release', 0, 0, 0, 0, ?, ?)",
            (
                f"budget-{uuid.uuid4().hex}",
                batch["id"],
                attempt_id,
                batch["budget_currency"],
                batch["pricing_snapshot_sha256"],
            ),
        )

    def _attempt_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        result = _row(row)
        for prefix in ("request", "raw", "parsed", "filtered", "error"):
            relpath = row[f"{prefix}_asset_relpath"]
            if relpath is not None:
                self.assets.read(
                    TeacherAsset(
                        str(relpath),
                        str(row[f"{prefix}_sha256"]),
                        int(row[f"{prefix}_byte_count"]),
                    )
                )
        link = self.connection.execute(
            """
            SELECT atom_attempt_id FROM mf_distillation_attempt_atom_attempt
            WHERE distillation_attempt_id = ?
            """,
            (row["id"],),
        ).fetchone()
        result["atom_attempt_id"] = str(link["atom_attempt_id"]) if link else None
        return result

    # ---------------------------------------------------------- cross review

    def run_cross_review(
        self, batch_id: str, *, candidate_id: str, request_id: str | None = None
    ) -> dict[str, Any]:
        batch = self._batch_row(batch_id)
        if str(batch["state"]) != "running":
            raise TeacherError("batch_not_running", "只有运行中的批次可以执行交叉复核")
        candidate_service = CandidateService(self.connection, self.data_home)
        candidate = candidate_service.get_candidate(candidate_id)
        owner = self.connection.execute(
            """
            SELECT 1 FROM mf_distillation_attempt_atom_attempt l
            JOIN mf_distillation_attempt a ON a.id=l.distillation_attempt_id
            WHERE l.atom_attempt_id=? AND a.batch_id=? AND a.state='succeeded'
            """,
            (candidate["attempt_id"], batch_id),
        ).fetchone()
        if owner is None:
            raise TeacherError(
                "cross_review_candidate_mismatch", "候选不属于该批次", status_code=404
            )
        unit = self.connection.execute(
            "SELECT * FROM mf_cross_review_unit WHERE batch_id=? AND target_candidate_id=?",
            (batch_id, candidate_id),
        ).fetchone()
        if unit is None:
            unit_id = "cross-review-" + content_sha256(f"{batch_id}:{candidate_id}")[:32]
            self.connection.execute(
                "INSERT INTO mf_cross_review_unit(id,batch_id,target_candidate_id,policy_sha256) "
                "VALUES (?,?,?,?)",
                (unit_id, batch_id, candidate_id, batch["policy_sha256"]),
            )
            self.connection.commit()
        else:
            unit_id = str(unit["id"])
            if str(unit["state"]) == "ready_for_human":
                return self.get_cross_review_unit(unit_id)
            if str(unit["state"]) == "failed":
                raise TeacherError("cross_review_retry_required", "复核单元失败，请使用重试操作")

        self._run_deterministic_validators(unit_id, candidate)
        prefix = request_id or f"cross-{uuid.uuid4().hex}"
        try:
            self._execute_reviewer(unit_id, "quote_verifier", f"{prefix}.quote")
            self._execute_reviewer(unit_id, "classification_reviewer", f"{prefix}.classification")
            receipts = self._review_receipts(unit_id)
            risk, reasons, needs_judge = score_candidate_risk(candidate, receipts)
            if needs_judge:
                self._set_unit_state(unit_id, "awaiting_judge")
                self._execute_reviewer(unit_id, "final_judge", f"{prefix}.judge")
                receipts = self._review_receipts(unit_id)
                # Judge explains/arbitrates but cannot lower deterministic high risk.
                risk, reasons, _ = score_candidate_risk(candidate, receipts)
            self._score_and_ready(unit_id, risk, reasons)
        except BaseException:
            self._fail_unit(unit_id)
            raise
        self.reconcile_batch(batch_id)
        return self.get_cross_review_unit(unit_id)

    def retry_cross_review(self, unit_id: str, *, request_id: str | None = None) -> dict[str, Any]:
        unit = _required_row(
            self.connection,
            "mf_cross_review_unit",
            unit_id,
            "cross_review_not_found",
            "交叉复核单元不存在",
        )
        if str(unit["state"]) != "failed":
            raise TeacherError("cross_review_retry_not_allowed", "只有失败单元可以重试")
        candidate = CandidateService(self.connection, self.data_home).get_candidate(
            str(unit["target_candidate_id"])
        )
        prefix = request_id or f"retry-{uuid.uuid4().hex}"
        try:
            completed = {receipt["role"] for receipt in self._review_receipts(unit_id)}
            if "quote_verifier" not in completed:
                self._set_unit_state(unit_id, "awaiting_quote_review")
                self._execute_reviewer(unit_id, "quote_verifier", f"{prefix}.quote_verifier")
                completed.add("quote_verifier")
            if "classification_reviewer" not in completed:
                self._set_unit_state(unit_id, "awaiting_classification_review")
                self._execute_reviewer(
                    unit_id,
                    "classification_reviewer",
                    f"{prefix}.classification_reviewer",
                )
                completed.add("classification_reviewer")

            receipts = self._review_receipts(unit_id)
            risk, reasons, needs_judge = score_candidate_risk(candidate, receipts)
            if needs_judge:
                self._set_unit_state(unit_id, "awaiting_judge")
                if "final_judge" not in completed:
                    self._execute_reviewer(unit_id, "final_judge", f"{prefix}.final_judge")
                    receipts = self._review_receipts(unit_id)
                    risk, reasons, _ = score_candidate_risk(candidate, receipts)
            else:
                # This state is the legal failed -> scoring recovery edge.  A complete,
                # agreeing A/B review must not call Judge-C merely because Judge has no receipt.
                self._set_unit_state(unit_id, "awaiting_classification_review")
            self._score_and_ready(unit_id, risk, reasons)
            self.reconcile_batch(str(unit["batch_id"]))
            return self.get_cross_review_unit(unit_id)
        except BaseException:
            self._fail_unit(unit_id)
            raise

    def _run_deterministic_validators(self, unit_id: str, candidate: dict[str, Any]) -> None:
        unit = _required_row(self.connection, "mf_cross_review_unit", unit_id, "x", "x")
        if str(unit["state"]) != "awaiting_primary":
            return
        attempt_id = str(
            self.connection.execute(
                "SELECT l.distillation_attempt_id FROM mf_distillation_attempt_atom_attempt l "
                "WHERE l.atom_attempt_id=?",
                (candidate["attempt_id"],),
            ).fetchone()[0]
        )
        checks = {
            "strict_schema": True,
            "closed_world_exact_quote": candidate["binding_status"] == "exact_unique",
            "source_identity": bool(candidate["bindings"]),
        }
        attempt = self.connection.execute(
            "SELECT * FROM mf_distillation_attempt WHERE id=?", (attempt_id,)
        ).fetchone()
        for validator, passed in checks.items():
            report = self.assets.write_json(
                "validator",
                {
                    "schema": "model-factory-mf3-validator-receipt/v1",
                    "validator": validator,
                    "candidate_id": candidate["id"],
                    "passed": passed,
                },
            )
            self.connection.execute(
                """
                INSERT OR IGNORE INTO mf_distillation_validator_receipt(
                    id,attempt_id,candidate_id,validator,version,input_sha256,result,
                    report_asset_relpath,report_sha256,report_byte_count
                ) VALUES (?,?,?,?,? ,?,?, ?,?,?)
                """,
                (
                    f"validator-{uuid.uuid4().hex}",
                    attempt_id,
                    candidate["id"],
                    validator,
                    "mf3/v1",
                    attempt["filtered_sha256"],
                    "passed" if passed else "failed",
                    report.relpath,
                    report.sha256,
                    report.byte_count,
                ),
            )
        self.connection.commit()
        self._set_unit_state(unit_id, "deterministic_checked")
        self._set_unit_state(unit_id, "awaiting_quote_review")

    def _execute_reviewer(self, unit_id: str, role: str, request_id: str) -> dict[str, Any]:
        unit = _required_row(self.connection, "mf_cross_review_unit", unit_id, "x", "x")
        existing = self.connection.execute(
            """
            SELECT cr.id FROM mf_cross_review_receipt cr
            WHERE cr.unit_id=? AND cr.role=? ORDER BY cr.created_at DESC LIMIT 1
            """,
            (unit_id, role),
        ).fetchone()
        if existing is not None:
            return self.get_cross_review_unit(unit_id)
        batch = self._batch_row(str(unit["batch_id"]))
        binding = self.connection.execute(
            "SELECT * FROM mf_teacher_role_binding WHERE batch_id=? AND role=? AND required=1 "
            "ORDER BY ordinal,id LIMIT 1",
            (batch["id"], role),
        ).fetchone()
        if binding is None:
            raise TeacherError("review_role_missing", "批次缺少复核教师")
        teacher = _required_row(
            self.connection, "mf_teacher_profile", str(binding["teacher_profile_id"]), "x", "x"
        )
        provider = _required_row(
            self.connection, "mf_provider_profile", str(teacher["provider_profile_id"]), "x", "x"
        )
        snapshot = _required_row(
            self.connection,
            "mf_provider_model_snapshot",
            str(teacher["model_snapshot_id"]),
            "x",
            "x",
        )
        candidate = CandidateService(self.connection, self.data_home).get_candidate(
            str(unit["target_candidate_id"])
        )
        instructions = {
            "quote_verifier": (
                "只审核确定性绑定的原文证据是否支持observation、是否过度推断；不要定位或改写原文。"
                '输出 {"schema":"model-factory-mf3-evidence-support-review/v1",'
                '"verdict":"agree|disagree|uncertain","evidence_support":"supports|over_inferred|uncertain","reason":"..."}'
            ),
            "classification_reviewer": (
                '审核atom_kind分类。输出 {"schema":"model-factory-mf3-classification-review/v1",'
                '"verdict":"agree|disagree|uncertain","suggested_atom_kind":null,"reason":"..."}'
            ),
            "final_judge": (
                '仲裁分歧。输出 {"schema":"model-factory-mf3-final-judge/v1",'
                '"verdict":"support_primary|support_suggestion|needs_human","reason":"...","dimensions":{}}'
            ),
        }[role]
        messages = [
            {"role": "system", "content": instructions},
            {"role": "user", "content": json.dumps(candidate, ensure_ascii=False)},
        ]
        params = json.loads(str(teacher["params_json"]))
        request = self.assets.write_json(
            "request",
            {
                "schema": "model-factory-mf3-review-request/v1",
                "unit_id": unit_id,
                "role": role,
                "model": teacher["resolved_model"],
                "messages": messages,
            },
        )
        attempt_id = f"distillation-attempt-{uuid.uuid4().hex}"
        input_estimate = self._estimate_tokens(messages)
        max_output = int(params["max_output_tokens"])
        reserve_cost = self._estimate_cost(batch, input_estimate, max_output)
        chunk = self.connection.execute(
            "SELECT c.*,d.canonical_sha256 document_canonical_sha256 FROM mf_source_chunk c "
            "JOIN mf_source_document d ON d.id=c.document_id WHERE c.id=?",
            (candidate["chunk_id"],),
        ).fetchone()
        try:
            with _atomic(self.connection):
                attempt_no, retry_of = self._next_attempt_identity(
                    batch,
                    role_binding_id=str(binding["id"]),
                    chunk_id=str(chunk["id"]),
                    review_unit_id=unit_id,
                )
                self.connection.execute(
                    """
                    INSERT INTO mf_distillation_attempt(
                        id,batch_id,role_binding_id,teacher_profile_id,chunk_id,attempt_no,
                        retry_of_attempt_id,review_unit_id,request_id,request_asset_relpath,
                        request_sha256,request_byte_count,resolved_model,model_revision,
                        source_sha256,chunk_plan_sha256,prompt_sha256,schema_sha256,params_sha256
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        attempt_id,
                        batch["id"],
                        binding["id"],
                        teacher["id"],
                        chunk["id"],
                        attempt_no,
                        retry_of,
                        unit_id,
                        request_id,
                        request.relpath,
                        request.sha256,
                        request.byte_count,
                        teacher["resolved_model"],
                        teacher["model_revision"],
                        chunk["document_canonical_sha256"],
                        chunk["source_slice_sha256"],
                        binding["prompt_sha256"],
                        batch["schema_sha256"],
                        teacher["params_sha256"],
                    ),
                )
                self.connection.execute(
                    "UPDATE mf_distillation_attempt SET state='reserved',revision=2 WHERE id=?",
                    (attempt_id,),
                )
                self.connection.execute(
                    """
                    INSERT INTO mf_distillation_budget_event(
                        id,batch_id,attempt_id,event,calls,input_tokens,output_tokens,
                        cost_micros,currency,pricing_snapshot_sha256
                    ) VALUES (?,?,?,'reserve',1,?,?,?,?,?)
                    """,
                    (
                        f"budget-{uuid.uuid4().hex}",
                        batch["id"],
                        attempt_id,
                        input_estimate,
                        max_output,
                        reserve_cost,
                        batch["budget_currency"],
                        batch["pricing_snapshot_sha256"],
                    ),
                )
                self.connection.execute(
                    "UPDATE mf_distillation_attempt SET state='running',revision=3,"
                    "started_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
                    (attempt_id,),
                )
        except sqlite3.IntegrityError as error:
            if "budget" in str(error):
                self._mark_budget_exhausted(str(batch["id"]))
                raise TeacherError(
                    "batch_budget_exhausted", "批次预算不足，未发出教师请求"
                ) from error
            raise
        key = (
            self.credentials.get(str(provider["credential_ref"]))
            if provider["credential_ref"]
            else ""
        )
        actual = (input_estimate, max_output, reserve_cost)
        try:
            result = complete_json(
                base_url=str(snapshot["resolved_base_url"]),
                api_key=key,
                model=str(teacher["resolved_model"]),
                messages=messages,
                temperature=float(params["temperature"]),
                max_output_tokens=max_output,
                client_factory=self.client_factory,
            )
            raw = self.assets.write_bytes("raw", result.raw_body)
            parsed = self.assets.write_bytes("parsed", result.content.encode("utf-8"))
            actual_input = (
                result.input_tokens if result.input_tokens is not None else input_estimate
            )
            actual_output = result.output_tokens if result.output_tokens is not None else max_output
            actual = (
                actual_input,
                actual_output,
                self._estimate_cost(batch, actual_input, actual_output),
            )
            try:
                validated = REVIEW_MODELS[role].model_validate_json(result.content)
            except ValidationError as error:
                self._record_provider_receipt(
                    attempt_id,
                    batch=batch,
                    result=result,
                    raw_asset=raw,
                    parsed_asset=parsed,
                    filtered_asset=None,
                    parse_status="passed",
                    validation_status="failed",
                    actual=actual,
                )
                raise TeacherError(
                    "teacher_review_schema_invalid", "复核教师响应不符合严格Schema", status_code=502
                ) from error
            filtered = self.assets.write_bytes(
                "filtered", canonical_json_bytes(validated.model_dump(by_alias=True))
            )
            self._record_provider_receipt(
                attempt_id,
                batch=batch,
                result=result,
                raw_asset=raw,
                parsed_asset=parsed,
                filtered_asset=filtered,
                parse_status="passed",
                validation_status="passed",
                actual=actual,
            )
            rationale = self.assets.write_json("review", validated.model_dump(by_alias=True))
            values = validated.model_dump(by_alias=True)
            dimensions = {
                key: value
                for key, value in values.items()
                if key not in {"schema", "verdict", "reason"}
            }
            with _atomic(self.connection):
                self.connection.execute(
                    """
                    INSERT INTO mf_cross_review_receipt(
                        id,unit_id,reviewer_attempt_id,role,verdict,dimensions_json,
                        rationale_asset_relpath,rationale_sha256,rationale_byte_count
                    ) VALUES (?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        f"review-{uuid.uuid4().hex}",
                        unit_id,
                        attempt_id,
                        role,
                        values["verdict"],
                        canonical_json_bytes(dimensions).decode("utf-8"),
                        rationale.relpath,
                        rationale.sha256,
                        rationale.byte_count,
                    ),
                )
                self.connection.execute(
                    "UPDATE mf_distillation_attempt SET state='succeeded',revision=revision+1,"
                    "finished_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                    "WHERE id=? AND state='running'",
                    (attempt_id,),
                )
                self._settle_budget(batch, attempt_id, actual=actual)
        except BaseException as error:
            row = self.connection.execute(
                "SELECT * FROM mf_distillation_attempt WHERE id=?", (attempt_id,)
            ).fetchone()
            if row is not None and row["state"] == "running":
                self._persist_failed_attempt(
                    row, batch=batch, failure_stage="review", error=error, actual=actual
                )
            raise
        if role == "quote_verifier":
            self._set_unit_state(unit_id, "awaiting_classification_review")
        return self.get_cross_review_unit(unit_id)

    def _set_unit_state(self, unit_id: str, state: str) -> None:
        unit = _required_row(self.connection, "mf_cross_review_unit", unit_id, "x", "x")
        if str(unit["state"]) == state:
            return
        self.connection.execute(
            "UPDATE mf_cross_review_unit SET state=?,revision=revision+1 WHERE id=?",
            (state, unit_id),
        )
        self.connection.commit()

    def _fail_unit(self, unit_id: str) -> None:
        self.connection.execute(
            "UPDATE mf_cross_review_unit SET state='failed',risk=NULL,risk_reasons_json='[]',"
            "revision=revision+1 WHERE id=? AND state NOT IN ('failed','ready_for_human')",
            (unit_id,),
        )
        self.connection.commit()

    def _score_and_ready(self, unit_id: str, risk: str, reasons: list[str]) -> None:
        self.connection.execute(
            "UPDATE mf_cross_review_unit SET state='risk_scored',risk=?,risk_reasons_json=?,"
            "revision=revision+1 WHERE id=?",
            (risk, canonical_json_bytes(reasons).decode("utf-8"), unit_id),
        )
        self.connection.commit()
        self._set_unit_state(unit_id, "ready_for_human")

    def _review_receipts(self, unit_id: str) -> list[dict[str, Any]]:
        return [
            {**_row(row), "dimensions": json.loads(str(row["dimensions_json"]))}
            for row in self.connection.execute(
                "SELECT * FROM mf_cross_review_receipt WHERE unit_id=? ORDER BY created_at,id",
                (unit_id,),
            )
        ]

    def get_cross_review_unit(self, unit_id: str) -> dict[str, Any]:
        row = _required_row(
            self.connection,
            "mf_cross_review_unit",
            unit_id,
            "cross_review_not_found",
            "交叉复核单元不存在",
        )
        result = _row(row)
        result["risk_reasons"] = json.loads(str(result.pop("risk_reasons_json")))
        result["candidate"] = CandidateService(self.connection, self.data_home).get_candidate(
            str(row["target_candidate_id"])
        )
        generator_attempt = self.connection.execute(
            "SELECT l.distillation_attempt_id FROM mf_distillation_attempt_atom_attempt l "
            "WHERE l.atom_attempt_id=?",
            (result["candidate"]["attempt_id"],),
        ).fetchone()
        result["validator_receipts"] = [
            _row(receipt)
            for receipt in self.connection.execute(
                "SELECT * FROM mf_distillation_validator_receipt "
                "WHERE candidate_id=? ORDER BY validator,id",
                (row["target_candidate_id"],),
            )
        ]
        result["review_receipts"] = self._review_receipts(unit_id)
        result["reviewer_attempts"] = [
            self._attempt_dict(attempt)
            for attempt in self.connection.execute(
                "SELECT * FROM mf_distillation_attempt "
                "WHERE review_unit_id=? ORDER BY created_at,id",
                (unit_id,),
            )
        ]
        result["generator_attempt_id"] = str(generator_attempt[0]) if generator_attempt else None
        failures = [
            a for a in result["reviewer_attempts"] if a["state"] in {"failed", "outcome_unknown"}
        ]
        result["failure_stage"] = failures[-1]["failure_stage"] if failures else None
        return result

    def review_queue(
        self,
        batch_id: str,
        *,
        risk: str | None = None,
        state: str | None = None,
        disagreement: bool | None = None,
    ) -> dict[str, Any]:
        self._batch_row(batch_id)
        units = [
            self.get_cross_review_unit(str(row["id"]))
            for row in self.connection.execute(
                "SELECT id FROM mf_cross_review_unit WHERE batch_id=? ORDER BY "
                "CASE risk WHEN 'high' THEN 0 WHEN 'medium' THEN 1 "
                "WHEN 'low' THEN 2 ELSE 3 END,created_at,id",
                (batch_id,),
            )
        ]
        summary = {
            "total": len(units),
            "low": 0,
            "medium": 0,
            "high": 0,
            "ready_for_human": 0,
            "failed": 0,
            "pending": 0,
        }
        for unit in units:
            if unit["risk"] in {"low", "medium", "high"}:
                summary[unit["risk"]] += 1
            if unit["state"] in {"ready_for_human", "failed"}:
                summary[unit["state"]] += 1
            else:
                summary["pending"] += 1

        def disagrees(unit: dict[str, Any]) -> bool:
            return any(
                receipt["verdict"] in {"disagree", "uncertain", "needs_human"}
                for receipt in unit["review_receipts"]
            )

        items = [
            unit
            for unit in units
            if (risk is None or unit["risk"] == risk)
            and (state is None or unit["state"] == state)
            and (disagreement is None or disagrees(unit) is disagreement)
        ]
        return {"items": items, "summary": summary}

    def recover_stale_attempts(self) -> int:
        """Never replay a request that may already have reached a provider."""
        rows = self.connection.execute(
            "SELECT id FROM mf_distillation_attempt WHERE state='running'"
        ).fetchall()
        for row in rows:
            attempt_id = str(row["id"])
            self.connection.execute(
                "UPDATE mf_distillation_attempt SET state='outcome_unknown',revision=revision+1,"
                "failure_stage='restart_recovery',error_code='outcome_unknown_after_restart',"
                "finished_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
                (attempt_id,),
            )
        self.connection.commit()
        return len(rows)

    def reconcile_batch(self, batch_id: str) -> dict[str, Any]:
        batch = self._batch_row(batch_id)
        if str(batch["state"]) not in {"running", "paused"}:
            return self.get_batch(batch_id)
        active = self.connection.execute(
            "SELECT count(*) FROM mf_distillation_attempt WHERE batch_id=? AND state IN "
            "('queued','reserved','running','outcome_unknown')",
            (batch_id,),
        ).fetchone()[0]
        if active:
            return self.get_batch(batch_id)
        cells = self.connection.execute(
            "SELECT * FROM mf_distillation_batch_chunk WHERE batch_id=?", (batch_id,)
        ).fetchall()
        if not cells:
            return self.get_batch(batch_id)
        errors = False
        for cell in cells:
            attempts = self.connection.execute(
                "SELECT state,attempt_no FROM mf_distillation_attempt WHERE batch_id=? "
                "AND role_binding_id=? AND chunk_id=? ORDER BY attempt_no",
                (batch_id, cell["generator_role_binding_id"], cell["chunk_id"]),
            ).fetchall()
            success = any(row["state"] == "succeeded" for row in attempts)
            exhausted = attempts and max(int(row["attempt_no"]) for row in attempts) >= int(
                batch["max_attempts_per_cell"]
            )
            if not success and not exhausted:
                return self.get_batch(batch_id)
            errors |= not success
        nonterminal = self.connection.execute(
            "SELECT count(*) FROM mf_cross_review_unit WHERE batch_id=? AND state NOT IN "
            "('ready_for_human','failed','cancelled')",
            (batch_id,),
        ).fetchone()[0]
        if nonterminal:
            return self.get_batch(batch_id)
        failed_units = self.connection.execute(
            "SELECT count(*) FROM mf_cross_review_unit "
            "WHERE batch_id=? AND state IN ('failed','cancelled')",
            (batch_id,),
        ).fetchone()[0]
        target = "completed_with_errors" if errors or failed_units else "completed"
        self.connection.execute(
            "UPDATE mf_distillation_batch SET state=?,revision=revision+1,"
            "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
            "WHERE id=? AND state IN ('running','paused')",
            (target, batch_id),
        )
        self.connection.commit()
        return self.get_batch(batch_id)

    def _chunk_prompt(self, project_id: str, chunk_id: str) -> tuple[sqlite3.Row, dict[str, Any]]:
        chunk = self.connection.execute(
            """
            SELECT c.*, d.project_id, d.work_id,
                   d.canonical_sha256 AS document_canonical_sha256,
                   d.canonical_asset_relpath, d.canonical_codepoints
            FROM mf_source_chunk c
            JOIN mf_source_document d ON d.id = c.document_id
            WHERE c.id = ?
            """,
            (chunk_id,),
        ).fetchone()
        if chunk is None:
            raise TeacherError("source_chunk_not_found", "来源 chunk 不存在", status_code=404)
        if str(chunk["project_id"]) != project_id:
            raise TeacherError("source_chunk_project_mismatch", "来源 chunk 不属于目标项目")
        text = self.assets.read_canonical_source(
            str(chunk["canonical_asset_relpath"]),
            expected_sha256=str(chunk["document_canonical_sha256"]),
            expected_codepoints=int(chunk["canonical_codepoints"]),
        )
        chunk_start, chunk_end = int(chunk["char_start"]), int(chunk["char_end"])
        chunk_text = text[chunk_start:chunk_end]
        if (
            not 0 <= chunk_start <= chunk_end <= len(text)
            or content_sha256(chunk_text) != str(chunk["content_sha256"])
            or content_sha256(chunk_text) != str(chunk["source_slice_sha256"])
        ):
            raise TeacherError("source_chunk_verification_failed", "来源 chunk 切片复验失败")
        paragraphs = []
        for paragraph in self.connection.execute(
            """
            SELECT p.* FROM mf_source_chunk_member m
            JOIN mf_source_paragraph p ON p.id = m.paragraph_id
            WHERE m.chunk_id = ? ORDER BY m.ordinal
            """,
            (chunk_id,),
        ):
            paragraph_start = int(paragraph["char_start"])
            paragraph_end = int(paragraph["char_end"])
            paragraph_text = text[paragraph_start:paragraph_end]
            if (
                str(paragraph["document_id"]) != str(chunk["document_id"])
                or not 0 <= paragraph_start <= paragraph_end <= len(text)
                or content_sha256(paragraph_text) != str(paragraph["content_sha256"])
            ):
                raise TeacherError("source_paragraph_verification_failed", "来源段落切片复验失败")
            start = max(paragraph_start, chunk_start)
            end = min(paragraph_end, chunk_end)
            if end <= start:
                raise TeacherError(
                    "source_chunk_member_outside_range", "来源 chunk 成员越过 chunk 范围"
                )
            paragraphs.append(
                {
                    "paragraph_id": paragraph["id"],
                    "text": text[start:end],
                }
            )
        return chunk, {
            "work_id": chunk["work_id"],
            "chunk_id": chunk_id,
            "paragraphs": paragraphs,
        }

    @staticmethod
    def _estimate_tokens(messages: list[dict[str, str]]) -> int:
        # Conservative local reservation. Provider usage replaces it during settlement.
        codepoints = sum(len(message["content"]) for message in messages)
        return max(1, math.ceil(codepoints * 1.25))

    @staticmethod
    def _estimate_cost(batch: sqlite3.Row, input_tokens: int, output_tokens: int) -> int:
        pricing = json.loads(str(batch["pricing_json"]))
        numerator = input_tokens * int(
            pricing["input_cost_micros_per_million"]
        ) + output_tokens * int(pricing["output_cost_micros_per_million"])
        return math.ceil(numerator / 1_000_000)

    def _settle_budget(
        self,
        batch: sqlite3.Row,
        attempt_id: str,
        *,
        actual: tuple[int, int, int],
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO mf_distillation_budget_event(
                id, batch_id, attempt_id, event, calls, input_tokens,
                output_tokens, cost_micros, currency, pricing_snapshot_sha256
            ) VALUES (?, ?, ?, 'settle', 1, ?, ?, ?, ?, ?)
            """,
            (
                f"budget-{uuid.uuid4().hex}",
                batch["id"],
                attempt_id,
                actual[0],
                actual[1],
                actual[2],
                batch["budget_currency"],
                batch["pricing_snapshot_sha256"],
            ),
        )

    def _budget_summary(self, batch_id: str) -> dict[str, int]:
        events = self.connection.execute(
            """
            SELECT e.* FROM mf_distillation_budget_event e
            WHERE e.batch_id = ? AND (
                e.event = 'settle'
                OR (e.event = 'reserve' AND NOT EXISTS (
                    SELECT 1 FROM mf_distillation_budget_event terminal
                    WHERE terminal.attempt_id = e.attempt_id
                      AND terminal.event IN ('settle', 'release')
                ))
            )
            """,
            (batch_id,),
        ).fetchall()
        result = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_micros": 0}
        for event in events:
            for key in result:
                result[key] += int(event[key])
        return result

    def _mark_budget_exhausted(self, batch_id: str) -> None:
        self.connection.execute(
            """
            UPDATE mf_distillation_batch
            SET state = 'budget_exhausted', revision = revision + 1,
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE id = ? AND state = 'running'
            """,
            (batch_id,),
        )
        self.connection.commit()
