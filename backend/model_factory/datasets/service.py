from __future__ import annotations

import json
import re
import sqlite3
import uuid
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Sequence

from model_factory.candidates.service import CandidateService
from model_factory.mf0.selection import canonical_json
from model_factory.projects.errors import Mf1DataError
from model_factory.projects.service import get_project
from model_factory.provenance import canonical_json_bytes, content_sha256

from .assets import (
    DatasetGenerationPublisher,
    ImmutableAsset,
    SampleRecordAssetStore,
    canonical_line,
    safe_child,
    sha256,
)


DATASET_SCHEMA = "training-dataset-manifest/v1"
PROVENANCE_SCHEMA = "model-factory-training-provenance/v1"
VALIDATION_SCHEMA = "model-factory-mf2-dataset-validation/v1"
SAMPLE_SCHEMA = "model-factory-training-sample/v1"
SYSTEM_MESSAGE = (
    "你是中文小说拆书原子提取模型。仅输出 book-atom-candidate/v1 JSON；"
    "model_quote 必须逐字复制输入中的连续原文，不得伪造来源。"
)
_CHINESE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")


def _error(code: str, message: str, status_code: int = 409, **details: Any) -> Mf1DataError:
    return Mf1DataError(code, message, status_code=status_code, details=details)


def _row(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


@contextmanager
def _atomic(connection: sqlite3.Connection) -> Iterator[None]:
    nested = connection.in_transaction
    savepoint = f"dataset_{uuid.uuid4().hex}"
    connection.execute(f"SAVEPOINT {savepoint}" if nested else "BEGIN IMMEDIATE")
    try:
        yield
        connection.execute(f"RELEASE SAVEPOINT {savepoint}") if nested else connection.commit()
    except BaseException:
        if nested:
            connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            connection.execute(f"RELEASE SAVEPOINT {savepoint}")
        else:
            connection.rollback()
        raise


class DatasetService:
    def __init__(self, connection: sqlite3.Connection, data_home: Path) -> None:
        self.connection = connection
        self.data_home = data_home.resolve()
        self.workspace_root = (self.data_home / "workspace").resolve()
        self.records = SampleRecordAssetStore(self.data_home)
        self.candidates = CandidateService(connection, self.data_home)

    # ------------------------------------------------------------------
    # Aggregate sample-record authority

    def create_record(
        self, *, project_id: str, chunk_id: str, candidate_ids: Sequence[str]
    ) -> dict[str, Any]:
        get_project(self.connection, project_id)
        chunk = self._chunk(chunk_id, project_id)
        normalized = self._validate_record_candidates(chunk, candidate_ids)
        target = self._target(normalized)
        asset = self.records.write(target)
        record_id = f"sample-record-{uuid.uuid4().hex}"
        try:
            with _atomic(self.connection):
                if self.connection.execute(
                    "SELECT 1 FROM mf_sample_record WHERE project_id=? AND chunk_id=? LIMIT 1",
                    (project_id, chunk_id),
                ).fetchone():
                    raise _error(
                        "sample_record_chunk_already_has_root",
                        "一个 chunk 只能有一个 aggregate record root；请创建 revision",
                    )
                self.connection.execute(
                    """
                INSERT INTO mf_sample_record(
                    id,project_id,document_id,chunk_id,root_id,parent_revision_id,
                    revision_no,target_asset_relpath,target_asset_sha256,
                    target_asset_byte_count,target_items_count
                ) VALUES (?,?,?,?,?,NULL,1,?,?,?,?)
                """,
                    (
                        record_id,
                        project_id,
                        chunk["document_id"],
                        chunk_id,
                        record_id,
                        asset.relpath,
                        asset.sha256,
                        asset.byte_count,
                        len(normalized),
                    ),
                )
                self._insert_record_candidates(record_id, normalized)
        except sqlite3.IntegrityError as error:
            if "mf_sample_record_chunk_already_has_root" in str(error):
                raise _error(
                    "sample_record_chunk_already_has_root",
                    "一个 chunk 只能有一个 aggregate record root；请创建 revision",
                ) from error
            raise
        return self.get_record(record_id)

    def revise_record(
        self,
        record_id: str,
        *,
        expected_revision_no: int,
        candidate_ids: Sequence[str],
    ) -> dict[str, Any]:
        parent = self._record_row(record_id)
        self._require_record_current(parent)
        if int(parent["revision_no"]) != expected_revision_no:
            raise _error(
                "sample_record_revision_conflict",
                "样本记录已有新 revision，请刷新后重试",
                expected=expected_revision_no,
                actual=int(parent["revision_no"]),
            )
        chunk = self._chunk(str(parent["chunk_id"]), str(parent["project_id"]))
        normalized = self._validate_record_candidates(chunk, candidate_ids)
        asset = self.records.write(self._target(normalized))
        new_id = f"sample-record-{uuid.uuid4().hex}"
        with _atomic(self.connection):
            current = self.connection.execute(
                "SELECT id,revision_no FROM mf_sample_record WHERE root_id=? "
                "ORDER BY revision_no DESC LIMIT 1",
                (parent["root_id"],),
            ).fetchone()
            if (
                current is None
                or current["id"] != record_id
                or int(current["revision_no"]) != expected_revision_no
            ):
                raise _error(
                    "sample_record_revision_conflict", "样本记录已有新 revision，请刷新后重试"
                )
            self.connection.execute(
                """
                INSERT INTO mf_sample_record(
                    id,project_id,document_id,chunk_id,root_id,parent_revision_id,
                    revision_no,target_asset_relpath,target_asset_sha256,
                    target_asset_byte_count,target_items_count
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    new_id,
                    parent["project_id"],
                    parent["document_id"],
                    parent["chunk_id"],
                    parent["root_id"],
                    parent["id"],
                    expected_revision_no + 1,
                    asset.relpath,
                    asset.sha256,
                    asset.byte_count,
                    len(normalized),
                ),
            )
            self._insert_record_candidates(new_id, normalized)
        return self.get_record(new_id)

    def decide_record(
        self,
        record_id: str,
        *,
        expected_review_revision: int,
        decision: str,
        reason: str,
        authority_kind: str,
        local_reviewer_ref: str,
    ) -> dict[str, Any]:
        if decision not in {"accepted", "rejected", "revoked"}:
            raise _error("sample_record_decision_invalid", "样本记录审核决定无效", 422)
        reviewer = local_reviewer_ref.strip()
        if authority_kind != "human_local" or not reviewer:
            raise _error(
                "sample_record_human_authority_required", "样本记录只能由具名本地人工审核", 422
            )
        record = self._record_row(record_id)
        self._require_record_current(record)
        state = str(record["review_state"])
        if decision in {"accepted", "rejected"} and state != "pending":
            raise _error("sample_record_decision_state_invalid", "当前样本记录状态不允许该决定")
        if decision == "revoked" and state not in {"accepted", "rejected"}:
            raise _error("sample_record_revoke_without_decision", "样本记录没有可撤销的人工决定")
        if decision == "accepted":
            reasons = self._record_constituent_eligibility(record)
            if reasons:
                raise _error(
                    "sample_record_not_eligible", "样本记录尚不满足 Gold 资格", reasons=reasons
                )
        new_state = "pending" if decision == "revoked" else decision
        with _atomic(self.connection):
            current = self._record_row(record_id)
            self._require_record_current(current)
            if int(current["review_revision"]) != expected_review_revision:
                raise _error(
                    "sample_record_review_conflict",
                    "样本记录审核状态已变化",
                    expected=expected_review_revision,
                    actual=int(current["review_revision"]),
                )
            self.connection.execute(
                """
                INSERT INTO mf_sample_record_decision(
                    id,record_id,decision,reason,authority_kind,local_reviewer_ref,
                    expected_review_revision
                ) VALUES (?,?,?,?,?,?,?)
                """,
                (
                    f"sample-record-decision-{uuid.uuid4().hex}",
                    record_id,
                    decision,
                    reason.strip(),
                    "human_local",
                    reviewer,
                    expected_review_revision,
                ),
            )
            changed = self.connection.execute(
                "UPDATE mf_sample_record SET review_state=?,review_revision=review_revision+1 "
                "WHERE id=? AND review_revision=?",
                (new_state, record_id, expected_review_revision),
            ).rowcount
            if changed != 1:
                raise _error("sample_record_review_conflict", "样本记录审核状态已变化")
        return self.get_record(record_id)

    def list_records(self, project_id: str) -> list[dict[str, Any]]:
        get_project(self.connection, project_id)
        rows = self.connection.execute(
            """
            SELECT r.* FROM mf_sample_record r WHERE r.project_id=?
              AND r.revision_no=(SELECT max(x.revision_no) FROM mf_sample_record x
                                 WHERE x.root_id=r.root_id)
            ORDER BY r.created_at DESC,r.id DESC
            """,
            (project_id,),
        ).fetchall()
        return [self._record_dict(row, include_lineage=False) for row in rows]

    def get_record(self, record_id: str) -> dict[str, Any]:
        return self._record_dict(self._record_row(record_id), include_lineage=True)

    # ------------------------------------------------------------------
    # Eligibility and publication

    def eligibility(self, project_id: str, partition_plan_id: str) -> dict[str, Any]:
        get_project(self.connection, project_id)
        plan = self._partition_plan(partition_plan_id, project_id)
        assignments = self._partition_assignments(partition_plan_id)
        blockers: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        training = [item for item in assignments if item["partition"] in {"train", "validation"}]
        if not training:
            blockers.append(
                self._reason("no_training_assignments", "冻结计划没有 train/validation 作品")
            )
        for split in ("train", "validation"):
            if not any(item["partition"] == split for item in training):
                blockers.append(
                    self._reason("split_missing", f"冻结计划缺少 {split} 整书分区", split=split)
                )
        records: list[dict[str, Any]] = []
        work_splits = {str(item["work_id"]): str(item["partition"]) for item in training}
        for row in self._current_records(project_id):
            work_id = self._work_for_chunk(str(row["chunk_id"]))
            if work_id not in work_splits:
                continue
            reasons = self._record_eligibility(row)
            item = {
                "record_id": str(row["id"]),
                "chunk_id": str(row["chunk_id"]),
                "work_id": work_id,
                "split": work_splits[work_id],
                "target_items_count": int(row["target_items_count"]),
                "review_state": str(row["review_state"]),
                "eligible": not reasons,
                "reasons": reasons,
            }
            records.append(item)
            for reason in reasons:
                blockers.append({**reason, "record_id": str(row["id"]), "work_id": work_id})
        assigned_chunks = self._assigned_chunks(partition_plan_id)
        record_chunks = {item["chunk_id"] for item in records}
        for chunk in assigned_chunks:
            if chunk["chunk_id"] not in record_chunks:
                blockers.append(
                    self._reason(
                        "sample_record_missing",
                        "train/validation chunk 缺少完整聚合样本记录",
                        work_id=chunk["work_id"],
                        chunk_id=chunk["chunk_id"],
                        split=chunk["split"],
                    )
                )
        diagnostics = self._prepublish_diagnostics(plan, assignments, records)
        blockers.extend(diagnostics.pop("blockers"))
        warnings.extend(diagnostics.pop("warnings"))
        return {
            "schema": "model-factory-mf2-eligibility/v1",
            "project_id": project_id,
            "partition_plan_id": partition_plan_id,
            "partition_plan_root_sha256": str(plan["root_sha256"]),
            "eligible": not blockers,
            "blockers": self._dedupe_reasons(blockers),
            "warnings": self._dedupe_reasons(warnings),
            "records": sorted(
                records, key=lambda item: (item["split"], item["work_id"], item["chunk_id"])
            ),
            "diagnostics": diagnostics,
        }

    def publish(self, project_id: str, partition_plan_id: str) -> dict[str, Any]:
        eligibility = self.eligibility(project_id, partition_plan_id)
        if not eligibility["eligible"]:
            raise _error(
                "training_dataset_ineligible",
                "数据集资格校验未通过",
                409,
                blockers=eligibility["blockers"],
                warnings=eligibility["warnings"],
            )
        existing = self.connection.execute(
            "SELECT * FROM mf_training_dataset WHERE project_id=? AND partition_plan_id=?",
            (project_id, partition_plan_id),
        ).fetchone()
        if existing is not None:
            if existing["state"] == "publishing":
                self._recover_publishing_dataset(existing)
            self._materialize_training_registry(str(existing["id"]), str(existing["root_sha256"]))
            return self.get_dataset(str(existing["id"]))
        project = get_project(self.connection, project_id)
        plan = self._partition_plan(partition_plan_id, project_id)
        assignments = self._partition_assignments(partition_plan_id)
        records = [self._record_row(item["record_id"]) for item in eligibility["records"]]
        records.sort(
            key=lambda row: (
                self._work_for_chunk(str(row["chunk_id"])),
                str(row["chunk_id"]),
                str(row["id"]),
            )
        )
        members, jsonl_by_split, provenance = self._materialize_members(records, assignments)
        generation_no = int(
            self.connection.execute(
                "SELECT coalesce(max(generation_no),0)+1 "
                "FROM mf_training_dataset WHERE project_id=?",
                (project_id,),
            ).fetchone()[0]
        )
        content_identity = {
            "project_id": project_id,
            "partition_plan_id": partition_plan_id,
            "partition_plan_root_sha256": plan["root_sha256"],
            "members": [
                {
                    key: member[key]
                    for key in (
                        "sample_id",
                        "sample_record_id",
                        "work_id",
                        "chunk_id",
                        "split",
                        "record_sha256",
                    )
                }
                for member in members
            ],
        }
        dataset_id = (
            f"training-dataset-{content_sha256(canonical_json_bytes(content_identity))[:24]}"
        )
        report = {
            "schema": VALIDATION_SCHEMA,
            "dataset_id": dataset_id,
            "validator": "mf2-local-authority-validator",
            "version": "1",
            "result": "passed",
            "eligibility": eligibility,
        }
        file_bytes = {
            "train.jsonl": jsonl_by_split["train"],
            "validation.jsonl": jsonl_by_split["validation"],
            "provenance.jsonl": provenance,
            "validation-report.json": canonical_line(report),
        }
        file_roles = {
            "train.jsonl": "samples",
            "validation.jsonl": "samples",
            "provenance.jsonl": "provenance",
            "validation-report.json": "validation_report",
        }
        files = [
            {
                "path": path,
                "size": len(raw),
                "sha256": sha256(raw),
                "role": file_roles[path],
            }
            for path, raw in sorted(file_bytes.items())
        ]
        sealed_test = [
            {
                "work_id": item["work_id"],
                "identity_key": item["identity_key"],
                "assignment_sha256": content_sha256(
                    canonical_json_bytes(
                        {
                            "work_id": item["work_id"],
                            "identity_key": item["identity_key"],
                            "partition": "test",
                        }
                    )
                ),
            }
            for item in assignments
            if item["partition"] == "test"
        ]
        contract_versions = {
            "canonical_json": "novel-agent-canonical-json/v1",
            "dataset_manifest": DATASET_SCHEMA,
            "source_chunk": "novel-agent-source-chunk/v1",
            "sample": SAMPLE_SCHEMA,
            "candidate": "book-atom-candidate/v1",
            "provenance": PROVENANCE_SCHEMA,
            "validation_report": VALIDATION_SCHEMA,
        }
        pipeline_versions = self._pipeline_versions(records)
        without_root = {
            "schema": DATASET_SCHEMA,
            "dataset_id": dataset_id,
            "project_id": project_id,
            "purpose": "training",
            "language": "zh-CN",
            "capability": "book_atom_extraction",
            "generation_no": generation_no,
            "partition_plan": {
                "id": partition_plan_id,
                "manifest_sha256": plan["manifest_sha256"],
                "root_sha256": plan["root_sha256"],
            },
            "contract_versions": contract_versions,
            # ``pipeline_versions`` is retained as a compact compatibility view.
            # ``toolchain`` is the authority-bearing form: it deliberately keeps
            # importer, normalizer, chunker, binder and schema identities apart so
            # a frozen dataset can be reproduced without inferring a stage from a
            # neighbouring field.
            "pipeline_versions": pipeline_versions,
            "toolchain": self._toolchain(pipeline_versions, contract_versions),
            "source_materials": self._source_materials(records),
            "teacher_provenance": self._teacher_provenance(records),
            "decision_summary": self._decision_summary(records),
            "sealed_test_assignments": sealed_test,
            "members": sorted(members, key=lambda item: item["sample_id"]),
            "files": files,
            "diagnostics": eligibility["diagnostics"],
            "root_algorithm": (
                "sha256(jcs(manifest_without_root_sha256;members_by_sample_id;files_by_path))"
            ),
        }
        root_sha256 = sha256(canonical_json(without_root))
        manifest = {**without_root, "root_sha256": root_sha256}
        manifest_raw = canonical_json(manifest) + b"\n"
        file_bytes["manifest.json"] = manifest_raw
        manifest_relpath = (
            PurePosixPath(str(project["root_relpath"]))
            / "training-datasets"
            / dataset_id
            / "manifest.json"
        ).as_posix()
        report_relpath = (
            PurePosixPath(str(project["root_relpath"]))
            / "training-datasets"
            / dataset_id
            / "validation-report.json"
        ).as_posix()
        with _atomic(self.connection):
            self._insert_publishing_dataset(
                dataset_id=dataset_id,
                project_id=project_id,
                partition_plan_id=partition_plan_id,
                generation_no=generation_no,
                manifest_relpath=manifest_relpath,
                manifest_sha256=sha256(manifest_raw),
                root_sha256=root_sha256,
                report_relpath=report_relpath,
                report_sha256=sha256(file_bytes["validation-report.json"]),
                member_count=len(members),
            )
        final = DatasetGenerationPublisher(self.workspace_root).publish(
            str(project["root_relpath"]), dataset_id, file_bytes
        )
        if (final / "manifest.json").relative_to(
            self.workspace_root
        ).as_posix() != manifest_relpath:
            raise _error("training_dataset_publish_path_mismatch", "数据集发布路径不匹配")
        try:
            with _atomic(self.connection):
                self._freeze_publishing_dataset(
                    dataset_id,
                    assignments=assignments,
                    members=members,
                    report_relpath=report_relpath,
                    report_sha256=sha256(file_bytes["validation-report.json"]),
                )
        except sqlite3.Error as error:
            # The reservation row is intentionally left in ``publishing``.  The
            # generation directory is non-replacing, so a subsequent publish can
            # either adopt byte-identical files and finish the database freeze, or
            # reject an altered/orphaned generation.  Never return a publishing
            # row as though it were a usable frozen Dataset.
            raise _error("training_dataset_publish_failed", "无法登记不可变数据集") from error
        self._materialize_training_registry(dataset_id, root_sha256)
        return self.get_dataset(dataset_id)

    def _materialize_training_registry(self, dataset_id: str, root_sha256: str) -> None:
        # MF-0 is a downstream training registry, never a second publisher.
        # A successful MF-2 publication is not complete until its authoritative
        # manifest/sidecars are materialized there; hidden path import is not required.
        from model_factory.autodl.profiles import AutoDLError
        from model_factory.mf0.training_service import materialize_authoritative_mf2_dataset

        try:
            materialize_authoritative_mf2_dataset(
                self.connection,
                self.data_home,
                dataset_id,
                root_sha256,
            )
        except AutoDLError as error:
            raise _error(
                "training_dataset_registry_materialization_failed",
                "MF-2 数据集已冻结，但无法登记到 MF-0 训练 registry",
                500,
                downstream_code=error.code,
            ) from error

    def _insert_publishing_dataset(
        self,
        *,
        dataset_id: str,
        project_id: str,
        partition_plan_id: str,
        generation_no: int,
        manifest_relpath: str,
        manifest_sha256: str,
        root_sha256: str,
        report_relpath: str,
        report_sha256: str,
        member_count: int,
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO mf_training_dataset(
                id,project_id,partition_plan_id,generation_no,purpose,state,
                manifest_relpath,manifest_sha256,root_sha256,
                validation_report_relpath,validation_report_sha256,member_count
            ) VALUES (?,?,?,?,?,'publishing',?,?,?,?,?,?)
            """,
            (
                dataset_id,
                project_id,
                partition_plan_id,
                generation_no,
                "training",
                manifest_relpath,
                manifest_sha256,
                root_sha256,
                report_relpath,
                report_sha256,
                member_count,
            ),
        )

    def _freeze_publishing_dataset(
        self,
        dataset_id: str,
        *,
        assignments: Sequence[dict[str, Any]],
        members: Sequence[dict[str, Any]],
        report_relpath: str,
        report_sha256: str,
    ) -> None:
        for item in assignments:
            if item["partition"] in {"train", "validation"}:
                self.connection.execute(
                    "INSERT INTO mf_training_dataset_split("
                    "dataset_id,work_id,split,assignment_reason) VALUES (?,?,?,?)",
                    (dataset_id, item["work_id"], item["partition"], item["reason"]),
                )
        for ordinal, member in enumerate(members):
            self.connection.execute(
                """
                INSERT INTO mf_training_dataset_member(
                    dataset_id,sample_id,sample_record_id,work_id,chunk_id,
                    split,ordinal,record_sha256
                ) VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    dataset_id,
                    member["sample_id"],
                    member["sample_record_id"],
                    member["work_id"],
                    member["chunk_id"],
                    member["split"],
                    ordinal,
                    member["record_sha256"],
                ),
            )
        self.connection.execute(
            "INSERT INTO mf_training_dataset_validation("
            "id,dataset_id,validator,version,result,report_asset_relpath,report_sha256) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                f"dataset-validation-{uuid.uuid4().hex}",
                dataset_id,
                "mf2-local-authority-validator",
                "1",
                "passed",
                report_relpath,
                report_sha256,
            ),
        )
        changed = self.connection.execute(
            "UPDATE mf_training_dataset SET state='frozen',"
            "frozen_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
            "WHERE id=? AND state='publishing'",
            (dataset_id,),
        ).rowcount
        if changed != 1:
            raise _error("training_dataset_publish_state_conflict", "数据集不在 publishing 状态")

    def _recover_publishing_dataset(self, row: sqlite3.Row) -> None:
        try:
            manifest_path = safe_child(self.workspace_root, str(row["manifest_relpath"]))
            manifest_raw = manifest_path.read_bytes()
            manifest = json.loads(manifest_raw.decode("utf-8"))
            if (
                manifest_raw != canonical_line(manifest)
                or sha256(manifest_raw) != row["manifest_sha256"]
                or manifest.get("dataset_id") != row["id"]
                or manifest.get("root_sha256") != row["root_sha256"]
            ):
                raise ValueError("manifest authority mismatch")
            errors = self._validate_manifest_files(manifest_path.parent, manifest)
            if errors:
                raise ValueError(";".join(item["code"] for item in errors))
            members = manifest.get("members")
            if not isinstance(members, list) or len(members) != row["member_count"]:
                raise ValueError("member count mismatch")
            assignments = self._partition_assignments(str(row["partition_plan_id"]))
            with _atomic(self.connection):
                self._freeze_publishing_dataset(
                    str(row["id"]),
                    assignments=assignments,
                    members=members,
                    report_relpath=str(row["validation_report_relpath"]),
                    report_sha256=str(row["validation_report_sha256"]),
                )
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as error:
            raise _error(
                "training_dataset_generation_conflict",
                "publishing generation 与已登记内容不一致",
                409,
            ) from error

    def list_datasets(self, project_id: str) -> list[dict[str, Any]]:
        get_project(self.connection, project_id)
        return [
            self._dataset_dict(row)
            for row in self.connection.execute(
                "SELECT * FROM mf_training_dataset WHERE project_id=? ORDER BY generation_no DESC",
                (project_id,),
            )
        ]

    def get_dataset(self, dataset_id: str) -> dict[str, Any]:
        row = self._dataset_row(dataset_id)
        return self._dataset_dict(row)

    def manifest(self, dataset_id: str) -> dict[str, Any]:
        row = self._dataset_row(dataset_id)
        raw = self._read_workspace_asset(str(row["manifest_relpath"]), str(row["manifest_sha256"]))
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise _error(
                "training_dataset_manifest_invalid", "数据集 manifest 不是有效 JSON"
            ) from error
        if raw != canonical_line(value):
            raise _error(
                "training_dataset_manifest_noncanonical", "数据集 manifest 非 canonical JSON"
            )
        return value

    def validate_dataset(self, dataset_id: str) -> dict[str, Any]:
        row = self._dataset_row(dataset_id)
        errors: list[dict[str, Any]] = []
        try:
            manifest_path = safe_child(self.workspace_root, str(row["manifest_relpath"]))
            manifest_raw = manifest_path.read_bytes()
            manifest = json.loads(manifest_raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, Mf1DataError):
            errors.append(self._reason("manifest_unreadable", "cannot read canonical manifest"))
            manifest = {}
            manifest_raw = b""
            manifest_path = self.workspace_root / "invalid-manifest"
        if row["state"] != "frozen":
            errors.append(self._reason("dataset_not_frozen", "dataset is not frozen"))
        if manifest_raw != canonical_line(manifest):
            errors.append(self._reason("manifest_noncanonical", "manifest is not canonical JSON"))
        if sha256(manifest_raw) != row["manifest_sha256"]:
            errors.append(
                self._reason("manifest_db_hash_mismatch", "manifest hash differs from database")
            )
        if manifest.get("dataset_id") != dataset_id:
            errors.append(
                self._reason(
                    "manifest_dataset_id_mismatch", "manifest dataset id differs from database"
                )
            )
        if manifest.get("root_sha256") != row["root_sha256"]:
            errors.append(
                self._reason("manifest_db_root_mismatch", "manifest root differs from database")
            )
        without_root = {key: value for key, value in manifest.items() if key != "root_sha256"}
        members = manifest.get("members")
        files = manifest.get("files")
        if not isinstance(members, list):
            members = []
            errors.append(self._reason("members_missing", "dataset has no members"))
        if not isinstance(files, list):
            files = []
            errors.append(self._reason("files_missing", "dataset has no files"))
        member_ids = [item.get("sample_id") for item in members if isinstance(item, dict)]
        file_paths = [item.get("path") for item in files if isinstance(item, dict)]
        if member_ids != sorted(member_ids) or len(member_ids) != len(set(member_ids)):
            errors.append(self._reason("members_order_or_unique_invalid", "members not canonical"))
        if file_paths != sorted(file_paths) or len(file_paths) != len(set(file_paths)):
            errors.append(self._reason("files_order_or_unique_invalid", "files not canonical"))
        without_root["members"] = sorted(members, key=lambda item: item.get("sample_id", ""))
        without_root["files"] = sorted(files, key=lambda item: item.get("path", ""))
        if sha256(canonical_json_bytes(without_root)) != manifest.get("root_sha256"):
            errors.append(self._reason("root_hash_mismatch", "manifest root hash mismatch"))
        expected_contracts = {
            "canonical_json": "novel-agent-canonical-json/v1",
            "dataset_manifest": DATASET_SCHEMA,
            "source_chunk": "novel-agent-source-chunk/v1",
            "sample": SAMPLE_SCHEMA,
            "candidate": "book-atom-candidate/v1",
            "provenance": PROVENANCE_SCHEMA,
            "validation_report": VALIDATION_SCHEMA,
        }
        if (
            manifest.get("schema") != DATASET_SCHEMA
            or manifest.get("contract_versions") != expected_contracts
        ):
            errors.append(
                self._reason("manifest_schema_contract_invalid", "manifest schema contract invalid")
            )
        if not self._toolchain_is_valid(manifest.get("toolchain"), expected_contracts):
            errors.append(
                self._reason("manifest_toolchain_invalid", "manifest toolchain/schema invalid")
            )
        if not self._source_materials_are_valid(manifest.get("source_materials")):
            errors.append(
                self._reason(
                    "manifest_source_materials_invalid", "manifest source materials invalid"
                )
            )
        if not self._teacher_provenance_is_valid(manifest.get("teacher_provenance")):
            errors.append(
                self._reason(
                    "manifest_teacher_provenance_invalid",
                    "teacher profile/model/params/receipts invalid",
                )
            )
        if not self._decision_summary_is_valid(manifest.get("decision_summary")):
            errors.append(
                self._reason(
                    "manifest_decision_summary_invalid",
                    "accepted/rejected/revised summary invalid",
                )
            )
        metadata_records = self._dataset_member_records(row)
        expected_pipeline_versions = self._pipeline_versions(metadata_records)
        expected_metadata = {
            "toolchain": self._toolchain(expected_pipeline_versions, expected_contracts),
            "source_materials": self._source_materials(metadata_records),
            "teacher_provenance": self._teacher_provenance(metadata_records),
            "decision_summary": self._decision_summary(metadata_records),
        }
        for field, expected in expected_metadata.items():
            if canonical_json_bytes(manifest.get(field)) != canonical_json_bytes(expected):
                errors.append(
                    self._reason(
                        f"manifest_{field}_authority_mismatch",
                        f"manifest {field} differs from frozen dataset member authority",
                    )
                )
        if manifest.get("purpose") != "training" or manifest.get("language") != "zh-CN":
            errors.append(self._reason("purpose_invalid", "training purpose/language invalid"))
        roles = [item.get("role") for item in files if isinstance(item, dict)]
        if roles.count("provenance") != 1 or roles.count("validation_report") != 1:
            errors.append(
                self._reason("file_roles_invalid", "provenance/report file roles invalid")
            )
        if roles.count("samples") != 2 or set(roles) - {
            "samples",
            "provenance",
            "validation_report",
        }:
            errors.append(self._reason("file_roles_invalid", "training file roles invalid"))
        errors.extend(self._validate_manifest_files(manifest_path.parent, manifest))
        errors.extend(self._validate_member_closure(row, manifest_path.parent, manifest))
        result = "passed" if not errors else "failed"
        return {
            "schema": VALIDATION_SCHEMA,
            "dataset_id": dataset_id,
            "result": result,
            "errors": self._dedupe_reasons(errors),
            "root_sha256": manifest.get("root_sha256"),
            "manifest_sha256": sha256(manifest_raw),
            "diagnostics": manifest.get("diagnostics", {}),
        }

    @staticmethod
    def _toolchain_is_valid(value: Any, contracts: dict[str, str]) -> bool:
        """Validate distinct toolchain-stage identities committed by the manifest."""
        if not isinstance(value, dict):
            return False
        importer = value.get("importer")
        normalizer = value.get("normalizer")
        chunker = value.get("chunker")
        binder = value.get("binder")
        schemas = value.get("schemas")
        teacher_prompts = value.get("teacher_prompts")
        expected_schemas = {
            key: contracts[key]
            for key in (
                "dataset_manifest",
                "source_chunk",
                "sample",
                "candidate",
                "provenance",
                "validation_report",
            )
        }
        return (
            isinstance(importer, list)
            and all(
                isinstance(item, dict)
                and all(
                    isinstance(item.get(key), str) and item[key]
                    for key in ("document_id", "name", "version")
                )
                for item in importer
            )
            and isinstance(normalizer, list)
            and all(isinstance(item, str) and item for item in normalizer)
            and isinstance(chunker, list)
            and all(isinstance(item, dict) for item in chunker)
            and isinstance(binder, str)
            and bool(binder)
            and schemas == expected_schemas
            and isinstance(teacher_prompts, list)
            and all(isinstance(item, dict) for item in teacher_prompts)
        )

    @staticmethod
    def _source_materials_are_valid(value: Any) -> bool:
        required = {
            "document_id",
            "work_id",
            "source_format",
            "raw_asset_relpath",
            "raw_sha256",
            "canonical_asset_relpath",
            "canonical_sha256",
            "parser_name",
            "parser_version",
        }
        return isinstance(value, list) and all(
            isinstance(item, dict)
            and required.issubset(item)
            and all(isinstance(item[key], str) and item[key] for key in required)
            for item in value
        )

    @staticmethod
    def _teacher_provenance_is_valid(value: Any) -> bool:
        if not isinstance(value, dict):
            return False
        required = {"profiles", "attempts", "validator_receipts", "cross_review_receipts"}
        if set(value) != required or not all(isinstance(value[key], list) for key in required):
            return False
        profiles = value["profiles"]
        attempts = value["attempts"]
        profile_ids = {item.get("id") for item in profiles if isinstance(item, dict)}
        if len(profile_ids) != len(profiles) or None in profile_ids:
            return False
        for profile in profiles:
            if not all(
                isinstance(profile.get(key), str) and profile[key]
                for key in ("id", "resolved_model", "model_revision", "params_sha256")
            ) or not isinstance(profile.get("params"), dict):
                return False
        attempt_ids: set[str] = set()
        for attempt in attempts:
            if not isinstance(attempt, dict) or not all(
                isinstance(attempt.get(key), str) and attempt[key]
                for key in (
                    "id",
                    "teacher_profile_id",
                    "resolved_model",
                    "model_revision",
                    "params_sha256",
                    "request_sha256",
                    "raw_sha256",
                    "parsed_sha256",
                    "filtered_sha256",
                )
            ):
                return False
            if attempt["teacher_profile_id"] not in profile_ids or attempt["id"] in attempt_ids:
                return False
            attempt_ids.add(attempt["id"])
        for receipt in value["validator_receipts"]:
            if not isinstance(receipt, dict) or receipt.get("attempt_id") not in attempt_ids:
                return False
        for receipt in value["cross_review_receipts"]:
            if (
                not isinstance(receipt, dict)
                or receipt.get("reviewer_attempt_id") not in attempt_ids
            ):
                return False
        return True

    @staticmethod
    def _decision_summary_is_valid(value: Any) -> bool:
        if not isinstance(value, dict) or set(value) != {"sample_records", "candidates"}:
            return False
        for group in value.values():
            if not isinstance(group, dict) or not all(
                isinstance(group.get(key), int) and group[key] >= 0
                for key in ("accepted", "rejected", "revoked", "revised")
            ):
                return False
            if not isinstance(group.get("decision_ids"), list) or not all(
                isinstance(item, str) and item for item in group["decision_ids"]
            ):
                return False
        return True

    def _toolchain(
        self, pipeline_versions: dict[str, Any], contract_versions: dict[str, str]
    ) -> dict[str, Any]:
        importer_normalizer = pipeline_versions.get("importer_normalizer", [])
        return {
            "importer": [
                {
                    "document_id": item["document_id"],
                    "name": item["parser_name"],
                    "version": item["parser_version"],
                }
                for item in importer_normalizer
            ],
            "normalizer": sorted(
                {
                    str(item["normalizer"])
                    for item in importer_normalizer
                    if isinstance(item, dict) and isinstance(item.get("normalizer"), str)
                }
            ),
            "chunker": pipeline_versions.get("chunker", []),
            "binder": pipeline_versions.get("binder"),
            "schemas": {
                "dataset_manifest": contract_versions["dataset_manifest"],
                "source_chunk": contract_versions["source_chunk"],
                "sample": contract_versions["sample"],
                "candidate": contract_versions["candidate"],
                "provenance": contract_versions["provenance"],
                "validation_report": contract_versions["validation_report"],
            },
            "teacher_prompts": pipeline_versions.get("teacher_prompts", []),
        }

    def _source_materials(self, records: Sequence[sqlite3.Row]) -> list[dict[str, Any]]:
        document_ids = sorted({str(record["document_id"]) for record in records})
        if not document_ids:
            return []
        marks = ",".join("?" for _ in document_ids)
        return [
            _row(row)
            for row in self.connection.execute(
                f"""
                SELECT id AS document_id,work_id,source_format,
                       raw_asset_relpath,raw_sha256,canonical_asset_relpath,
                       canonical_sha256,parser_name,parser_version
                FROM mf_source_document WHERE id IN ({marks}) ORDER BY id
                """,
                tuple(document_ids),
            )
        ]

    def _dataset_member_records(self, row: sqlite3.Row) -> list[sqlite3.Row]:
        """Load full records through frozen member rows, not manifest metadata."""
        members = self.connection.execute(
            "SELECT sample_record_id FROM mf_training_dataset_member "
            "WHERE dataset_id=? ORDER BY ordinal",
            (row["id"],),
        ).fetchall()
        records = self.connection.execute(
            """
            SELECT r.*
            FROM mf_training_dataset_member m
            JOIN mf_sample_record r ON r.id=m.sample_record_id
            WHERE m.dataset_id=?
            ORDER BY m.ordinal
            """,
            (row["id"],),
        ).fetchall()
        if len(records) != len(members):
            # A foreign key normally makes this unreachable, but fail closed if a
            # damaged database is validated with foreign-key enforcement disabled.
            raise ValueError("frozen dataset member record missing")
        return records

    def _validate_manifest_files(
        self, root: Path, manifest: dict[str, Any]
    ) -> list[dict[str, Any]]:
        errors: list[dict[str, Any]] = []
        files = manifest.get("files") if isinstance(manifest.get("files"), list) else []
        listed: set[str] = set()
        for item in files:
            if not isinstance(item, dict):
                continue
            path = item.get("path")
            if not isinstance(path, str):
                errors.append(self._reason("dataset_file_entry_invalid", "文件清单路径无效"))
                continue
            try:
                safe_child(root, path)
            except Mf1DataError:
                errors.append(
                    self._reason("dataset_file_path_invalid", "数据集文件路径无效", path=path)
                )
                continue
            listed.add(path)
        actual = {
            path.relative_to(root).as_posix()
            for path in root.rglob("*")
            if path.is_file() and path.name != "manifest.json"
        }
        for relpath in sorted(actual - listed):
            errors.append(
                self._reason("dataset_unlisted_file", "数据集存在未列出的文件", path=relpath)
            )
        for relpath in sorted(listed - actual):
            errors.append(self._reason("dataset_file_missing", "数据集文件缺失", path=relpath))
        for file in files:
            if not isinstance(file, dict):
                errors.append(self._reason("dataset_file_entry_invalid", "文件清单项无效"))
                continue
            try:
                raw = safe_child(root, file["path"]).read_bytes()
            except (OSError, KeyError, TypeError, Mf1DataError):
                errors.append(
                    self._reason("dataset_file_missing", "数据集文件缺失", path=file.get("path"))
                )
                continue
            if len(raw) != file.get("size") or sha256(raw) != file.get("sha256"):
                errors.append(
                    self._reason(
                        "dataset_file_hash_mismatch",
                        "数据集文件 hash/size 不匹配",
                        path=file.get("path"),
                    )
                )
        return errors

    def _validate_member_closure(
        self, row: sqlite3.Row, root: Path, manifest: dict[str, Any]
    ) -> list[dict[str, Any]]:
        errors: list[dict[str, Any]] = []
        members = manifest.get("members") if isinstance(manifest.get("members"), list) else []
        manifest_by_id = {
            str(item.get("sample_id")): item for item in members if isinstance(item, dict)
        }
        db_members = self.connection.execute(
            "SELECT * FROM mf_training_dataset_member WHERE dataset_id=? ORDER BY ordinal",
            (row["id"],),
        ).fetchall()
        db_by_id = {str(item["sample_id"]): item for item in db_members}
        if set(manifest_by_id) != set(db_by_id) or len(db_members) != row["member_count"]:
            errors.append(
                self._reason("manifest_db_members_mismatch", "manifest 与 DB 成员闭包不匹配")
            )
        expected_members = [
            {
                "sample_id": str(item["sample_id"]),
                "sample_record_id": str(item["sample_record_id"]),
                "work_id": str(item["work_id"]),
                "chunk_id": str(item["chunk_id"]),
                "split": str(item["split"]),
                "relpath": f"{item['split']}.jsonl",
                "record_sha256": str(item["record_sha256"]),
                "partition": str(item["split"]),
                "training_eligibility": "eligible",
            }
            for item in db_members
        ]
        if members != sorted(expected_members, key=lambda item: item["sample_id"]):
            errors.append(
                self._reason("manifest_db_members_mismatch", "manifest members differ from DB")
            )
        db_splits = [
            _row(item)
            for item in self.connection.execute(
                "SELECT work_id,split,assignment_reason FROM mf_training_dataset_split "
                "WHERE dataset_id=? ORDER BY work_id",
                (row["id"],),
            )
        ]
        expected_splits = [
            {
                "work_id": str(item["work_id"]),
                "split": str(item["partition"]),
                "assignment_reason": str(item["reason"]),
            }
            for item in self._partition_assignments(str(row["partition_plan_id"]))
            if item["partition"] in {"train", "validation"}
        ]
        manifest_plan = manifest.get("partition_plan")
        if (
            not isinstance(manifest_plan, dict)
            or manifest_plan.get("id") != row["partition_plan_id"]
        ):
            errors.append(
                self._reason("manifest_db_partition_mismatch", "manifest partition differs from DB")
            )
        if db_splits != expected_splits:
            errors.append(
                self._reason("dataset_db_splits_mismatch", "dataset splits differ from frozen plan")
            )
        sample_records: dict[str, dict[str, Any]] = {}
        for file in manifest.get("files", []):
            if not isinstance(file, dict) or file.get("role") != "samples":
                continue
            try:
                lines = safe_child(root, str(file["path"])).read_text(encoding="utf-8").splitlines()
                for line in lines:
                    value = json.loads(line)
                    if canonical_json_bytes(value).decode("utf-8") != line:
                        raise ValueError("noncanonical JSONL")
                    sample_id = str(value.get("sample_id"))
                    if sample_id in sample_records:
                        raise ValueError("duplicate sample")
                    sample_records[sample_id] = value
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, Mf1DataError):
                errors.append(self._reason("samples_jsonl_invalid", "samples JSONL 无效"))
        if set(sample_records) != set(manifest_by_id):
            errors.append(
                self._reason("samples_member_mapping_mismatch", "JSONL 与 manifest 成员不匹配")
            )
        for sample_id, member in manifest_by_id.items():
            sample = sample_records.get(sample_id)
            db = db_by_id.get(sample_id)
            if sample is None or db is None:
                continue
            if (
                sample.get("schema") != SAMPLE_SCHEMA
                or sha256(canonical_json_bytes(sample)) != member.get("record_sha256")
                or member.get("record_sha256") != db["record_sha256"]
                or member.get("sample_record_id") != db["sample_record_id"]
                or member.get("work_id") != db["work_id"]
                or member.get("chunk_id") != db["chunk_id"]
                or member.get("split") != db["split"]
                or member.get("relpath") != f"{db['split']}.jsonl"
            ):
                errors.append(
                    self._reason(
                        "sample_member_mapping_mismatch",
                        "sample/manifest/DB 映射不匹配",
                        sample_id=sample_id,
                    )
                )
        provenance_files = [
            file
            for file in manifest.get("files", [])
            if isinstance(file, dict) and file.get("role") == "provenance"
        ]
        provenance: dict[str, dict[str, Any]] = {}
        if len(provenance_files) == 1:
            try:
                lines = (
                    safe_child(root, str(provenance_files[0]["path"]))
                    .read_text(encoding="utf-8")
                    .splitlines()
                )
                for line in lines:
                    value = json.loads(line)
                    if canonical_json_bytes(value).decode("utf-8") != line:
                        raise ValueError("noncanonical provenance")
                    sample_id = str(value.get("sample_id"))
                    if sample_id in provenance:
                        raise ValueError("duplicate provenance")
                    provenance[sample_id] = value
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, Mf1DataError):
                errors.append(self._reason("provenance_jsonl_invalid", "provenance JSONL 无效"))
        if set(provenance) != set(manifest_by_id):
            errors.append(
                self._reason("provenance_member_mapping_mismatch", "provenance 与成员不匹配")
            )
        for sample_id, item in provenance.items():
            member = manifest_by_id.get(sample_id)
            sample = sample_records.get(sample_id)
            if member is None or sample is None:
                continue
            if (
                item.get("schema") != PROVENANCE_SCHEMA
                or item.get("sample_record_id") != member.get("sample_record_id")
                or item.get("work_id") != member.get("work_id")
                or item.get("chunk_id") != member.get("chunk_id")
                or item.get("split") != member.get("split")
                or item.get("record_sha256") != member.get("record_sha256")
                or item.get("provenance") != sample.get("provenance")
            ):
                errors.append(
                    self._reason(
                        "provenance_member_mapping_mismatch",
                        "provenance/sample/manifest 映射不匹配",
                        sample_id=sample_id,
                    )
                )
        report_files = [
            file
            for file in manifest.get("files", [])
            if isinstance(file, dict) and file.get("role") == "validation_report"
        ]
        if len(report_files) == 1:
            try:
                report_raw = safe_child(root, str(report_files[0]["path"])).read_bytes()
                report = json.loads(report_raw.decode("utf-8"))
                if (
                    report_raw != canonical_line(report)
                    or report.get("schema") != VALIDATION_SCHEMA
                    or report.get("dataset_id") != row["id"]
                    or report.get("result") != "passed"
                    or sha256(report_raw) != row["validation_report_sha256"]
                ):
                    raise ValueError("report mismatch")
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, Mf1DataError):
                errors.append(self._reason("validation_report_invalid", "validation report 无效"))
        db_validations = self.connection.execute(
            "SELECT validator,version,result,report_asset_relpath,report_sha256 "
            "FROM mf_training_dataset_validation WHERE dataset_id=? ORDER BY id",
            (row["id"],),
        ).fetchall()
        if len(db_validations) != 1:
            errors.append(
                self._reason(
                    "validation_db_closure_invalid", "dataset needs one validation receipt"
                )
            )
        elif len(report_files) == 1:
            validation = db_validations[0]
            report_file = report_files[0]
            if (
                validation["validator"] != "mf2-local-authority-validator"
                or validation["version"] != "1"
                or validation["result"] != "passed"
                or Path(str(validation["report_asset_relpath"])).name != report_file.get("path")
                or validation["report_sha256"] != report_file.get("sha256")
                or validation["report_asset_relpath"] != row["validation_report_relpath"]
                or validation["report_sha256"] != row["validation_report_sha256"]
            ):
                errors.append(
                    self._reason(
                        "validation_db_closure_invalid",
                        "validation receipt differs from manifest/database",
                    )
                )
        return errors

    # ------------------------------------------------------------------
    # Record internals

    def _chunk(self, chunk_id: str, project_id: str) -> sqlite3.Row:
        row = self.connection.execute(
            """
            SELECT c.*,d.project_id,d.work_id,d.canonical_asset_relpath,
                   d.canonical_sha256,d.canonical_codepoints
            FROM mf_source_chunk c JOIN mf_source_document d ON d.id=c.document_id
            WHERE c.id=?
            """,
            (chunk_id,),
        ).fetchone()
        if row is None:
            raise _error("source_chunk_not_found", "来源 chunk 不存在", 404)
        if str(row["project_id"]) != project_id:
            raise _error("sample_record_chunk_project_mismatch", "chunk 不属于目标项目")
        return row

    def _validate_record_candidates(
        self, chunk: sqlite3.Row, candidate_ids: Sequence[str]
    ) -> list[dict[str, Any]]:
        if len(set(candidate_ids)) != len(candidate_ids):
            raise _error("sample_record_candidate_duplicate", "聚合样本不能重复引用 candidate", 422)
        candidates: list[dict[str, Any]] = []
        for candidate_id in candidate_ids:
            candidate = self.candidates.get_candidate(candidate_id)
            reasons = self._candidate_reasons(candidate, str(chunk["id"]))
            if reasons:
                raise _error(
                    "sample_record_candidate_ineligible",
                    "candidate 不满足聚合 Gold 资格",
                    candidate_id=candidate_id,
                    reasons=reasons,
                )
            candidates.append(candidate)
        # Deterministic target order is explicit input order; ordinal 0..N-1 is frozen.
        return candidates

    def _candidate_reasons(self, candidate: dict[str, Any], chunk_id: str) -> list[dict[str, Any]]:
        reasons: list[dict[str, Any]] = []
        if candidate["chunk_id"] != chunk_id:
            reasons.append(self._reason("candidate_chunk_mismatch", "candidate 不属于同一 chunk"))
        if not candidate["is_current"]:
            reasons.append(
                self._reason("candidate_revision_stale", "candidate 不是 current revision")
            )
        if candidate["review_state"] != "accepted":
            reasons.append(self._reason("candidate_not_accepted", "candidate 未被本地人工接受"))
        if candidate["binding_status"] not in {"exact_unique", "manual"}:
            reasons.append(
                self._reason("candidate_binding_unresolved", "candidate 逐字证据未 resolved")
            )
        if len(candidate.get("bindings", [])) != 1:
            reasons.append(
                self._reason(
                    "candidate_binding_cardinality", "candidate 必须只有一个已复验 binding"
                )
            )
        active = [
            decision
            for decision in candidate.get("decisions", [])
            if decision["expected_review_revision"] == candidate["review_revision"] - 1
        ]
        if (
            len(active) != 1
            or active[0]["decision"] != "accepted"
            or active[0]["authority_kind"] != "human_local"
        ):
            reasons.append(
                self._reason(
                    "candidate_human_decision_missing",
                    "candidate 缺少当前 human_local accepted 决定",
                )
            )
        return reasons

    def _target(self, candidates: Sequence[dict[str, Any]]) -> dict[str, Any]:
        return {
            "schema": "book-atom-candidate/v1",
            "items": [candidate["payload"] for candidate in candidates],
        }

    def _insert_record_candidates(
        self, record_id: str, candidates: Sequence[dict[str, Any]]
    ) -> None:
        self.connection.executemany(
            "INSERT INTO mf_sample_record_candidate(record_id,candidate_id,ordinal) VALUES (?,?,?)",
            [(record_id, candidate["id"], ordinal) for ordinal, candidate in enumerate(candidates)],
        )

    def _record_row(self, record_id: str) -> sqlite3.Row:
        row = self.connection.execute(
            "SELECT * FROM mf_sample_record WHERE id=?", (record_id,)
        ).fetchone()
        if row is None:
            raise _error("sample_record_not_found", "样本记录不存在", 404)
        return row

    def _require_record_current(self, record: sqlite3.Row) -> None:
        current = self.connection.execute(
            "SELECT id FROM mf_sample_record WHERE root_id=? ORDER BY revision_no DESC LIMIT 1",
            (record["root_id"],),
        ).fetchone()
        if current is None or current["id"] != record["id"]:
            raise _error("sample_record_revision_stale", "只能操作 current 样本记录 revision")

    def _record_asset(self, record: sqlite3.Row) -> dict[str, Any]:
        raw = self.records.read(
            ImmutableAsset(
                str(record["target_asset_relpath"]),
                str(record["target_asset_sha256"]),
                int(record["target_asset_byte_count"]),
            )
        )
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise _error("sample_record_asset_invalid", "样本记录 target 不是有效 JSON") from error
        if raw != canonical_json_bytes(value) or value.get("schema") != "book-atom-candidate/v1":
            raise _error("sample_record_asset_invalid", "样本记录 target 不符合冻结契约")
        if not isinstance(value.get("items"), list) or len(value["items"]) != int(
            record["target_items_count"]
        ):
            raise _error("sample_record_asset_invalid", "样本记录 target items 数量不一致")
        return value

    def _record_candidates(self, record_id: str) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT candidate_id FROM mf_sample_record_candidate "
            "WHERE record_id=? ORDER BY ordinal",
            (record_id,),
        ).fetchall()
        return [self.candidates.get_candidate(str(row["candidate_id"])) for row in rows]

    def _record_eligibility(self, record: sqlite3.Row) -> list[dict[str, Any]]:
        reasons = self._record_constituent_eligibility(record)
        if record["review_state"] != "accepted":
            reasons.append(
                self._reason("record_not_accepted", "aggregate record 未经单独 human_local 批准")
            )
        else:
            active = self.connection.execute(
                "SELECT * FROM mf_sample_record_decision "
                "WHERE record_id=? AND expected_review_revision=?",
                (record["id"], int(record["review_revision"]) - 1),
            ).fetchall()
            if (
                len(active) != 1
                or active[0]["decision"] != "accepted"
                or active[0]["authority_kind"] != "human_local"
            ):
                reasons.append(
                    self._reason(
                        "record_human_decision_missing",
                        "aggregate record 缺少当前 human_local accepted 决定",
                    )
                )
        return reasons

    def _record_constituent_eligibility(self, record: sqlite3.Row) -> list[dict[str, Any]]:
        """Validate target/constituents before the independent aggregate decision."""

        reasons: list[dict[str, Any]] = []
        self._record_asset(record)
        candidates = self._record_candidates(str(record["id"]))
        if len(candidates) != int(record["target_items_count"]):
            reasons.append(
                self._reason(
                    "record_candidate_count_mismatch", "target items 与 constituent 数量不一致"
                )
            )
        for candidate in candidates:
            reasons.extend(
                {**reason, "candidate_id": candidate["id"]}
                for reason in self._candidate_reasons(candidate, str(record["chunk_id"]))
            )
        return reasons

    def _record_dict(self, record: sqlite3.Row, *, include_lineage: bool) -> dict[str, Any]:
        result = _row(record)
        result["target"] = self._record_asset(record)
        result["candidates"] = self._record_candidates(str(record["id"]))
        result["candidate_ids"] = [candidate["id"] for candidate in result["candidates"]]
        current = self.connection.execute(
            "SELECT id FROM mf_sample_record WHERE root_id=? ORDER BY revision_no DESC LIMIT 1",
            (record["root_id"],),
        ).fetchone()
        result["is_current"] = current is not None and current["id"] == record["id"]
        result["decisions"] = [
            _row(row)
            for row in self.connection.execute(
                "SELECT * FROM mf_sample_record_decision WHERE record_id=? ORDER BY created_at,id",
                (record["id"],),
            )
        ]
        reasons = self._record_eligibility(record)
        result["eligibility"] = {"eligible": not reasons, "reasons": reasons}
        if include_lineage:
            result["lineage"] = [
                {
                    "id": row["id"],
                    "parent_revision_id": row["parent_revision_id"],
                    "revision_no": row["revision_no"],
                    "review_state": row["review_state"],
                    "review_revision": row["review_revision"],
                    "target_items_count": row["target_items_count"],
                    "target_asset_sha256": row["target_asset_sha256"],
                    "created_at": row["created_at"],
                }
                for row in self.connection.execute(
                    "SELECT * FROM mf_sample_record WHERE root_id=? ORDER BY revision_no",
                    (record["root_id"],),
                )
            ]
        return result

    # ------------------------------------------------------------------
    # Dataset internals

    def _partition_plan(self, plan_id: str, project_id: str) -> sqlite3.Row:
        row = self.connection.execute(
            "SELECT * FROM mf_work_partition_plan WHERE id=?", (plan_id,)
        ).fetchone()
        if row is None:
            raise _error("partition_plan_not_found", "作品分区计划不存在", 404)
        if row["project_id"] != project_id:
            raise _error("training_dataset_partition_project_mismatch", "分区计划不属于目标项目")
        if row["state"] != "frozen":
            raise _error("training_dataset_partition_not_frozen", "发布前必须冻结作品分区计划")
        return row

    def _partition_assignments(self, plan_id: str) -> list[dict[str, Any]]:
        return [
            _row(row)
            for row in self.connection.execute(
                "SELECT * FROM mf_work_partition_assignment_snapshot "
                "WHERE plan_id=? ORDER BY work_id",
                (plan_id,),
            )
        ]

    def _current_records(self, project_id: str) -> list[sqlite3.Row]:
        return self.connection.execute(
            """
            SELECT r.* FROM mf_sample_record r WHERE r.project_id=?
              AND r.revision_no=(SELECT max(x.revision_no) FROM mf_sample_record x
                                 WHERE x.root_id=r.root_id)
            ORDER BY r.chunk_id,r.id
            """,
            (project_id,),
        ).fetchall()

    def _work_for_chunk(self, chunk_id: str) -> str:
        row = self.connection.execute(
            "SELECT d.work_id FROM mf_source_chunk c "
            "JOIN mf_source_document d ON d.id=c.document_id WHERE c.id=?",
            (chunk_id,),
        ).fetchone()
        if row is None:
            raise _error("source_chunk_not_found", "来源 chunk 不存在", 404)
        return str(row["work_id"])

    def _assigned_chunks(self, plan_id: str) -> list[dict[str, str]]:
        return [
            {
                "work_id": str(row["work_id"]),
                "chunk_id": str(row["chunk_id"]),
                "split": str(row["partition"]),
            }
            for row in self.connection.execute(
                """
                SELECT a.work_id,c.id AS chunk_id,a.partition
                FROM mf_work_partition_assignment_snapshot a
                JOIN mf_source_document d ON d.work_id=a.work_id
                JOIN mf_source_chunk c ON c.document_id=d.id
                WHERE a.plan_id=? AND a.partition IN ('train','validation')
                ORDER BY a.work_id,c.id
                """,
                (plan_id,),
            )
        ]

    def _chunk_payload(self, chunk_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        chunk = self.connection.execute(
            """
            SELECT c.*,d.work_id,d.canonical_asset_relpath,d.canonical_sha256,
                   d.canonical_codepoints,d.id AS document_id
            FROM mf_source_chunk c JOIN mf_source_document d ON d.id=c.document_id
            WHERE c.id=?
            """,
            (chunk_id,),
        ).fetchone()
        if chunk is None:
            raise _error("source_chunk_not_found", "来源 chunk 不存在", 404)
        text = self.candidates._canonical_source_text(chunk)  # same verified local authority
        paragraphs: list[dict[str, Any]] = []
        for row in self.connection.execute(
            """
            SELECT p.*,m.ordinal AS member_ordinal FROM mf_source_chunk_member m
            JOIN mf_source_paragraph p ON p.id=m.paragraph_id
            WHERE m.chunk_id=? ORDER BY m.ordinal
            """,
            (chunk_id,),
        ):
            start = max(int(row["char_start"]), int(chunk["char_start"]))
            end = min(int(row["char_end"]), int(chunk["char_end"]))
            if end <= start:
                raise _error("source_chunk_member_outside_range", "chunk 成员越界")
            paragraphs.append(
                {"paragraph_id": row["id"], "ord": row["member_ordinal"], "text": text[start:end]}
            )
        payload = {
            "schema": "novel-agent-source-chunk/v1",
            "document_id": chunk["document_id"],
            "work_id": chunk["work_id"],
            "volume_id": None,
            "chapter_id": chunk["node_id"],
            "chunk_id": chunk["id"],
            "paragraphs": paragraphs,
            "content_sha256": chunk["source_slice_sha256"],
            "task_options": {"atom_kinds": [], "allow_empty": True, "language": "zh-CN"},
        }
        return payload, _row(chunk)

    def _materialize_members(
        self, records: Sequence[sqlite3.Row], assignments: Sequence[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], dict[str, bytes], bytes]:
        splits = {str(item["work_id"]): str(item["partition"]) for item in assignments}
        jsonl: dict[str, list[bytes]] = {"train": [], "validation": []}
        provenance_lines: list[bytes] = []
        members: list[dict[str, Any]] = []
        for record in records:
            work_id = self._work_for_chunk(str(record["chunk_id"]))
            split = splits[work_id]
            source, chunk = self._chunk_payload(str(record["chunk_id"]))
            target = self._record_asset(record)
            candidate_ids = [
                candidate["id"] for candidate in self._record_candidates(str(record["id"]))
            ]
            decision = self.connection.execute(
                "SELECT * FROM mf_sample_record_decision WHERE record_id=? AND decision='accepted' "
                "ORDER BY expected_review_revision DESC LIMIT 1",
                (record["id"],),
            ).fetchone()
            sample_identity = {
                "sample_record_id": record["id"],
                "target_asset_sha256": record["target_asset_sha256"],
                "source_chunk_id": record["chunk_id"],
                "source_chunk_sha256": chunk["source_slice_sha256"],
            }
            sample_id = f"sample-{content_sha256(canonical_json_bytes(sample_identity))[:24]}"
            sample = {
                "schema": SAMPLE_SCHEMA,
                "sample_id": sample_id,
                "sample_record_id": record["id"],
                "messages": [
                    {"role": "system", "content": SYSTEM_MESSAGE},
                    {"role": "user", "content": canonical_json_bytes(source).decode("utf-8")},
                    {"role": "assistant", "content": canonical_json_bytes(target).decode("utf-8")},
                ],
                "provenance": {
                    "source_document_id": record["document_id"],
                    "source_chunk_id": record["chunk_id"],
                    "accepted_candidate_ids": candidate_ids,
                    "sample_record_decision_id": decision["id"],
                    "teacher_attempt_ids": self._teacher_attempt_ids(candidate_ids),
                    "decision_ids": self._candidate_decision_ids(candidate_ids),
                    "binder_version": "mf1b-exact-manual-binder/v1",
                },
                "quality": self._quality(candidate_ids, len(target["items"])),
            }
            raw = canonical_json(sample)
            record_hash = sha256(raw)
            jsonl[split].append(raw + b"\n")
            provenance_lines.append(
                canonical_json(
                    {
                        "schema": PROVENANCE_SCHEMA,
                        "sample_id": sample_id,
                        "sample_record_id": record["id"],
                        "work_id": work_id,
                        "chunk_id": record["chunk_id"],
                        "split": split,
                        "record_sha256": record_hash,
                        "source_document_sha256": chunk["canonical_sha256"],
                        "source_chunk_sha256": chunk["source_slice_sha256"],
                        "provenance": sample["provenance"],
                    }
                )
                + b"\n"
            )
            members.append(
                {
                    "sample_id": sample_id,
                    "sample_record_id": record["id"],
                    "work_id": work_id,
                    "chunk_id": record["chunk_id"],
                    "split": split,
                    "relpath": f"{split}.jsonl",
                    "record_sha256": record_hash,
                    "partition": split,
                    "training_eligibility": "eligible",
                }
            )
        return (
            members,
            {key: b"".join(value) for key, value in jsonl.items()},
            b"".join(provenance_lines),
        )

    def _pipeline_versions(self, records: Sequence[sqlite3.Row]) -> dict[str, Any]:
        chunk_ids = sorted({str(record["chunk_id"]) for record in records})
        marks = ",".join("?" for _ in chunk_ids)
        rows = self.connection.execute(
            f"""
            SELECT c.id AS chunk_id,d.id AS document_id,d.parser_name,d.parser_version,
                   p.id AS chunk_plan_id,p.algorithm,p.min_chars,p.max_chars
            FROM mf_source_chunk c
            JOIN mf_source_document d ON d.id=c.document_id
            JOIN mf_source_chunk_plan p ON p.id=c.chunk_plan_id
            WHERE c.id IN ({marks}) ORDER BY c.id
            """,
            tuple(chunk_ids),
        ).fetchall()
        candidate_ids = sorted(
            {
                str(candidate["id"])
                for record in records
                for candidate in self._record_candidates(str(record["id"]))
            }
        )
        prompts: list[dict[str, Any]] = []
        if candidate_ids:
            candidate_marks = ",".join("?" for _ in candidate_ids)
            prompts = [
                _row(row)
                for row in self.connection.execute(
                    f"""
                    SELECT DISTINCT r.prompt_id,r.prompt_sha256,r.role
                    FROM mf_atom_candidate c
                    JOIN mf_distillation_attempt_atom_attempt l ON l.atom_attempt_id=c.attempt_id
                    JOIN mf_distillation_attempt a ON a.id=l.distillation_attempt_id
                    JOIN mf_teacher_role_binding r ON r.id=a.role_binding_id
                    WHERE c.id IN ({candidate_marks})
                    ORDER BY r.role,r.prompt_id,r.prompt_sha256
                    """,
                    tuple(candidate_ids),
                )
            ]
        return {
            "importer_normalizer": [
                {
                    "document_id": row["document_id"],
                    "parser_name": row["parser_name"],
                    "parser_version": row["parser_version"],
                    "normalizer": "mf1-canonical-source-normalizer/v1",
                }
                for row in rows
            ],
            "chunker": [
                {
                    "chunk_id": row["chunk_id"],
                    "chunk_plan_id": row["chunk_plan_id"],
                    "algorithm": row["algorithm"],
                    "min_chars": row["min_chars"],
                    "max_chars": row["max_chars"],
                }
                for row in rows
            ],
            "binder": "mf1b-exact-manual-binder/v1",
            "teacher_prompts": prompts,
        }

    def _teacher_provenance(self, records: Sequence[sqlite3.Row]) -> dict[str, Any]:
        candidate_ids = sorted(
            {
                str(candidate["id"])
                for record in records
                for candidate in self._record_candidates(str(record["id"]))
            }
        )
        if not candidate_ids:
            return {
                "profiles": [],
                "attempts": [],
                "validator_receipts": [],
                "cross_review_receipts": [],
            }
        marks = ",".join("?" for _ in candidate_ids)
        attempts = [
            _row(row)
            for row in self.connection.execute(
                f"""
                SELECT DISTINCT a.id,a.teacher_profile_id,a.role_binding_id,a.resolved_model,
                       a.model_revision,a.params_sha256,a.prompt_sha256,a.schema_sha256,
                       a.source_sha256,a.chunk_plan_sha256,a.request_sha256,a.raw_sha256,
                       a.parsed_sha256,a.filtered_sha256,a.provider_request_id,a.state,
                       a.parse_status,a.validation_status
                FROM mf_atom_candidate c
                JOIN mf_distillation_attempt_atom_attempt l ON l.atom_attempt_id=c.attempt_id
                JOIN mf_distillation_attempt a ON a.id=l.distillation_attempt_id
                WHERE c.id IN ({marks}) ORDER BY a.id
                """,
                tuple(candidate_ids),
            )
        ]
        attempt_ids = [str(item["id"]) for item in attempts]
        profile_ids = sorted({str(item["teacher_profile_id"]) for item in attempts})
        profiles: list[dict[str, Any]] = []
        if profile_ids:
            profile_marks = ",".join("?" for _ in profile_ids)
            profiles = [
                {
                    **_row(row),
                    "params": json.loads(str(row["params_json"])),
                }
                for row in self.connection.execute(
                    f"""
                    SELECT t.id,t.provider_profile_id,t.model_snapshot_id,t.requested_model,
                           t.resolved_model,t.model_revision,t.model_family,t.params_json,
                           t.params_sha256,t.probe_receipt_sha256,t.revision
                    FROM mf_teacher_profile t WHERE t.id IN ({profile_marks}) ORDER BY t.id
                    """,
                    tuple(profile_ids),
                )
            ]
            for profile in profiles:
                profile.pop("params_json")
        validator_receipts: list[dict[str, Any]] = []
        if attempt_ids:
            attempt_marks = ",".join("?" for _ in attempt_ids)
            validator_receipts = [
                _row(row)
                for row in self.connection.execute(
                    f"""
                    SELECT id,attempt_id,candidate_id,validator,version,input_sha256,result,
                           report_sha256,report_byte_count
                    FROM mf_distillation_validator_receipt
                    WHERE attempt_id IN ({attempt_marks}) ORDER BY id
                    """,
                    tuple(attempt_ids),
                )
            ]
        cross_review_receipts = [
            _row(row)
            for row in self.connection.execute(
                f"""
                SELECT r.id,r.unit_id,r.reviewer_attempt_id,r.role,r.verdict,
                       r.rationale_sha256,r.rationale_byte_count,r.suggested_candidate_id
                FROM mf_cross_review_receipt r
                JOIN mf_cross_review_unit u ON u.id=r.unit_id
                WHERE u.target_candidate_id IN ({marks}) ORDER BY r.id
                """,
                tuple(candidate_ids),
            )
        ]
        return {
            "profiles": profiles,
            "attempts": attempts,
            "validator_receipts": validator_receipts,
            "cross_review_receipts": cross_review_receipts,
        }

    def _decision_summary(self, records: Sequence[sqlite3.Row]) -> dict[str, Any]:
        record_roots = sorted({str(record["root_id"]) for record in records})
        record_marks = ",".join("?" for _ in record_roots)
        record_rows = self.connection.execute(
            f"SELECT * FROM mf_sample_record WHERE root_id IN ({record_marks}) ORDER BY id",
            tuple(record_roots),
        ).fetchall()
        record_ids = [str(row["id"]) for row in record_rows]
        record_decisions: list[sqlite3.Row] = []
        if record_ids:
            marks = ",".join("?" for _ in record_ids)
            record_decisions = self.connection.execute(
                f"SELECT * FROM mf_sample_record_decision WHERE record_id IN ({marks}) ORDER BY id",
                tuple(record_ids),
            ).fetchall()
        candidates = [
            candidate
            for record in records
            for candidate in self._record_candidates(str(record["id"]))
        ]
        candidate_roots = sorted({str(candidate["root_id"]) for candidate in candidates})
        candidate_rows: list[sqlite3.Row] = []
        candidate_decisions: list[sqlite3.Row] = []
        if candidate_roots:
            marks = ",".join("?" for _ in candidate_roots)
            candidate_rows = self.connection.execute(
                f"SELECT * FROM mf_atom_candidate WHERE root_id IN ({marks}) ORDER BY id",
                tuple(candidate_roots),
            ).fetchall()
            candidate_ids = [str(row["id"]) for row in candidate_rows]
            id_marks = ",".join("?" for _ in candidate_ids)
            candidate_decisions = self.connection.execute(
                f"SELECT * FROM mf_atom_decision WHERE candidate_id IN ({id_marks}) ORDER BY id",
                tuple(candidate_ids),
            ).fetchall()

        def summarize(
            rows: Sequence[sqlite3.Row], decisions: Sequence[sqlite3.Row]
        ) -> dict[str, Any]:
            return {
                "accepted": sum(row["decision"] == "accepted" for row in decisions),
                "rejected": sum(row["decision"] == "rejected" for row in decisions),
                "revoked": sum(row["decision"] == "revoked" for row in decisions),
                "revised": sum(int(row["revision_no"]) > 1 for row in rows),
                "decision_ids": sorted(str(row["id"]) for row in decisions),
            }

        return {
            "sample_records": summarize(record_rows, record_decisions),
            "candidates": summarize(candidate_rows, candidate_decisions),
        }

    def _teacher_attempt_ids(self, candidate_ids: Sequence[str]) -> list[str]:
        if not candidate_ids:
            return []
        marks = ",".join("?" for _ in candidate_ids)
        return [
            str(row[0])
            for row in self.connection.execute(
                f"""
                SELECT DISTINCT l.distillation_attempt_id FROM mf_atom_candidate c
                JOIN mf_distillation_attempt_atom_attempt l ON l.atom_attempt_id=c.attempt_id
                WHERE c.id IN ({marks}) ORDER BY l.distillation_attempt_id
                """,
                tuple(candidate_ids),
            )
        ]

    def _candidate_decision_ids(self, candidate_ids: Sequence[str]) -> list[str]:
        if not candidate_ids:
            return []
        marks = ",".join("?" for _ in candidate_ids)
        return [
            str(row[0])
            for row in self.connection.execute(
                f"SELECT id FROM mf_atom_decision WHERE candidate_id IN ({marks}) ORDER BY id",
                tuple(candidate_ids),
            )
        ]

    def _quality(self, candidate_ids: Sequence[str], item_count: int) -> dict[str, Any]:
        risk = "low"
        difficult = False
        if candidate_ids:
            marks = ",".join("?" for _ in candidate_ids)
            rows = self.connection.execute(
                f"""
                SELECT u.risk,r.role FROM mf_cross_review_unit u
                JOIN mf_atom_candidate c ON c.id=u.target_candidate_id
                LEFT JOIN mf_distillation_attempt_atom_attempt l ON l.atom_attempt_id=c.attempt_id
                LEFT JOIN mf_distillation_attempt a ON a.id=l.distillation_attempt_id
                LEFT JOIN mf_teacher_role_binding r ON r.id=a.role_binding_id
                WHERE c.id IN ({marks})
                """,
                tuple(candidate_ids),
            ).fetchall()
            priorities = {"low": 0, "medium": 1, "high": 2}
            for row in rows:
                if row["risk"] in priorities and priorities[str(row["risk"])] > priorities[risk]:
                    risk = str(row["risk"])
                difficult = difficult or row["role"] == "difficult_sample_generator"
        return {
            "risk": risk,
            "validation_status": "passed",
            "review_status": "accepted",
            "empty_sample": item_count == 0,
            "difficult_sample": difficult,
        }

    def _prepublish_diagnostics(
        self,
        plan: sqlite3.Row,
        assignments: Sequence[dict[str, Any]],
        records: Sequence[dict[str, Any]],
    ) -> dict[str, Any]:
        blockers: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        by_work = {str(item["work_id"]): str(item["partition"]) for item in assignments}
        works = [
            {
                **_row(row),
                "partition": by_work[str(row["id"])],
            }
            for row in self.connection.execute(
                "SELECT * FROM mf_source_work WHERE project_id=? ORDER BY id",
                (plan["project_id"],),
            )
            if str(row["id"]) in by_work
        ]
        documents = [
            {**_row(row), "partition": by_work[str(row["work_id"])]}
            for row in self.connection.execute(
                "SELECT * FROM mf_source_document WHERE project_id=? ORDER BY id",
                (plan["project_id"],),
            )
            if str(row["work_id"]) in by_work
        ]
        cross_document: list[dict[str, Any]] = []
        for field in ("raw_sha256", "canonical_sha256"):
            groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for document in documents:
                groups[str(document[field])].append(document)
            for digest, group in groups.items():
                splits = sorted({str(item["partition"]) for item in group})
                if len(splits) > 1:
                    finding = {
                        "kind": f"duplicate_{field}",
                        "sha256": digest,
                        "documents": sorted(str(item["id"]) for item in group),
                        "splits": splits,
                    }
                    cross_document.append(finding)
                    blockers.append(
                        self._reason("source_hash_cross_split", "相同来源资产跨 split", **finding)
                    )
        identity_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for work in works:
            identity_groups[str(work["identity_key"])].append(work)
        identity_findings = []
        for identity, group in identity_groups.items():
            splits = sorted({str(item["partition"]) for item in group})
            if len(splits) > 1:
                finding = {
                    "identity_key": identity,
                    "work_ids": sorted(str(item["id"]) for item in group),
                    "splits": splits,
                }
                identity_findings.append(finding)
                blockers.append(
                    self._reason(
                        "work_identity_cross_split", "同一作品 identity 跨 split", **finding
                    )
                )
        aliases = [
            {**_row(row), "partition": by_work[str(row["work_id"])]}
            for row in self.connection.execute(
                "SELECT * FROM mf_source_alias WHERE project_id=? ORDER BY id",
                (plan["project_id"],),
            )
            if str(row["work_id"]) in by_work
        ]
        alias_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for alias in aliases:
            alias_groups[str(alias["display_name"]).strip().casefold()].append(alias)
        alias_findings = []
        for key, group in alias_groups.items():
            splits = sorted({str(item["partition"]) for item in group})
            if key and len(splits) > 1:
                finding = {
                    "normalized_alias": key,
                    "work_ids": sorted({str(item["work_id"]) for item in group}),
                    "splits": splits,
                }
                alias_findings.append(finding)
                blockers.append(
                    self._reason("work_alias_cross_split", "相同作品别名跨 split", **finding)
                )
        ngram = self._ngram_diagnostic(documents)
        for finding in ngram["findings"]:
            blockers.append(
                self._reason(
                    "chinese_ngram_cross_split", "中文字符 n-gram 显示跨 split 污染", **finding
                )
            )
        chunk_overlap = self._chunk_overlap_diagnostic(plan)
        for finding in chunk_overlap["findings"]:
            blockers.append(
                self._reason(
                    "chunk_quote_cross_split_overlap", "quote/chunk 原文跨 split 重叠", **finding
                )
            )
        distributions = self._distributions(records)
        test_assignments = [
            {
                "work_id": item["work_id"],
                "identity_key": item["identity_key"],
                "state": "sealed_assignment_only",
            }
            for item in assignments
            if item["partition"] == "test"
        ]
        if not test_assignments:
            warnings.append(
                self._reason(
                    "sealed_test_assignment_missing", "当前冻结计划没有 sealed test assignment"
                )
            )
        return {
            "source_hash_duplicates": {"status": "computed", "findings": cross_document},
            "work_identity_mapping": {"status": "computed", "findings": identity_findings},
            "alias_edition_mapping": {
                "status": "partial",
                "findings": alias_findings,
                "note": "仅有 display_name/identity_key；显式再版关系字段未实现，不能伪造完整映射",
            },
            "chinese_ngram_contamination": ngram,
            "quote_chunk_overlap": chunk_overlap,
            "distributions": distributions,
            "sealed_test_assignments": {
                "status": "computed",
                "targets_included": False,
                "items": test_assignments,
            },
            "blockers": blockers,
            "warnings": warnings,
        }

    def _ngram_diagnostic(self, documents: Sequence[dict[str, Any]], n: int = 16) -> dict[str, Any]:
        indexes: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        for document in documents:
            if document["partition"] not in {"train", "validation", "test"}:
                continue
            text = self._document_text(document)
            chinese = "".join(_CHINESE.findall(text))
            for index in range(max(0, len(chinese) - n + 1)):
                indexes[str(document["partition"])][chinese[index : index + n]].add(
                    str(document["id"])
                )
        findings: list[dict[str, Any]] = []
        pairs = (("train", "validation"), ("train", "test"), ("validation", "test"))
        for left, right in pairs:
            shared = sorted(set(indexes[left]) & set(indexes[right]))
            if shared:
                findings.append(
                    {
                        "left_split": left,
                        "right_split": right,
                        "ngram_length": n,
                        "shared_count": len(shared),
                        "sample_sha256": [content_sha256(value) for value in shared[:20]],
                    }
                )
        return {"status": "computed", "ngram_length": n, "findings": findings}

    def _chunk_overlap_diagnostic(self, plan: sqlite3.Row) -> dict[str, Any]:
        groups: dict[str, list[dict[str, str]]] = defaultdict(list)
        rows = self.connection.execute(
            """
            SELECT c.id,c.source_slice_sha256,a.partition,d.work_id FROM mf_source_chunk c
            JOIN mf_source_document d ON d.id=c.document_id
            JOIN mf_work_partition_assignment_snapshot a ON a.work_id=d.work_id
            WHERE a.plan_id=? AND a.partition IN ('train','validation','test')
            """,
            (plan["id"],),
        )
        for row in rows:
            groups[str(row["source_slice_sha256"])].append(
                {
                    "chunk_id": str(row["id"]),
                    "work_id": str(row["work_id"]),
                    "split": str(row["partition"]),
                }
            )
        findings = []
        for digest, items in groups.items():
            splits = sorted({item["split"] for item in items})
            if len(splits) > 1:
                findings.append({"source_slice_sha256": digest, "splits": splits, "items": items})
        return {
            "status": "partial",
            "findings": findings,
            "note": (
                "精确 chunk hash 已计算；跨不同切块边界的近似 quote overlap "
                "尚无权威字段，未伪造结果"
            ),
        }

    def _distributions(self, records: Sequence[dict[str, Any]]) -> dict[str, Any]:
        atom_kinds: Counter[str] = Counter()
        risks: Counter[str] = Counter()
        empty = 0
        difficult = 0
        for item in records:
            record = self._record_row(str(item["record_id"]))
            target = self._record_asset(record)
            empty += int(not target["items"])
            candidates = self._record_candidates(str(record["id"]))
            for candidate in candidates:
                atom_kinds[candidate["payload"]["atom_kind"]] += 1
            quality = self._quality(
                [candidate["id"] for candidate in candidates], len(target["items"])
            )
            risks[quality["risk"]] += 1
            difficult += int(quality["difficult_sample"])
        return {
            "status": "computed",
            "record_count": len(records),
            "empty_sample_count": empty,
            "difficult_sample_count": difficult,
            "risk": dict(sorted(risks.items())),
            "atom_kind": dict(sorted(atom_kinds.items())),
        }

    def _document_text(self, document: dict[str, Any]) -> str:
        relpath = str(document["canonical_asset_relpath"])
        pure = PurePosixPath(relpath)
        if pure.is_absolute() or ".." in pure.parts or "\\" in relpath or ":" in relpath:
            raise _error("source_asset_path_invalid", "来源 canonical 资产路径无效")
        path = (self.data_home / Path(*pure.parts)).resolve()
        if not path.is_relative_to((self.data_home / "source-assets").resolve()):
            raise _error("source_asset_path_invalid", "来源 canonical 资产路径无效")
        try:
            text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise _error("source_asset_unreadable", "无法读取来源 canonical 资产") from error
        if content_sha256(text) != document["canonical_sha256"] or len(text) != int(
            document["canonical_codepoints"]
        ):
            raise _error("source_asset_hash_mismatch", "来源 canonical 资产复验失败")
        return text

    def _dataset_row(self, dataset_id: str) -> sqlite3.Row:
        row = self.connection.execute(
            "SELECT * FROM mf_training_dataset WHERE id=?", (dataset_id,)
        ).fetchone()
        if row is None:
            raise _error("training_dataset_not_found", "不可变训练数据集不存在", 404)
        return row

    def _dataset_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        result = _row(row)
        result["splits"] = [
            _row(item)
            for item in self.connection.execute(
                "SELECT * FROM mf_training_dataset_split WHERE dataset_id=? ORDER BY split,work_id",
                (row["id"],),
            )
        ]
        result["members"] = [
            _row(item)
            for item in self.connection.execute(
                "SELECT * FROM mf_training_dataset_member WHERE dataset_id=? ORDER BY ordinal",
                (row["id"],),
            )
        ]
        result["validations"] = [
            _row(item)
            for item in self.connection.execute(
                "SELECT * FROM mf_training_dataset_validation "
                "WHERE dataset_id=? ORDER BY created_at,id",
                (row["id"],),
            )
        ]
        return result

    def _read_workspace_asset(self, relpath: str, expected_sha256: str) -> bytes:
        path = safe_child(self.workspace_root, relpath)
        try:
            raw = path.read_bytes()
        except OSError as error:
            raise _error("training_dataset_asset_unreadable", "无法读取数据集资产") from error
        if sha256(raw) != expected_sha256:
            raise _error("training_dataset_asset_hash_mismatch", "数据集资产 hash 不匹配")
        return raw

    @staticmethod
    def _reason(code: str, message: str, **details: Any) -> dict[str, Any]:
        return {"code": code, "message": message, "details": details}

    @staticmethod
    def _dedupe_reasons(items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        unique: dict[bytes, dict[str, Any]] = {}
        for item in items:
            unique[canonical_json_bytes(item)] = item
        return [unique[key] for key in sorted(unique)]
