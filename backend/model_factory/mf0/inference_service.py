from __future__ import annotations

import hashlib
import io
import json
import os
import shlex
import shutil
import sqlite3
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from model_factory.autodl.profiles import AutoDLError, RemoteProfile, get_profile
from model_factory.autodl.remote_tasks import (
    REMOTE_TASK_STATES,
    RemoteTask,
    _validate_runtime_manifest,
    current_toolchain_lock_sha256,
    find_remote_task_by_request,
    get_remote_task,
    has_succeeded_bootstrap,
    next_remote_task_queue_seq,
    remote_runtime_paths,
    remote_task_queue_status,
    transition_remote_task,
)
from model_factory.autodl.ssh import REMOTE_ROOT, SshBackend, ensure_instance_marker
from model_factory.mf0.contracts import (
    CONFIG_DIR,
    PROMPT_PATH,
    RESPONSE_SCHEMA_PATH,
    base_inference_runner_path,
    current_selection_contract_hashes,
    load_model_lock,
    sha256_file,
    toolchain_lock_path,
)
from model_factory.mf0.gold_service import GoldAuthoringError, validate_gold_generation
from model_factory.mf0.selection import canonical_json, filesystem_path
from model_factory.mf0.selection_service import get_selection_generation, list_selection_generations


INFERENCE_PHASE = "mf0_base_inference"
PAIR_CONFIRMATION = "run-real-base-model-selection"
PAIR_SCHEMA = "model-factory-mf0-base-inference-pair/v1"
RUN_SCHEMA = "model-factory-mf0-base-inference-run/v1"
OUTPUT_SCHEMA = "model-factory-mf0-base-inference-output/v1"
SUBMISSION_SCHEMA = "model-factory-autodl-submission/v1"
RECONCILE_SCHEMA = "model-factory-autodl-reconcile/v1"
PHASE_RECEIPT_SCHEMA = "nmf-phase-receipt/v1"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _json_object(raw: bytes, *, code: str, message: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise AutoDLError(code, message) from error
    if not isinstance(payload, dict):
        raise AutoDLError(code, message)
    return payload


def _canonical_line(payload: dict[str, Any]) -> bytes:
    return canonical_json(payload) + b"\n"


def _safe_local_child(root: Path, relpath: str) -> Path:
    pure = PurePosixPath(relpath)
    if pure.is_absolute() or not pure.parts or any(part in {"", ".", ".."} for part in pure.parts):
        raise AutoDLError("local_artifact_path_invalid", "本地推理产物路径无效")
    candidate = root.joinpath(*pure.parts).resolve()
    resolved_root = root.resolve()
    if candidate != resolved_root and resolved_root not in candidate.parents:
        raise AutoDLError("local_artifact_path_invalid", "本地推理产物路径越界")
    return candidate


def _write_nonreplace(path: Path, data: bytes) -> str:
    path = filesystem_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = _sha256(data)
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.partial"
    try:
        with temporary.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError as error:
            if path.read_bytes() != data:
                raise AutoDLError(
                    "local_inference_artifact_conflict",
                    "本地推理产物已存在且内容冲突",
                    status_code=409,
                ) from error
    finally:
        temporary.unlink(missing_ok=True)
    return digest


def _deterministic_zip(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(
        buffer, "w", compression=zipfile.ZIP_STORED, strict_timestamps=True
    ) as archive:
        for relpath in sorted(files):
            pure = PurePosixPath(relpath)
            if pure.is_absolute() or any(part in {"", ".", ".."} for part in pure.parts):
                raise AutoDLError("inference_bundle_path_invalid", "推理 Run Bundle 成员路径无效")
            info = zipfile.ZipInfo(relpath, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, files[relpath])
    return buffer.getvalue()


def _model_candidates() -> list[dict[str, Any]]:
    return [
        {
            "candidate_id": item["id"],
            "repository": item["repository"],
            "revision": item["revision"],
            "thinking": item["thinking"],
        }
        for item in load_model_lock()["candidates"]
    ]


def _latest_current_selection(selection_output_root: Path) -> dict[str, Any] | None:
    for summary in list_selection_generations(selection_output_root):
        if summary["contract_status"] == "current":
            context = get_selection_generation(
                selection_output_root, summary["generation_id"], require_current=True
            )
            manifest_bytes = filesystem_path(context["manifest_path"]).read_bytes()
            return {
                "generation_id": summary["generation_id"],
                "root_sha256": summary["root_sha256"],
                "manifest_sha256": _sha256(manifest_bytes),
                "chunk_count": summary["chunk_count"],
                "contract_status": "current",
            }
    return None


def _gold_row(
    connection: sqlite3.Connection,
    *,
    gold_generation_id: str | None = None,
    selection_generation_id: str | None = None,
) -> sqlite3.Row | None:
    clauses = ["state = 'frozen'"]
    values: list[Any] = []
    if gold_generation_id is not None:
        clauses.append("id = ?")
        values.append(gold_generation_id)
    if selection_generation_id is not None:
        clauses.append("selection_generation_id = ?")
        values.append(selection_generation_id)
    return connection.execute(
        f"""
        SELECT * FROM mf0_selection_gold_generation
        WHERE {" AND ".join(clauses)}
        ORDER BY created_at DESC, id DESC LIMIT 1
        """,
        tuple(values),
    ).fetchone()


def _validated_gold_summary(
    connection: sqlite3.Connection,
    *,
    selection_output_root: Path,
    gold_root: Path,
    row: sqlite3.Row,
) -> dict[str, Any]:
    manifest_path = _safe_local_child(gold_root, str(row["manifest_relpath"]))
    validation = validate_gold_generation(
        manifest_path,
        selection_output_root=selection_output_root,
        connection=connection,
        expected_root_sha256=str(row["root_sha256"]),
        expected_manifest_sha256=str(row["manifest_sha256"]),
    )
    return {
        "gold_generation_id": validation["gold_generation_id"],
        "selection_generation_id": validation["selection_generation_id"],
        "root_sha256": validation["root_sha256"],
        "manifest_sha256": validation["manifest_sha256"],
        "record_count": validation["record_count"],
        "item_count": validation["item_count"],
        "state": "frozen",
    }


def _has_succeeded_training_preflight(connection: sqlite3.Connection, *, profile_id: str) -> bool:
    lock_sha256 = current_toolchain_lock_sha256()
    row = connection.execute(
        """
        SELECT 1 FROM autodl_preflight_attempt
        WHERE profile_id = ? AND phase = 'training' AND state = 'succeeded'
          AND toolchain_lock_sha256 = ?
        LIMIT 1
        """,
        (profile_id, lock_sha256),
    ).fetchone()
    return row is not None


def _selection_all_chunks_active(
    connection: sqlite3.Connection,
    selection_generation_id: str,
) -> bool:
    row = connection.execute(
        """
        SELECT 1
        FROM mf0_selection_chunk_lifecycle_event AS event
        WHERE event.selection_generation_id = ?
          AND event.revision = (
              SELECT MAX(latest.revision)
              FROM mf0_selection_chunk_lifecycle_event AS latest
              WHERE latest.selection_generation_id = event.selection_generation_id
                AND latest.chunk_id = event.chunk_id
          )
          AND event.action = 'deleted'
        LIMIT 1
        """,
        (selection_generation_id,),
    ).fetchone()
    return row is None


def get_inference_readiness(
    connection: sqlite3.Connection,
    *,
    selection_output_root: Path,
    gold_root: Path,
    profile_id: str,
) -> dict[str, Any]:
    selection = _latest_current_selection(selection_output_root)
    gold: dict[str, Any] | None = None
    if selection is not None:
        row = _gold_row(connection, selection_generation_id=selection["generation_id"])
        if row is not None:
            try:
                gold = _validated_gold_summary(
                    connection,
                    selection_output_root=selection_output_root,
                    gold_root=gold_root,
                    row=row,
                )
            except GoldAuthoringError:
                gold = None

    profile = None
    if profile_id:
        try:
            profile = get_profile(connection, profile_id)
        except AutoDLError as error:
            if error.code != "profile_not_found":
                raise
    lock_sha256 = current_toolchain_lock_sha256()
    gates = {
        "selection_current": selection is not None,
        "selection_exact_200": bool(selection and selection["chunk_count"] == 200),
        "selection_all_chunks_active": bool(
            selection
            and _selection_all_chunks_active(connection, str(selection["generation_id"]))
        ),
        "gold_frozen": gold is not None,
        "profile_enabled": bool(profile and profile.enabled),
        "host_key_confirmed": bool(profile and profile.hostkey_confirmed_at),
        "instance_bound": bool(profile and profile.instance_marker),
        "toolchain_bootstrap_succeeded": bool(
            profile
            and has_succeeded_bootstrap(
                connection, profile_id=profile.id, toolchain_lock_sha256=lock_sha256
            )
        ),
        "training_preflight_succeeded": bool(
            profile and _has_succeeded_training_preflight(connection, profile_id=profile.id)
        ),
    }
    return {
        "selection": selection,
        "gold": gold,
        "profile_id": profile_id,
        "gates": gates,
        "ready": all(gates.values()),
        "candidates": _model_candidates(),
        "caveat": "双模型真实输出完成后仍未评分、未盲评、未形成基础模型推荐。",
    }


def _pair_id() -> str:
    return (
        f"mf0-inference-pair-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
    )


def _run_id(pair_id: str, candidate_id: str) -> str:
    digest = hashlib.sha256(f"{pair_id}:{candidate_id}".encode()).hexdigest()[:20]
    return f"mf0-inference-run-{digest}"


def _bundle_files(
    *,
    context: dict[str, Any],
    candidate: dict[str, Any],
    pair_id: str,
    gold: dict[str, Any],
) -> tuple[bytes, dict[str, Any]]:
    generation_dir = Path(context["manifest_path"]).parent
    selection_manifest = context["manifest"]
    source_files: dict[str, bytes] = {
        "selection/manifest.json": filesystem_path(context["manifest_path"]).read_bytes(),
        "contracts/prompt.txt": PROMPT_PATH.read_bytes(),
        "contracts/response-schema.json": RESPONSE_SCHEMA_PATH.read_bytes(),
        "contracts/model-lock.json": (CONFIG_DIR / "model-candidates.lock.json").read_bytes(),
        "contracts/selection-gate.json": (CONFIG_DIR / "model-selection-gate.v1.json").read_bytes(),
    }
    for chunk in selection_manifest["chunks"]:
        relpath = str(chunk["input_relpath"])
        source_files[f"selection/{relpath}"] = filesystem_path(
            generation_dir / relpath
        ).read_bytes()

    file_members = [
        {"relpath": path, "size": len(data), "sha256": _sha256(data)}
        for path, data in sorted(source_files.items())
    ]
    lock = load_model_lock()
    runtime = lock["base_ab_runtime"]
    without_root = {
        "schema": RUN_SCHEMA,
        "pair_id": pair_id,
        "run_id": _run_id(pair_id, candidate["id"]),
        "phase": INFERENCE_PHASE,
        "language": "zh-CN",
        "capability": "book_atom_extraction",
        "candidate": {
            "id": candidate["id"],
            "repository": candidate["repository"],
            "revision": candidate["revision"],
            "thinking": candidate["thinking"],
            "chat_template_kwargs": candidate["chat_template_kwargs"],
        },
        "selection": {
            "generation_id": selection_manifest["generation_id"],
            "root_sha256": selection_manifest["root_sha256"],
            "manifest_sha256": _sha256(source_files["selection/manifest.json"]),
            "chunk_count": selection_manifest["chunk_count"],
            "partition": "model_selection",
            "training_eligibility": "never",
        },
        "gold": {
            "generation_id": gold["gold_generation_id"],
            "root_sha256": gold["root_sha256"],
            "manifest_sha256": gold["manifest_sha256"],
            "included_in_bundle": False,
        },
        "contracts": {
            **current_selection_contract_hashes(),
            "toolchain_lock": sha256_file(toolchain_lock_path()),
            "base_inference_runner": sha256_file(base_inference_runner_path()),
        },
        "runtime": runtime,
        "files": file_members,
        "root_algorithm": "sha256(jcs(manifest_without_root_sha256))",
    }
    root_sha256 = _sha256(canonical_json(without_root))
    manifest = {**without_root, "root_sha256": root_sha256}
    files = {**source_files, "run-manifest.json": _canonical_line(manifest)}
    return _deterministic_zip(files), manifest


def create_inference_pair(
    connection: sqlite3.Connection,
    *,
    data_home: Path,
    selection_output_root: Path,
    gold_root: Path,
    profile_id: str,
    selection_generation_id: str,
    gold_generation_id: str,
    confirmation: str,
) -> dict[str, Any]:
    if confirmation != PAIR_CONFIRMATION:
        raise AutoDLError(
            "inference_confirmation_required", "必须明确确认运行真实基础模型选型", status_code=409
        )
    readiness = get_inference_readiness(
        connection,
        selection_output_root=selection_output_root,
        gold_root=gold_root,
        profile_id=profile_id,
    )
    if not readiness["ready"]:
        failed = [name for name, passed in readiness["gates"].items() if not passed]
        raise AutoDLError(
            "inference_not_ready",
            "真实双模型推理前置条件尚未满足",
            status_code=409,
            details={"failed_gates": failed},
        )
    if readiness["selection"]["generation_id"] != selection_generation_id:
        raise AutoDLError("selection_generation_not_current", "所选选型 generation 不是当前契约")
    if readiness["gold"]["gold_generation_id"] != gold_generation_id:
        raise AutoDLError("gold_generation_not_current", "所选 Gold 不是当前有效冻结 generation")
    context = get_selection_generation(
        selection_output_root, selection_generation_id, require_current=True
    )
    gold_row = _gold_row(connection, gold_generation_id=gold_generation_id)
    if gold_row is None:
        raise AutoDLError(
            "gold_generation_not_found", "冻结 Gold generation 不存在", status_code=404
        )
    gold = _validated_gold_summary(
        connection,
        selection_output_root=selection_output_root,
        gold_root=gold_root,
        row=gold_row,
    )
    if gold["selection_generation_id"] != selection_generation_id:
        raise AutoDLError("gold_selection_mismatch", "冻结 Gold 与选型 generation 不匹配")

    existing_pair = connection.execute(
        """
        SELECT * FROM mf0_base_inference_pair
        WHERE selection_generation_id = ? AND gold_generation_id = ?
        """,
        (selection_generation_id, gold_generation_id),
    ).fetchone()
    if existing_pair is not None:
        if existing_pair["profile_id"] != profile_id:
            raise AutoDLError(
                "inference_pair_already_bound",
                "当前选型与 Gold 已绑定到另一个 AutoDL Profile",
                status_code=409,
            )
        return get_inference_pair(connection, str(existing_pair["id"]))

    pair_id = _pair_id()
    pairs_root = data_home / "workspace" / "mf0" / "base-inference" / "pairs"
    final_dir = pairs_root / pair_id
    staging_dir = pairs_root / f".p-{uuid.uuid4().hex}"
    staging_dir.mkdir(parents=True)
    run_rows: list[tuple[Any, ...]] = []
    lock = load_model_lock()
    try:
        runtime_manifest, runtime_manifest_sha256, bootstrap_task = _bootstrap_runtime_manifest(
            connection,
            data_home=data_home,
            profile_id=profile_id,
            lock_sha256=current_toolchain_lock_sha256(),
        )
        (staging_dir / "runtime-manifest.json").write_bytes(runtime_manifest)
        for candidate in lock["candidates"]:
            bundle, manifest = _bundle_files(
                context=context, candidate=candidate, pair_id=pair_id, gold=gold
            )
            run_id = manifest["run_id"]
            relpath = (
                f"workspace/mf0/base-inference/pairs/{pair_id}/runs/"
                f"{candidate['id']}/run-bundle.zip"
            )
            target = staging_dir / "runs" / candidate["id"] / "run-bundle.zip"
            target.parent.mkdir(parents=True)
            target.write_bytes(bundle)
            run_rows.append(
                (
                    run_id,
                    pair_id,
                    candidate["id"],
                    candidate["repository"],
                    candidate["revision"],
                    candidate["thinking"],
                    json.dumps(
                        candidate["chat_template_kwargs"], sort_keys=True, separators=(",", ":")
                    ),
                    relpath,
                    _sha256(bundle),
                    manifest["root_sha256"],
                )
            )
        staging_dir.rename(final_dir)
        selection_manifest_bytes = filesystem_path(context["manifest_path"]).read_bytes()
        hashes = current_selection_contract_hashes()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO mf0_base_inference_pair(
                    id, profile_id, selection_generation_id, selection_manifest_sha256,
                    selection_root_sha256, gold_generation_id, gold_manifest_sha256,
                    gold_root_sha256, model_lock_sha256, selection_gate_sha256,
                    response_schema_sha256, prompt_sha256, toolchain_lock_sha256,
                    bootstrap_task_id, runtime_manifest_relpath, runtime_manifest_sha256,
                    chunk_count, confirmation
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pair_id,
                    profile_id,
                    selection_generation_id,
                    _sha256(selection_manifest_bytes),
                    context["manifest"]["root_sha256"],
                    gold_generation_id,
                    gold["manifest_sha256"],
                    gold["root_sha256"],
                    hashes["model_lock"],
                    hashes["selection_gate"],
                    hashes["response_schema"],
                    hashes["prompt"],
                    current_toolchain_lock_sha256(),
                    bootstrap_task.id,
                    (
                        f"workspace/mf0/base-inference/pairs/{pair_id}/"
                        "runtime-manifest.json"
                    ),
                    runtime_manifest_sha256,
                    context["manifest"]["chunk_count"],
                    confirmation,
                ),
            )
            connection.executemany(
                """
                INSERT INTO mf0_base_inference_run(
                    id, pair_id, candidate_id, repository, revision, thinking,
                    chat_template_kwargs_json, bundle_relpath, bundle_sha256,
                    bundle_root_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                run_rows,
            )
            connection.commit()
        except sqlite3.IntegrityError as error:
            connection.rollback()
            shutil.rmtree(final_dir, ignore_errors=True)
            if "mf0_base_inference_has_deleted_chunks" in str(error):
                raise AutoDLError(
                    "inference_selection_chunk_deleted",
                    "选型 generation 有已删除 chunk，不能创建正式推理 pair",
                    status_code=409,
                ) from error
            raise
        except BaseException:
            connection.rollback()
            shutil.rmtree(final_dir, ignore_errors=True)
            raise
    except BaseException:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    return get_inference_pair(connection, pair_id)


def _pair_row(connection: sqlite3.Connection, pair_id: str) -> sqlite3.Row:
    row = connection.execute(
        "SELECT * FROM mf0_base_inference_pair WHERE id = ?", (pair_id,)
    ).fetchone()
    if row is None:
        raise AutoDLError("inference_pair_not_found", "双模型推理任务不存在", status_code=404)
    return row


def _latest_attempt(
    connection: sqlite3.Connection, run_id: str
) -> tuple[sqlite3.Row, RemoteTask] | None:
    row = connection.execute(
        """
        SELECT * FROM mf0_base_inference_attempt
        WHERE run_id = ? ORDER BY attempt_no DESC LIMIT 1
        """,
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    return row, get_remote_task(connection, str(row["remote_task_id"]))


def get_inference_pair(connection: sqlite3.Connection, pair_id: str) -> dict[str, Any]:
    pair = _pair_row(connection, pair_id)
    run_summaries: list[dict[str, Any]] = []
    for run in connection.execute(
        "SELECT * FROM mf0_base_inference_run WHERE pair_id = ? ORDER BY candidate_id", (pair_id,)
    ).fetchall():
        attempt = _latest_attempt(connection, str(run["id"]))
        task = attempt[1] if attempt is not None else None
        state = (
            "succeeded"
            if run["output_manifest_sha256"] is not None
            else (task.state if task is not None else "planned")
        )
        run_summaries.append(
            {
                "plan_run_id": run["id"],
                "candidate_id": run["candidate_id"],
                "repository": run["repository"],
                "revision": run["revision"],
                "state": state,
                "remote_task_id": task.id if task is not None else None,
                "completed_chunks": int(run["completed_chunks"]),
                "total_chunks": int(pair["chunk_count"]),
                "output_manifest_sha256": run["output_manifest_sha256"],
                "error_code": task.error_code if task is not None else None,
                "request_id": task.request_id if task is not None else None,
            }
        )
    outputs_ready = len(run_summaries) == 2 and all(
        item["state"] == "succeeded" and item["completed_chunks"] == item["total_chunks"]
        for item in run_summaries
    )
    states = {item["state"] for item in run_summaries}
    if outputs_ready:
        state = "outputs_ready"
    elif states & {"queued", "submitting", "running", "remote_unknown"}:
        state = "running"
    elif "failed" in states:
        state = "failed"
    else:
        state = "planned"
    return {
        "schema": PAIR_SCHEMA,
        "id": pair["id"],
        "profile_id": pair["profile_id"],
        "selection_generation_id": pair["selection_generation_id"],
        "gold_generation_id": pair["gold_generation_id"],
        "runtime_manifest_sha256": pair["runtime_manifest_sha256"],
        "state": state,
        "two_real_outputs_ready": outputs_ready,
        "created_at": pair["created_at"],
        "runs": run_summaries,
    }


def list_inference_pairs(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT id FROM mf0_base_inference_pair ORDER BY created_at DESC, id DESC"
    ).fetchall()
    return [get_inference_pair(connection, str(row["id"])) for row in rows]


def _inference_run(connection: sqlite3.Connection, pair_id: str, candidate_id: str) -> sqlite3.Row:
    row = connection.execute(
        """
        SELECT run.* FROM mf0_base_inference_run AS run
        WHERE run.pair_id = ? AND run.candidate_id = ?
        """,
        (pair_id, candidate_id),
    ).fetchone()
    if row is None:
        raise AutoDLError("inference_candidate_not_found", "基础模型候选不存在", status_code=404)
    return row


def create_inference_remote_task(
    connection: sqlite3.Connection,
    *,
    pair_id: str,
    candidate_id: str,
    request_id: str,
) -> tuple[RemoteTask, sqlite3.Row, bool]:
    pair = _pair_row(connection, pair_id)
    run = _inference_run(connection, pair_id, candidate_id)
    if run["output_manifest_sha256"] is not None:
        raise AutoDLError("inference_output_immutable", "该候选真实输出已经冻结", status_code=409)
    if candidate_id != "qwen25-7b-instruct":
        baseline = _inference_run(connection, pair_id, "qwen25-7b-instruct")
        if (
            baseline["output_manifest_sha256"] is None
            or int(baseline["completed_chunks"]) != int(pair["chunk_count"])
        ):
            raise AutoDLError(
                "inference_baseline_required",
                "必须先完成并冻结 Qwen2.5 基线输出",
                status_code=409,
            )
    def validate_replay(existing: RemoteTask) -> tuple[RemoteTask, sqlite3.Row, bool]:
        linked = connection.execute(
            """
            SELECT run_id FROM mf0_base_inference_attempt WHERE remote_task_id = ?
            """,
            (existing.id,),
        ).fetchone()
        if (
            existing.phase != INFERENCE_PHASE
            or existing.profile_id != pair["profile_id"]
            or linked is None
            or linked["run_id"] != run["id"]
        ):
            raise AutoDLError(
                "request_id_conflict", "request_id 已用于其他远程任务", status_code=409
            )
        return existing, run, False

    existing = find_remote_task_by_request(connection, request_id)
    if existing is not None:
        return validate_replay(existing)

    task_id = f"remote-task-{uuid.uuid4().hex}"
    remote_run_id = f"mf0-{INFERENCE_PHASE}-{uuid.uuid4().hex}"
    runner_sha256 = sha256_file(base_inference_runner_path())
    fingerprint = _sha256(
        canonical_json(
            {
                "profile_id": pair["profile_id"],
                "phase": INFERENCE_PHASE,
                "pair_id": pair_id,
                "candidate_id": candidate_id,
                "bundle_sha256": run["bundle_sha256"],
                "runner_sha256": runner_sha256,
                "toolchain_lock_sha256": pair["toolchain_lock_sha256"],
            }
        )
    )
    try:
        connection.execute("BEGIN IMMEDIATE")
        existing = find_remote_task_by_request(connection, request_id)
        if existing is not None:
            connection.rollback()
            return validate_replay(existing)
        attempt_no = (
            int(
                connection.execute(
                    "SELECT COUNT(*) AS count FROM mf0_base_inference_attempt WHERE run_id = ?",
                    (run["id"],),
                ).fetchone()["count"]
            )
            + 1
        )
        queue_seq = next_remote_task_queue_seq(connection, str(pair["profile_id"]))
        connection.execute(
            """
            INSERT INTO autodl_remote_task(
                id, profile_id, phase, attempt_no, request_id, run_id, input_fingerprint,
                state, queue_seq, runner_sha256, toolchain_lock_sha256, remote_relpath
            ) VALUES (?, ?, ?, 1, ?, ?, ?, 'queued', ?, ?, ?, ?)
            """,
            (
                task_id,
                pair["profile_id"],
                INFERENCE_PHASE,
                request_id,
                remote_run_id,
                fingerprint,
                queue_seq,
                runner_sha256,
                pair["toolchain_lock_sha256"],
                f"jobs/{task_id}",
            ),
        )
        connection.execute(
            """
            INSERT INTO mf0_base_inference_attempt(run_id, remote_task_id, attempt_no)
            VALUES (?, ?, ?)
            """,
            (run["id"], task_id, attempt_no),
        )
        connection.commit()
    except sqlite3.Error as error:
        connection.rollback()
        existing = find_remote_task_by_request(connection, request_id)
        if existing is not None:
            return validate_replay(existing)
        raise AutoDLError(
            "remote_task_conflict", "创建 AutoDL 远程任务失败", status_code=409
        ) from error
    except BaseException:
        connection.rollback()
        raise
    return get_remote_task(connection, task_id), run, True


def _bootstrap_runtime_manifest(
    connection: sqlite3.Connection, *, data_home: Path, profile_id: str, lock_sha256: str
) -> tuple[bytes, str, RemoteTask]:
    row = connection.execute(
        """
        SELECT * FROM autodl_remote_task
        WHERE profile_id = ? AND phase = 'bootstrap_toolchain'
          AND toolchain_lock_sha256 = ? AND state = 'succeeded'
        ORDER BY finished_at DESC, id DESC LIMIT 1
        """,
        (profile_id, lock_sha256),
    ).fetchone()
    if row is None:
        raise AutoDLError("toolchain_bootstrap_required", "尚无有效的工具链 bootstrap")
    task = RemoteTask.from_row(row)
    path = data_home / "workspace" / "autodl" / "remote-tasks" / task.id / "runtime-manifest.json"
    try:
        raw = path.read_bytes()
        phase_raw = _safe_local_child(data_home, str(task.phase_receipt_relpath)).read_bytes()
    except (OSError, TypeError) as error:
        raise AutoDLError(
            "bootstrap_runtime_manifest_missing", "本地 bootstrap runtime manifest 缺失"
        ) from error
    phase = _json_object(
        phase_raw, code="bootstrap_phase_receipt_invalid", message="bootstrap 阶段收据无效"
    )
    if phase.get("runtime_manifest_sha256") != _sha256(raw):
        raise AutoDLError(
            "bootstrap_runtime_manifest_hash_mismatch", "bootstrap runtime manifest 哈希不一致"
        )
    _validate_runtime_manifest(raw, task=task)
    return raw, _sha256(raw), task


def _pair_runtime_manifest(
    connection: sqlite3.Connection,
    *,
    data_home: Path,
    pair: sqlite3.Row,
) -> tuple[bytes, str]:
    try:
        task = get_remote_task(connection, str(pair["bootstrap_task_id"]))
    except AutoDLError as error:
        raise AutoDLError(
            "inference_runtime_manifest_invalid",
            "推理 pair 绑定的 bootstrap task 不存在",
        ) from error
    if (
        task.profile_id != pair["profile_id"]
        or task.phase != "bootstrap_toolchain"
        or task.state != "succeeded"
        or task.toolchain_lock_sha256 != pair["toolchain_lock_sha256"]
    ):
        raise AutoDLError(
            "inference_runtime_manifest_invalid",
            "推理 pair 绑定的 bootstrap task 身份无效",
        )
    path = _safe_local_child(data_home, str(pair["runtime_manifest_relpath"]))
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise AutoDLError(
            "inference_runtime_manifest_missing",
            "推理 pair 冻结的 runtime manifest 缺失",
        ) from error
    digest = _sha256(raw)
    if digest != pair["runtime_manifest_sha256"]:
        raise AutoDLError(
            "inference_runtime_manifest_hash_mismatch",
            "推理 pair 冻结的 runtime manifest 哈希不一致",
        )
    _validate_runtime_manifest(raw, task=task)
    return raw, digest


def _remote_task_dir(task: RemoteTask) -> str:
    return f"{REMOTE_ROOT}/{task.remote_relpath}"


def _remote_paths(task: RemoteTask) -> dict[str, str]:
    root = _remote_task_dir(task)
    output_root = f"{root}/outputs/base-inference/{task.run_id}"
    return {
        "root": root,
        "runner": f"{root}/mf0_base_inference.py",
        "inputs": f"{root}/inputs",
        "bundle": f"{root}/inputs/run-bundle.zip",
        "runtime_manifest": f"{root}/runtime-manifest.json",
        "submission": f"{root}/receipts/submission.json",
        "phase": f"{root}/receipts/phases/{INFERENCE_PHASE}.json",
        "output_manifest": f"{output_root}/output-manifest.json",
        "output_bundle": f"{output_root}/output-bundle.zip",
    }


def _stage(session: Any, path: str, data: bytes, expected_sha256: str) -> None:
    if session.exists(path):
        if _sha256(session.read_bytes(path)) != expected_sha256:
            raise AutoDLError("remote_upload_hash_mismatch", "远端推理输入已存在但哈希不一致")
        return
    try:
        session.write_exclusive(path, data)
    except AutoDLError as error:
        if (
            error.code != "remote_write_conflict"
            or _sha256(session.read_bytes(path)) != expected_sha256
        ):
            raise
    if _sha256(session.read_bytes(path)) != expected_sha256:
        raise AutoDLError("remote_upload_hash_mismatch", "远端推理输入上传后哈希不一致")


def _validate_submission(
    raw: bytes,
    *,
    task: RemoteTask,
    run: sqlite3.Row,
    runtime_manifest_sha256: str,
) -> dict[str, Any]:
    payload = _json_object(raw, code="inference_submission_invalid", message="推理提交收据无效")
    if raw != _canonical_line(payload):
        raise AutoDLError("inference_submission_invalid", "推理提交收据不是规范 JSON")
    expected = {
        "schema": SUBMISSION_SCHEMA,
        "plan_run_id": run["id"],
        "request_id": task.request_id,
        "run_id": task.run_id,
        "phase": INFERENCE_PHASE,
        "runner_sha256": task.runner_sha256,
        "toolchain_lock_sha256": task.toolchain_lock_sha256,
        "bundle_sha256": run["bundle_sha256"],
        "runtime_manifest_sha256": runtime_manifest_sha256,
        "run_manifest_root_sha256": run["bundle_root_sha256"],
        "task_dir": _remote_task_dir(task),
    }
    for key, value in expected.items():
        if payload.get(key) != value:
            raise AutoDLError("inference_submission_invalid", f"推理提交收据字段不匹配：{key}")
    if payload.get("state") not in {"submitted", "running", "failed"}:
        raise AutoDLError("inference_submission_invalid", "推理提交收据状态无效")
    return payload


def _prepare_submission_assets(
    *,
    connection: sqlite3.Connection,
    data_home: Path,
    task: RemoteTask,
    run: sqlite3.Row,
) -> tuple[bytes, bytes, str, bytes, dict[str, str], Path]:
    bundle_path = _safe_local_child(data_home, str(run["bundle_relpath"]))
    try:
        bundle = bundle_path.read_bytes()
    except OSError as error:
        raise AutoDLError("inference_bundle_missing", "本地推理 Run Bundle 缺失") from error
    if _sha256(bundle) != run["bundle_sha256"]:
        raise AutoDLError("inference_bundle_hash_mismatch", "本地推理 Run Bundle 哈希不一致")
    pair = _pair_row(connection, str(run["pair_id"]))
    runtime_manifest, runtime_manifest_sha256 = _pair_runtime_manifest(
        connection,
        data_home=data_home,
        pair=pair,
    )
    runner = base_inference_runner_path().read_bytes()
    paths = _remote_paths(task)
    artifact_dir = data_home / "workspace" / "autodl" / "remote-tasks" / task.id
    _write_nonreplace(artifact_dir / "runtime-manifest.json", runtime_manifest)
    return (
        bundle,
        runtime_manifest,
        runtime_manifest_sha256,
        runner,
        paths,
        artifact_dir,
    )


def submit_inference_task(
    *,
    connection: sqlite3.Connection,
    data_home: Path,
    backend: SshBackend,
    profile: RemoteProfile,
    secret: str | None,
    known_hosts_path: Path,
    task: RemoteTask,
    run: sqlite3.Row,
) -> RemoteTask:
    if task.phase != INFERENCE_PHASE:
        raise AutoDLError("remote_task_phase_mismatch", "远程任务不是基础模型推理")
    if task.state in {"running", "succeeded", "failed"}:
        return task
    if task.state == "queued" and not remote_task_queue_status(
        connection, task.id
    )["claimable"]:
        return task
    previous = task.state
    try:
        (
            bundle,
            runtime_manifest,
            runtime_manifest_sha256,
            runner,
            paths,
            artifact_dir,
        ) = _prepare_submission_assets(
            connection=connection,
            data_home=data_home,
            task=task,
            run=run,
        )
    except (OSError, AutoDLError) as error:
        code = error.code if isinstance(error, AutoDLError) else "local_inference_asset_error"
        return transition_remote_task(
            connection,
            task.id,
            expected_state=previous,
            state="failed",
            error_code=code,
        )
    try:
        task = transition_remote_task(
            connection,
            task.id,
            expected_state=previous,
            state="submitting",
            increment_attempt=previous in {"submitting", "remote_unknown"},
        )
    except AutoDLError as error:
        if previous == "queued" and error.code in {
            "remote_task_not_queue_head",
            "remote_task_state_conflict",
            "remote_task_claim_conflict",
        }:
            return get_remote_task(connection, task.id)
        raise
    session = None
    try:
        session = backend.connect(profile, secret=secret, known_hosts_path=known_hosts_path)
        marker = ensure_instance_marker(session, profile.instance_marker)
        if marker != profile.instance_marker:
            raise AutoDLError(
                "instance_marker_changed", "AutoDL 实例 marker 已变化", status_code=409
            )
        session.mkdir_p(paths["root"])
        session.mkdir_p(paths["inputs"])
        _stage(session, paths["runner"], runner, task.runner_sha256)
        _stage(session, paths["bundle"], bundle, str(run["bundle_sha256"]))
        _stage(session, paths["runtime_manifest"], runtime_manifest, runtime_manifest_sha256)
        runtime = remote_runtime_paths(task.toolchain_lock_sha256)
        command = " ".join(
            _quote
            for _quote in map(
                shlex.quote,
                [
                    runtime["python"],
                    paths["runner"],
                    "submit",
                    "--workspace",
                    REMOTE_ROOT,
                    "--task-dir",
                    paths["root"],
                    "--run-id",
                    task.run_id,
                    "--request-id",
                    task.request_id,
                    "--bundle",
                    paths["bundle"],
                    "--expected-bundle-sha256",
                    str(run["bundle_sha256"]),
                    "--runtime-manifest",
                    paths["runtime_manifest"],
                    "--expected-runtime-manifest-sha256",
                    runtime_manifest_sha256,
                    "--expected-runner-sha256",
                    task.runner_sha256,
                    "--expected-toolchain-lock-sha256",
                    task.toolchain_lock_sha256,
                    "--submission-receipt",
                    paths["submission"],
                ],
            )
        )
        result = session.run(command, timeout=120.0)
        raw = (
            session.read_bytes(paths["submission"])
            if session.exists(paths["submission"])
            else result.stdout
        )
        receipt = _validate_submission(
            raw,
            task=task,
            run=run,
            runtime_manifest_sha256=runtime_manifest_sha256,
        )
        receipt_hash = _write_nonreplace(artifact_dir / "submission-receipt.json", raw)
        _write_nonreplace(artifact_dir / "submit.stdout", result.stdout)
        _write_nonreplace(artifact_dir / "submit.stderr", result.stderr)
        target_state = "failed" if receipt["state"] == "failed" else "running"
        return transition_remote_task(
            connection,
            task.id,
            expected_state="submitting",
            state=target_state,
            submission_receipt_relpath=(artifact_dir / "submission-receipt.json")
            .relative_to(data_home)
            .as_posix(),
            submission_receipt_sha256=receipt_hash,
            error_code=receipt.get("error"),
        )
    except (OSError, AutoDLError) as error:
        code = error.code if isinstance(error, AutoDLError) else "remote_unknown"
        try:
            return transition_remote_task(
                connection,
                task.id,
                expected_state="submitting",
                state="remote_unknown" if code == "remote_unknown" else "failed",
                error_code=code,
            )
        except AutoDLError as conflict:
            if conflict.code == "remote_task_state_conflict":
                return get_remote_task(connection, task.id)
            raise
    finally:
        if session is not None:
            session.close()


def _expected_output_members(data_home: Path, run: sqlite3.Row) -> dict[str, dict[str, str]]:
    """Read the frozen plan bundle and return its exact ordered chunk/input identity set."""

    bundle_path = _safe_local_child(data_home, str(run["bundle_relpath"]))
    raw = bundle_path.read_bytes()
    if _sha256(raw) != run["bundle_sha256"]:
        raise AutoDLError("inference_bundle_hash_mismatch", "本地推理 Run Bundle 哈希不一致")
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as archive:
            names = archive.namelist()
            if len(names) != len(set(names)) or "run-manifest.json" not in names:
                raise AutoDLError("inference_bundle_invalid", "推理 Run Bundle 成员无效")
            run_manifest_raw = archive.read("run-manifest.json")
            run_manifest = _json_object(
                run_manifest_raw,
                code="inference_bundle_invalid",
                message="推理 Run Bundle manifest 无效",
            )
            if (
                run_manifest_raw != _canonical_line(run_manifest)
                or run_manifest.get("run_id") != run["id"]
                or run_manifest.get("root_sha256") != run["bundle_root_sha256"]
            ):
                raise AutoDLError("inference_bundle_identity_mismatch", "推理 Run Bundle 身份无效")
            without_root = {
                key: value for key, value in run_manifest.items() if key != "root_sha256"
            }
            if _sha256(canonical_json(without_root)) != run["bundle_root_sha256"]:
                raise AutoDLError("inference_bundle_root_mismatch", "推理 Run Bundle root 无效")
            selection_raw = archive.read("selection/manifest.json")
            selection = _json_object(
                selection_raw,
                code="inference_selection_manifest_invalid",
                message="推理选型 manifest 无效",
            )
            declared_selection = run_manifest.get("selection")
            if (
                not isinstance(declared_selection, dict)
                or _sha256(selection_raw) != declared_selection.get("manifest_sha256")
                or selection.get("generation_id") != declared_selection.get("generation_id")
                or selection.get("root_sha256") != declared_selection.get("root_sha256")
            ):
                raise AutoDLError(
                    "inference_selection_manifest_mismatch", "推理选型 manifest 身份不一致"
                )
            chunks = selection.get("chunks")
            if not isinstance(chunks, list) or len(chunks) != 200:
                raise AutoDLError(
                    "inference_selection_coverage_invalid", "推理选型必须精确包含 200 个 chunk"
                )
            expected: dict[str, dict[str, str]] = {}
            for chunk in chunks:
                if not isinstance(chunk, dict):
                    raise AutoDLError("inference_selection_chunk_invalid", "推理选型 chunk 无效")
                chunk_id = chunk.get("chunk_id")
                input_relpath = chunk.get("input_relpath")
                input_sha256 = chunk.get("input_sha256")
                if (
                    not isinstance(chunk_id, str)
                    or chunk_id in expected
                    or not isinstance(input_relpath, str)
                    or not _is_sha256(input_sha256)
                ):
                    raise AutoDLError(
                        "inference_selection_chunk_invalid", "推理选型 chunk 身份无效"
                    )
                bundle_relpath = f"selection/{input_relpath}"
                input_raw = archive.read(bundle_relpath)
                input_payload = _json_object(
                    input_raw,
                    code="inference_selection_input_invalid",
                    message="推理选型输入无效",
                )
                if (
                    input_raw != _canonical_line(input_payload)
                    or input_payload.get("chunk_id") != chunk_id
                    or _sha256(input_raw) != input_sha256
                ):
                    raise AutoDLError(
                        "inference_selection_input_mismatch", "推理选型输入与 manifest 不一致"
                    )
                expected[chunk_id] = {
                    "input_relpath": bundle_relpath,
                    "input_sha256": input_sha256,
                }
            return expected
    except (zipfile.BadZipFile, KeyError) as error:
        raise AutoDLError("inference_bundle_invalid", "推理 Run Bundle 不是有效 ZIP") from error


def _validate_output_bundle(
    raw: bytes,
    *,
    pair: sqlite3.Row,
    run: sqlite3.Row,
    task: RemoteTask,
    runtime_manifest_sha256: str,
    expected_members: dict[str, dict[str, str]],
) -> tuple[dict[str, Any], bytes]:
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as archive:
            names = archive.namelist()
            if len(names) != len(set(names)) or "output-manifest.json" not in names:
                raise AutoDLError("inference_output_bundle_invalid", "输出 Bundle 成员无效")
            manifest_raw = archive.read("output-manifest.json")
            manifest = _json_object(
                manifest_raw,
                code="inference_output_manifest_invalid",
                message="输出 manifest 无效",
            )
            if manifest_raw != _canonical_line(manifest):
                raise AutoDLError(
                    "inference_output_manifest_invalid", "输出 manifest 不是规范 JSON"
                )
            expected = {
                "schema": OUTPUT_SCHEMA,
                "phase": INFERENCE_PHASE,
                "plan_run_id": run["id"],
                "run_id": task.run_id,
                "request_id": task.request_id,
                "pair_id": pair["id"],
                "candidate_id": run["candidate_id"],
                "candidate_repository": run["repository"],
                "candidate_revision": run["revision"],
                "selection_generation_id": pair["selection_generation_id"],
                "selection_root_sha256": pair["selection_root_sha256"],
                "chunk_count": pair["chunk_count"],
                "bundle_sha256": run["bundle_sha256"],
                "runtime_manifest_sha256": runtime_manifest_sha256,
                "run_manifest_root_sha256": run["bundle_root_sha256"],
                "toolchain_lock_sha256": pair["toolchain_lock_sha256"],
                "runner_sha256": task.runner_sha256,
            }
            for key, value in expected.items():
                if manifest.get(key) != value:
                    raise AutoDLError(
                        "inference_output_manifest_mismatch", f"输出 manifest 字段不匹配：{key}"
                    )
            members = manifest.get("members")
            if not isinstance(members, list) or len(members) != len(expected_members):
                raise AutoDLError("inference_output_coverage_invalid", "输出未覆盖全部 chunk")
            declared = {"output-manifest.json"}
            chunk_ids: set[str] = set()
            for member in members:
                if not isinstance(member, dict):
                    raise AutoDLError("inference_output_member_invalid", "输出成员无效")
                path = member.get("relpath")
                digest = member.get("sha256")
                chunk_id = member.get("chunk_id")
                expected_member = (
                    expected_members.get(chunk_id) if isinstance(chunk_id, str) else None
                )
                if (
                    not isinstance(path, str)
                    or not _is_sha256(digest)
                    or not isinstance(chunk_id, str)
                    or expected_member is None
                    or member.get("input_relpath") != expected_member["input_relpath"]
                    or member.get("input_sha256") != expected_member["input_sha256"]
                    or path != f"chunks/{chunk_id}.json"
                    or path in declared
                    or chunk_id in chunk_ids
                ):
                    raise AutoDLError("inference_output_member_invalid", "输出成员身份无效")
                member_raw = archive.read(path) if path in names else b""
                if (
                    path not in names
                    or _sha256(member_raw) != digest
                    or member.get("size") != len(member_raw)
                ):
                    raise AutoDLError("inference_output_member_hash_mismatch", "输出成员哈希无效")
                member_payload = _json_object(
                    member_raw,
                    code="inference_output_member_invalid",
                    message="输出成员不是有效 JSON",
                )
                response_text = member_payload.get("raw_response_utf8")
                if (
                    member_raw != _canonical_line(member_payload)
                    or member_payload.get("schema") != "model-factory-mf0-base-inference-chunk/v1"
                    or member_payload.get("plan_run_id") != run["id"]
                    or member_payload.get("run_id") != task.run_id
                    or member_payload.get("request_id") != task.request_id
                    or member_payload.get("candidate_id") != run["candidate_id"]
                    or member_payload.get("chunk_id") != chunk_id
                    or member_payload.get("input_relpath") != expected_member["input_relpath"]
                    or member_payload.get("input_sha256") != expected_member["input_sha256"]
                    or member_payload.get("http_status") != 200
                    or not isinstance(response_text, str)
                    or _sha256(response_text.encode("utf-8"))
                    != member_payload.get("response_sha256")
                ):
                    raise AutoDLError(
                        "inference_output_member_identity_mismatch", "输出成员身份或响应哈希无效"
                    )
                declared.add(path)
                chunk_ids.add(chunk_id)
            if chunk_ids != set(expected_members):
                raise AutoDLError(
                    "inference_output_coverage_invalid", "输出 chunk 集合与冻结选型不一致"
                )
            if set(names) != declared:
                raise AutoDLError(
                    "inference_output_closed_world_mismatch", "输出 Bundle 含未声明文件"
                )
            root = manifest.get("root_sha256")
            without_root = {key: value for key, value in manifest.items() if key != "root_sha256"}
            if root != _sha256(canonical_json(without_root)):
                raise AutoDLError("inference_output_root_mismatch", "输出 root 哈希无效")
            return manifest, manifest_raw
    except (zipfile.BadZipFile, KeyError) as error:
        raise AutoDLError("inference_output_bundle_invalid", "输出 Bundle 不是有效 ZIP") from error


def reconcile_inference_task(
    *,
    connection: sqlite3.Connection,
    data_home: Path,
    backend: SshBackend,
    profile: RemoteProfile,
    secret: str | None,
    known_hosts_path: Path,
    task: RemoteTask,
) -> RemoteTask:
    if task.phase != INFERENCE_PHASE or task.state not in {
        "submitting",
        "running",
        "remote_unknown",
    }:
        return task
    linked = connection.execute(
        """
        SELECT run.*, attempt.attempt_no AS inference_attempt_no
        FROM mf0_base_inference_attempt AS attempt
        JOIN mf0_base_inference_run AS run ON run.id = attempt.run_id
        WHERE attempt.remote_task_id = ?
        """,
        (task.id,),
    ).fetchone()
    if linked is None:
        raise AutoDLError("inference_attempt_missing", "推理任务没有本地 attempt 绑定")
    pair = _pair_row(connection, str(linked["pair_id"]))
    paths = _remote_paths(task)
    artifact_dir = data_home / "workspace" / "autodl" / "remote-tasks" / task.id
    try:
        runtime_manifest = (artifact_dir / "runtime-manifest.json").read_bytes()
    except OSError as error:
        raise AutoDLError(
            "inference_runtime_manifest_missing", "推理任务绑定的 runtime manifest 缺失"
        ) from error
    runtime_manifest_sha256 = _sha256(runtime_manifest)
    if runtime_manifest_sha256 != pair["runtime_manifest_sha256"]:
        raise AutoDLError(
            "inference_runtime_manifest_hash_mismatch",
            "推理任务 runtime manifest 与 pair 冻结值不一致",
        )
    expected_members = _expected_output_members(data_home, linked)
    runtime = remote_runtime_paths(task.toolchain_lock_sha256)
    command = " ".join(
        map(
            shlex.quote,
            [
                runtime["python"],
                paths["runner"],
                "reconcile",
                "--task-dir",
                paths["root"],
                "--run-id",
                task.run_id,
                "--request-id",
                task.request_id,
                "--expected-bundle-sha256",
                str(linked["bundle_sha256"]),
                "--expected-runtime-manifest-sha256",
                runtime_manifest_sha256,
                "--expected-runner-sha256",
                task.runner_sha256,
                "--expected-toolchain-lock-sha256",
                task.toolchain_lock_sha256,
                "--expected-plan-run-id",
                str(linked["id"]),
                "--expected-run-manifest-root-sha256",
                str(linked["bundle_root_sha256"]),
            ],
        )
    )
    session = None
    try:
        session = backend.connect(profile, secret=secret, known_hosts_path=known_hosts_path)
        if ensure_instance_marker(session, profile.instance_marker) != profile.instance_marker:
            raise AutoDLError(
                "instance_marker_changed", "AutoDL 实例 marker 已变化", status_code=409
            )
        result = session.run(command, timeout=60.0)
        payload = _json_object(
            result.stdout,
            code="inference_reconcile_invalid",
            message="推理对账结果无效",
        )
        if result.stdout != _canonical_line(payload) or payload.get("schema") != RECONCILE_SCHEMA:
            raise AutoDLError("inference_reconcile_invalid", "推理对账结果契约无效")
        for key, value in {
            "request_id": task.request_id,
            "run_id": task.run_id,
            "phase": INFERENCE_PHASE,
        }.items():
            if payload.get(key) != value:
                raise AutoDLError("inference_reconcile_invalid", f"推理对账字段不匹配：{key}")
        state = payload.get("state")
        if state not in REMOTE_TASK_STATES - {"queued", "submitting"}:
            raise AutoDLError("inference_reconcile_invalid", "推理对账状态无效")
        completed = payload.get("completed_chunks", 0)
        if not isinstance(completed, int) or not 0 <= completed <= pair["chunk_count"]:
            raise AutoDLError("inference_progress_invalid", "推理进度无效")
        connection.execute(
            """
            UPDATE mf0_base_inference_run SET completed_chunks = MAX(completed_chunks, ?)
            WHERE id = ? AND output_manifest_sha256 IS NULL
            """,
            (completed, linked["id"]),
        )
        connection.commit()
        if state in {"running", "remote_unknown"}:
            if task.state == state:
                return task
            return transition_remote_task(
                connection, task.id, expected_state=task.state, state=state
            )
        phase_raw = session.read_bytes(paths["phase"])
        phase = _json_object(
            phase_raw,
            code="inference_phase_receipt_invalid",
            message="推理阶段收据无效",
        )
        if phase_raw != _canonical_line(phase) or phase.get("schema") != PHASE_RECEIPT_SCHEMA:
            raise AutoDLError("inference_phase_receipt_invalid", "推理阶段收据契约无效")
        if payload.get("phase_receipt") != phase:
            raise AutoDLError(
                "inference_phase_receipt_invalid", "远端对账内嵌阶段收据与正式收据不一致"
            )
        for key, value in {
            "plan_run_id": linked["id"],
            "request_id": task.request_id,
            "run_id": task.run_id,
            "phase": INFERENCE_PHASE,
            "runner_sha256": task.runner_sha256,
            "toolchain_lock_sha256": task.toolchain_lock_sha256,
            "bundle_sha256": linked["bundle_sha256"],
            "runtime_manifest_sha256": runtime_manifest_sha256,
            "run_manifest_root_sha256": linked["bundle_root_sha256"],
            "state": state,
        }.items():
            if phase.get(key) != value:
                raise AutoDLError(
                    "inference_phase_receipt_invalid", f"推理阶段收据字段不匹配：{key}"
                )
        if state == "succeeded":
            if (
                phase.get("exit_code") != 0
                or phase.get("completed_chunks") != pair["chunk_count"]
                or phase.get("output_manifest_path") != paths["output_manifest"]
                or phase.get("output_bundle_path") != paths["output_bundle"]
                or not _is_sha256(phase.get("output_manifest_sha256"))
                or not _is_sha256(phase.get("output_bundle_sha256"))
                or not _is_sha256(phase.get("output_root_sha256"))
            ):
                raise AutoDLError(
                    "inference_phase_receipt_invalid", "成功推理阶段收据缺少完整输出身份"
                )
        elif (
            phase.get("exit_code") == 0
            or phase.get("output_manifest_path") is not None
            or phase.get("output_bundle_path") is not None
            or phase.get("output_manifest_sha256") is not None
            or phase.get("output_bundle_sha256") is not None
            or phase.get("output_root_sha256") is not None
        ):
            raise AutoDLError(
                "inference_phase_receipt_invalid", "失败推理阶段收据错误地绑定了成功输出"
            )
        phase_hash = _write_nonreplace(artifact_dir / "phase-receipt.json", phase_raw)
        if state == "failed":
            return transition_remote_task(
                connection,
                task.id,
                expected_state=task.state,
                state="failed",
                phase_receipt_relpath=(artifact_dir / "phase-receipt.json")
                .relative_to(data_home)
                .as_posix(),
                phase_receipt_sha256=phase_hash,
                error_code=str(phase.get("error") or "inference_failed"),
            )
        output_bundle = session.read_bytes(paths["output_bundle"])
        if _sha256(output_bundle) != phase.get("output_bundle_sha256"):
            raise AutoDLError(
                "inference_output_bundle_hash_mismatch", "输出 Bundle 与阶段收据不一致"
            )
        manifest, manifest_raw = _validate_output_bundle(
            output_bundle,
            pair=pair,
            run=linked,
            task=task,
            runtime_manifest_sha256=runtime_manifest_sha256,
            expected_members=expected_members,
        )
        if _sha256(manifest_raw) != phase.get("output_manifest_sha256") or manifest[
            "root_sha256"
        ] != phase.get("output_root_sha256"):
            raise AutoDLError("inference_output_receipt_mismatch", "输出 manifest 与阶段收据不一致")
        output_dir = (
            data_home
            / "workspace"
            / "mf0"
            / "base-inference"
            / "pairs"
            / pair["id"]
            / "runs"
            / linked["candidate_id"]
            / "outputs"
            / manifest["root_sha256"]
        )
        bundle_path = output_dir / "output-bundle.zip"
        manifest_path = output_dir / "output-manifest.json"
        bundle_hash = _write_nonreplace(bundle_path, output_bundle)
        manifest_hash = _write_nonreplace(manifest_path, manifest_raw)
        now = _utc_now()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE mf0_base_inference_run
                SET output_bundle_relpath = ?, output_bundle_sha256 = ?,
                    output_manifest_relpath = ?, output_manifest_sha256 = ?,
                    output_root_sha256 = ?, completed_chunks = ?
                WHERE id = ? AND output_manifest_sha256 IS NULL
                """,
                (
                    bundle_path.relative_to(data_home).as_posix(),
                    bundle_hash,
                    manifest_path.relative_to(data_home).as_posix(),
                    manifest_hash,
                    manifest["root_sha256"],
                    pair["chunk_count"],
                    linked["id"],
                ),
            )
            if cursor.rowcount != 1:
                raise AutoDLError("inference_output_immutable", "推理输出已由另一操作冻结")
            cursor = connection.execute(
                """
                UPDATE autodl_remote_task
                SET state = 'succeeded', finished_at = COALESCE(finished_at, ?),
                    phase_receipt_relpath = ?, phase_receipt_sha256 = ?, error_code = NULL
                WHERE id = ? AND state = ?
                """,
                (
                    now,
                    (artifact_dir / "phase-receipt.json").relative_to(data_home).as_posix(),
                    phase_hash,
                    task.id,
                    task.state,
                ),
            )
            if cursor.rowcount != 1:
                raise AutoDLError("remote_task_state_conflict", "远程推理任务状态已变化")
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        return get_remote_task(connection, task.id)
    except (OSError, AutoDLError) as error:
        code = error.code if isinstance(error, AutoDLError) else "remote_unknown"
        if code == "remote_unknown" and task.state != "remote_unknown":
            return transition_remote_task(
                connection,
                task.id,
                expected_state=task.state,
                state="remote_unknown",
                error_code=code,
            )
        raise
    finally:
        if session is not None:
            session.close()
