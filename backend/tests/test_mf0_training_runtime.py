from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from model_factory.autodl.profiles import AutoDLError
from model_factory.autodl.profiles import get_profile
from model_factory.autodl.ssh import ExecResult, INSTANCE_MARKER_PATH
from model_factory.autodl.remote_tasks import (
    create_bootstrap_task,
    get_remote_task,
    remote_task_queue_status,
)
from model_factory.core.database import migrate
from model_factory.mf0 import training_runtime_service as runtime
from model_factory.mf0.selection import canonical_json


def _connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    migrations = Path(__file__).resolve().parents[1] / "model_factory" / "core" / "migrations"
    migrate(connection, migrations)
    return connection


def _file_connection(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA busy_timeout = 5000")
    return connection


def _seed(connection: sqlite3.Connection, home: Path) -> tuple[str, str]:
    h = "a" * 64
    revision = "b" * 40
    connection.execute(
        """
        INSERT INTO remote_instance_profile(
            id, name, host, port, username, auth_kind, credential_ref, known_hosts_relpath,
            hostkey_algorithm, hostkey_sha256, hostkey_confirmed_at, instance_marker, enabled
        ) VALUES ('profile', 'profile', 'host', 22, 'root', 'password', 'secret', 'known',
                  'ssh-ed25519', ?, 'now', ?, 1)
        """,
        ("SHA256:" + "c" * 43, "d" * 32),
    )
    connection.execute(
        """
            INSERT INTO autodl_remote_task(
                id, profile_id, phase, request_id, run_id, input_fingerprint, state,
                queue_seq, runner_sha256, toolchain_lock_sha256, remote_relpath,
                created_at, finished_at
            ) VALUES ('bootstrap', 'profile', 'bootstrap_toolchain', 'bootstrap-request',
                      'bootstrap-run', 'input', 'succeeded', 1, ?, ?, 'bootstrap', 'now', 'now')
        """,
        (h, h),
    )
    connection.execute(
        """
        INSERT INTO autodl_remote_task(
            id, profile_id, phase, request_id, run_id, input_fingerprint, state,
            queue_seq, runner_sha256, toolchain_lock_sha256, remote_relpath,
            created_at, finished_at
        ) VALUES ('preflight-task', 'profile', 'training_preflight', 'preflight-request',
                  'preflight-run', 'input', 'succeeded', 2, ?, ?, 'preflight', 'now', 'now')
        """,
        (h, h),
    )
    connection.execute(
        """
        INSERT INTO autodl_preflight_attempt(
            id, profile_id, phase, request_id, run_id, input_fingerprint, state,
            runner_sha256, toolchain_lock_sha256, remote_relpath, remote_task_id,
            created_at, finished_at
        ) VALUES ('preflight', 'profile', 'training', 'preflight-request', 'preflight-run',
                  'input', 'succeeded', ?, ?, 'preflight', 'preflight-task', 'now', 'now')
        """,
        (h, h),
    )
    dataset_root = home / "dataset"
    dataset_root.mkdir(parents=True)
    manifest = {
        "schema": runtime.DATASET_SCHEMA,
        "purpose": "training",
        "members": [],
        "files": [],
        "root_sha256": "1" * 64,
    }
    manifest_raw = canonical_json(manifest) + b"\n"
    engine_raw = b'{"messages":[{"content":"train","role":"user"}]}\n'
    validation_raw = b'{"messages":[{"content":"validation","role":"user"}]}\n'
    dataset_info_raw = canonical_json(
        {
            "mf0_book_atom_train": {
                "file_name": "train.jsonl",
                "formatting": "sharegpt",
                "columns": {"messages": "messages"},
                "tags": {"role_tag": "role", "content_tag": "content"},
            },
            "mf0_book_atom_validation": {
                "file_name": "validation.jsonl",
                "formatting": "sharegpt",
                "columns": {"messages": "messages"},
                "tags": {"role_tag": "role", "content_tag": "content"},
            }
        }
    ) + b"\n"
    for name, raw in (
        ("manifest.json", manifest_raw),
        ("train.jsonl", engine_raw),
        ("validation.jsonl", validation_raw),
        ("dataset_info.json", dataset_info_raw),
    ):
        (dataset_root / name).write_bytes(raw)
    snapshot = {
        "schema": runtime.DATASET_SCHEMA,
        "id": "dataset",
        "purpose": "training",
        "manifest_sha256": hashlib.sha256(manifest_raw).hexdigest(),
        "root_sha256": "1" * 64,
        "split_root_sha256": "2" * 64,
        "engine_jsonl_relpath": "train.jsonl",
        "engine_jsonl_sha256": hashlib.sha256(engine_raw).hexdigest(),
        "validation_jsonl_relpath": "validation.jsonl",
        "validation_jsonl_sha256": hashlib.sha256(validation_raw).hexdigest(),
        "dataset_info_relpath": "dataset_info.json",
        "dataset_info_sha256": hashlib.sha256(dataset_info_raw).hexdigest(),
        "files": [],
        "members": [
            {
                "ordinal": 0,
                "sample_id": "sample-train",
                "work_id": "work-train",
                "split": "train",
                "source_relpath": "train.jsonl",
                "asset_relpath": "train.jsonl",
                "record_sha256": "4" * 64,
            },
            {
                "ordinal": 1,
                "sample_id": "sample-validation",
                "work_id": "work-validation",
                "split": "validation",
                "source_relpath": "validation.jsonl",
                "asset_relpath": "validation.jsonl",
                "record_sha256": "5" * 64,
            },
        ],
    }
    snapshot_raw = canonical_json(snapshot) + b"\n"
    (dataset_root / "snapshot.json").write_bytes(snapshot_raw)
    connection.execute(
        """
        INSERT INTO mf0_training_dataset(
            id, manifest_relpath, manifest_sha256, root_sha256, split_root_sha256,
            snapshot_relpath, snapshot_sha256, engine_jsonl_relpath, engine_jsonl_sha256,
            dataset_info_relpath, dataset_info_sha256, member_count, state
        ) VALUES ('dataset', 'dataset/manifest.json', ?, ?, ?, 'dataset/snapshot.json', ?,
                  'dataset/train.jsonl', ?, 'dataset/dataset_info.json', ?, 2, 'frozen')
        """,
        (
            hashlib.sha256(manifest_raw).hexdigest(),
            "1" * 64,
            "2" * 64,
            hashlib.sha256(snapshot_raw).hexdigest(),
            hashlib.sha256(engine_raw).hexdigest(),
            hashlib.sha256(dataset_info_raw).hexdigest(),
        ),
    )
    normalized = {
        "engine": "llama_factory",
        "finetuning_type": "lora",
        "quantization_bit": 4,
        "template": "qwen",
        "cutoff_len": 2048,
        "learning_rate": "0.0001",
        "num_train_epochs": 1,
        "per_device_train_batch_size": 1,
        "gradient_accumulation_steps": 4,
        "seed": 20260812,
        "lora_rank": 8,
        "lora_alpha": 16,
        "lora_dropout": "0.0",
        "target_modules": ["q_proj", "v_proj"],
        "warmup_ratio": "0.0",
        "logging_steps": 1,
        "save_steps": 10,
        "save_total_limit": 2,
        "bf16": True,
        "fp16": False,
        "gradient_checkpointing": True,
        "world_size": 1,
        "deepspeed": "none",
    }
    normalized_raw = canonical_json(normalized)
    spec_hash = hashlib.sha256(normalized_raw).hexdigest()
    connection.execute(
        """
        INSERT INTO mf0_training_spec
        VALUES ('spec', ?, ?, 'frozen', strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        """,
        (spec_hash, normalized_raw.decode()),
    )
    experiment_root = home / "experiment"
    experiment_root.mkdir()
    frozen_assets = {
        "normalized-spec.json": normalized_raw + b"\n",
        "llamafactory.yaml": b"frozen: true\n",
        "command.txt": b"command\n",
        "manifest.json": b"{}\n",
    }
    for name, raw in frozen_assets.items():
        (experiment_root / name).write_bytes(raw)
    connection.execute(
        """
        INSERT INTO mf0_training_experiment(
            id, dataset_id, profile_id, spec_id, selected_candidate_id, base_repository,
            base_revision, selection_study_id, selection_pair_id, selection_report_sha256,
            selection_report_root_sha256, toolchain_lock_sha256, preflight_attempt_id,
            bootstrap_task_id, state, confirmation, normalized_spec_relpath,
            normalized_spec_sha256, llamafactory_yaml_relpath, llamafactory_yaml_sha256,
            command_relpath, command_sha256, manifest_relpath, manifest_sha256,
            manifest_root_sha256, frozen_at
        ) VALUES ('experiment', 'dataset', 'profile', 'spec', 'qwen25', 'Qwen/Qwen2.5-7B-Instruct',
                  ?, 'study', 'pair', ?, ?, ?, 'preflight', 'bootstrap', 'frozen',
                  'freeze-training-experiment', 'experiment/normalized-spec.json', ?,
                  'experiment/llamafactory.yaml', ?, 'experiment/command.txt', ?,
                  'experiment/manifest.json', ?, ?, 'now')
        """,
        (
            revision,
            h,
            h,
            runtime.sha256_file(
                Path(runtime.__file__).resolve().parent / "config" / "toolchain-lock.v1.json"
            ),
            hashlib.sha256(frozen_assets["normalized-spec.json"]).hexdigest(),
            hashlib.sha256(frozen_assets["llamafactory.yaml"]).hexdigest(),
            hashlib.sha256(frozen_assets["command.txt"]).hexdigest(),
            hashlib.sha256(frozen_assets["manifest.json"]).hexdigest(),
            h,
        ),
    )
    connection.commit()
    return "experiment", "profile"


def _artifact(role: str, *, digest: str | None = None) -> dict[str, Any]:
    files = [{"path": "model.bin", "size": 10, "sha256": "f" * 64}]
    return {
        "role": role,
        "relpath": f"experiments/experiment/outputs/{role}",
        "kind": "directory",
        "size": 10,
        "sha256": digest or hashlib.sha256(canonical_json({"files": files})).hexdigest(),
        "files": files,
    }


def _artifact_manifest(attempt: sqlite3.Row, *artifacts: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "schema": "model-factory-mf0-runtime-artifact-manifest/v1",
        "experiment_id": attempt["experiment_id"],
        "phase": attempt["phase"],
        "plan_root_sha256": attempt["plan_root_sha256"],
        "artifacts": list(artifacts),
    }
    return {**payload, "root_sha256": hashlib.sha256(canonical_json(payload)).hexdigest()}


def test_plan_uses_frozen_dataset_info_and_matching_dataset_name(tmp_path: Path) -> None:
    connection = _connection()
    experiment_id, _ = _seed(connection, tmp_path)
    experiment = runtime._experiment(connection, experiment_id)
    plan, assets, plan_sha256 = runtime._plan_assets(
        connection,
        tmp_path,
        experiment=experiment,
        phase="train_qlora",
        attempt_no=1,
        request_id="request-train-001",
        run_id="run-train-001",
        resume_checkpoint_relpath=None,
        resume_checkpoint_manifest_root_sha256=None,
        execution_mode="stepwise",
    )
    assert len(plan_sha256) == 64
    fingerprint_payload = {
        "schema": "model-factory-mf0-resume-fingerprint/v1",
        "dataset_schema": plan["dataset"]["schema"],
        "dataset_root_sha256": plan["dataset"]["root_sha256"],
        "split_root_sha256": plan["dataset"]["split_root_sha256"],
        "training_config_sha256": plan["training_spec"]["config_sha256"],
        "base_revision": plan["base_model"]["revision"],
        "llamafactory_revision": plan["toolchain"]["llamafactory_revision"],
        "toolchain_lock_sha256": plan["toolchain"]["toolchain_lock_sha256"],
        "seed": plan["runtime"]["seed"],
        "world_size": plan["runtime"]["world_size"],
        "distributed_mode": plan["runtime"]["distributed_mode"],
        "distributed_config_sha256": None,
        "resume_checkpoint_manifest_root_sha256": None,
    }
    assert plan["resume_fingerprint_sha256"] == hashlib.sha256(
        canonical_json(fingerprint_payload)
    ).hexdigest()
    dataset_info = (tmp_path / "dataset" / "dataset_info.json").read_bytes()
    assert set(json.loads(dataset_info)) == {
        "mf0_book_atom_train",
        "mf0_book_atom_validation",
    }
    paths = runtime._remote_paths(experiment_id, "train_qlora", 1)
    yaml = assets[paths["yaml"]]
    assert b'dataset: "mf0_book_atom_train"' in yaml
    assert b'eval_dataset: "mf0_book_atom_validation"' in yaml
    assert assets[paths["engine_jsonl"]] != assets[paths["validation_jsonl"]]
    assert plan["dataset"]["engine_jsonl_relpath"] == paths["engine_jsonl"]
    assert plan["dataset"]["validation_jsonl_relpath"] == paths["validation_jsonl"]
    assert hashlib.sha256(assets[paths["engine_jsonl"]]).hexdigest() == plan["dataset"][
        "engine_jsonl_sha256"
    ]
    assert hashlib.sha256(assets[paths["validation_jsonl"]]).hexdigest() == plan["dataset"][
        "validation_jsonl_sha256"
    ]


@pytest.mark.parametrize(
    ("asset_name", "message"),
    [
        ("train.jsonl", "train JSONL"),
        ("validation.jsonl", "validation JSONL"),
        ("snapshot.json", "snapshot"),
    ],
)
def test_plan_rejects_tampered_frozen_dataset_assets(
    tmp_path: Path, asset_name: str, message: str
) -> None:
    connection = _connection()
    experiment_id, _ = _seed(connection, tmp_path)
    (tmp_path / "dataset" / asset_name).write_bytes(b"tampered\n")
    with pytest.raises(AutoDLError, match=message):
        runtime._plan_assets(
            connection,
            tmp_path,
            experiment=runtime._experiment(connection, experiment_id),
            phase="train_qlora",
            attempt_no=1,
            request_id="request-tampered-dataset",
            run_id="run-tampered-dataset",
            resume_checkpoint_relpath=None,
            resume_checkpoint_manifest_root_sha256=None,
            execution_mode="stepwise",
        )


def test_base_hf_is_validated_but_not_registered_as_deliverable(tmp_path: Path) -> None:
    connection = _connection()
    experiment_id, _ = _seed(connection, tmp_path)
    _task, attempt, _plan, _created = runtime.create_phase_attempt(
        connection,
        tmp_path,
        experiment_id=experiment_id,
        phase="acquire_base_model",
        execution_mode="stepwise",
        request_id="request-acquire-001",
    )
    runtime._register_remote_artifacts(
        connection,
        experiment_id=experiment_id,
        attempt=attempt,
        manifest=_artifact_manifest(attempt, _artifact("base_hf")),
    )
    assert connection.execute("SELECT count(*) FROM mf0_training_artifact").fetchone()[0] == 0
    with pytest.raises(AutoDLError, match="kind"):
        runtime._register_remote_artifacts(
            connection,
            experiment_id=experiment_id,
            attempt=attempt,
            manifest=_artifact_manifest(attempt, _artifact("unknown")),
        )


def test_artifact_manifest_rejects_forged_root_and_unsafe_member(tmp_path: Path) -> None:
    connection = _connection()
    experiment_id, _ = _seed(connection, tmp_path)
    _task, attempt, _plan, _created = runtime.create_phase_attempt(
        connection,
        tmp_path,
        experiment_id=experiment_id,
        phase="acquire_base_model",
        execution_mode="stepwise",
        request_id="request-artifact-validation",
    )
    forged = _artifact_manifest(attempt, _artifact("base_hf"))
    forged["root_sha256"] = "0" * 64
    with pytest.raises(AutoDLError) as root_error:
        runtime._register_remote_artifacts(
            connection, experiment_id=experiment_id, attempt=attempt, manifest=forged
        )
    assert root_error.value.code == "training_artifact_manifest_invalid"

    unsafe_artifact = _artifact("base_hf")
    unsafe_artifact["files"][0]["path"] = "../model.bin"
    unsafe = _artifact_manifest(attempt, unsafe_artifact)
    with pytest.raises(AutoDLError) as path_error:
        runtime._register_remote_artifacts(
            connection, experiment_id=experiment_id, attempt=attempt, manifest=unsafe
        )
    assert path_error.value.code == "training_artifact_manifest_invalid"


def test_request_id_replay_binds_execution_mode_and_resume_identity(tmp_path: Path) -> None:
    connection = _connection()
    experiment_id, _ = _seed(connection, tmp_path)
    task, _attempt, _plan, _created = runtime.create_phase_attempt(
        connection,
        tmp_path,
        experiment_id=experiment_id,
        phase="acquire_base_model",
        execution_mode="stepwise",
        request_id="request-replay-identity",
    )
    replayed, _attempt, _plan, created = runtime.create_phase_attempt(
        connection,
        tmp_path,
        experiment_id=experiment_id,
        phase="acquire_base_model",
        execution_mode="stepwise",
        request_id="request-replay-identity",
    )
    assert created is False
    assert replayed.id == task.id
    with pytest.raises(AutoDLError, match="request_id"):
        runtime.create_phase_attempt(
            connection,
            tmp_path,
            experiment_id=experiment_id,
            phase="acquire_base_model",
            execution_mode="automatic",
            request_id="request-replay-identity",
        )


def test_request_id_concurrent_connections_share_ticket_and_plan(tmp_path: Path) -> None:
    database_path = tmp_path / "model-factory.db"
    seed_connection = _file_connection(database_path)
    migrations = Path(__file__).resolve().parents[1] / "model_factory" / "core" / "migrations"
    migrate(seed_connection, migrations)
    experiment_id, _ = _seed(seed_connection, tmp_path)
    seed_connection.close()

    barrier = threading.Barrier(2)

    def create() -> tuple[str, str, bool, str]:
        connection = _file_connection(database_path)
        try:
            barrier.wait(timeout=5)
            task, attempt, plan, created = runtime.create_phase_attempt(
                connection,
                tmp_path,
                experiment_id=experiment_id,
                phase="acquire_base_model",
                execution_mode="automatic",
                request_id="request-concurrent-replay",
            )
            return task.id, str(attempt["id"]), created, str(plan["root_sha256"])
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: create(), range(2)))

    task_ids = {result[0] for result in results}
    attempt_ids = {result[1] for result in results}
    assert len(task_ids) == len(attempt_ids) == 1
    assert sorted(result[2] for result in results) == [False, True]
    assert len({result[3] for result in results}) == 1

    verify = _file_connection(database_path)
    assert verify.execute(
        "SELECT count(*) FROM autodl_remote_task WHERE request_id = ?",
        ("request-concurrent-replay",),
    ).fetchone()[0] == 1
    attempt = verify.execute(
        """
        SELECT attempt.* FROM mf0_training_phase_attempt AS attempt
        JOIN autodl_remote_task AS task ON task.id = attempt.remote_task_id
        WHERE task.request_id = ?
        """,
        ("request-concurrent-replay",),
    ).fetchone()
    assert attempt is not None
    verify.close()

    task_root = tmp_path / "workspace" / "autodl" / "remote-tasks"
    plan_files = list(task_root.glob("*/phase-plan.json"))
    assert len(plan_files) == 1
    assert plan_files[0].relative_to(tmp_path).as_posix() == attempt["plan_relpath"]


def test_request_id_concurrent_binding_conflict_remains_409(tmp_path: Path) -> None:
    database_path = tmp_path / "model-factory.db"
    seed_connection = _file_connection(database_path)
    migrations = Path(__file__).resolve().parents[1] / "model_factory" / "core" / "migrations"
    migrate(seed_connection, migrations)
    experiment_id, _ = _seed(seed_connection, tmp_path)
    seed_connection.close()

    barrier = threading.Barrier(2)

    def create(execution_mode: str) -> tuple[str, int | bool]:
        connection = _file_connection(database_path)
        try:
            barrier.wait(timeout=5)
            try:
                task, _attempt, _plan, created = runtime.create_phase_attempt(
                    connection,
                    tmp_path,
                    experiment_id=experiment_id,
                    phase="acquire_base_model",
                    execution_mode=execution_mode,  # type: ignore[arg-type]
                    request_id="request-concurrent-conflict",
                )
            except AutoDLError as error:
                return error.code, error.status_code
            return task.id, created
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(create, ("stepwise", "automatic")))

    assert sum(result[1] is True for result in results) == 1
    assert ("request_id_conflict", 409) in results


def test_phase_submission_requires_successful_immediate_predecessor(tmp_path: Path) -> None:
    connection = _connection()
    experiment_id, _ = _seed(connection, tmp_path)
    with pytest.raises(AutoDLError) as missing:
        runtime.create_phase_attempt(
            connection,
            tmp_path,
            experiment_id=experiment_id,
            phase="train_qlora",
            execution_mode="stepwise",
            request_id="request-out-of-order",
        )
    assert missing.value.code == "training_phase_predecessor_required"

    task, _attempt, _plan, _created = runtime.create_phase_attempt(
        connection,
        tmp_path,
        experiment_id=experiment_id,
        phase="acquire_base_model",
        execution_mode="stepwise",
        request_id="request-first-phase",
    )
    connection.execute(
        "UPDATE autodl_remote_task SET state='running', started_at='now' WHERE id=?",
        (task.id,),
    )
    connection.execute(
        "UPDATE mf0_training_experiment SET state='awaiting_user' WHERE id=?",
        (experiment_id,),
    )
    connection.commit()
    with pytest.raises(AutoDLError) as incomplete:
        runtime.create_phase_attempt(
            connection,
            tmp_path,
            experiment_id=experiment_id,
            phase="prepare_base_gguf",
            execution_mode="stepwise",
            request_id="request-before-first-success",
        )
    assert incomplete.value.code == "training_phase_predecessor_incomplete"


def test_startup_recovery_fails_orphaned_running_phase_but_preserves_active(tmp_path: Path) -> None:
    connection = _connection()
    experiment_id, _ = _seed(connection, tmp_path)
    task, _attempt, _plan, _created = runtime.create_phase_attempt(
        connection,
        tmp_path,
        experiment_id=experiment_id,
        phase="acquire_base_model",
        execution_mode="stepwise",
        request_id="request-recovery-active",
    )
    assert runtime.recover_stale_training_experiments(connection) == 0
    connection.execute(
        "UPDATE autodl_remote_task SET state='failed', finished_at='now' WHERE id=?",
        (task.id,),
    )
    connection.commit()
    assert runtime.recover_stale_training_experiments(connection) == 1
    assert connection.execute(
        "SELECT state FROM mf0_training_experiment WHERE id=?", (experiment_id,)
    ).fetchone()[0] == "pipeline_failed"


def test_automatic_success_creates_and_submits_next_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = _connection()
    experiment_id, _ = _seed(connection, tmp_path)
    task, attempt, _plan, _created = runtime.create_phase_attempt(
        connection,
        tmp_path,
        experiment_id=experiment_id,
        phase="acquire_base_model",
        execution_mode="automatic",
        request_id="request-auto-acquire",
    )
    connection.execute(
        "UPDATE autodl_remote_task SET state='succeeded', finished_at='now' WHERE id=?",
        (task.id,),
    )
    connection.execute(
        "UPDATE mf0_training_experiment SET state='awaiting_user' WHERE id=?",
        (experiment_id,),
    )
    connection.commit()
    completed = get_remote_task(connection, task.id)
    submitted: list[str] = []

    def fake_submit(**kwargs: Any):
        next_task = kwargs["task"]
        submitted.append(next_task.phase)
        connection.execute(
            "UPDATE autodl_remote_task SET state='running', started_at='now' WHERE id=?",
            (next_task.id,),
        )
        connection.commit()
        return get_remote_task(connection, next_task.id)

    monkeypatch.setattr(runtime, "submit_phase_task", fake_submit)
    result = runtime._continue_automatic_pipeline(
        connection=connection,
        data_home=tmp_path,
        backend=object(),  # type: ignore[arg-type]
        profile=object(),  # type: ignore[arg-type]
        secret=None,
        known_hosts_path=tmp_path / "known",
        completed=completed,
    )
    assert result.phase == "prepare_base_gguf"
    assert result.state == "running"
    assert submitted == ["prepare_base_gguf"]
    next_attempt = connection.execute(
        "SELECT * FROM mf0_training_phase_attempt WHERE phase='prepare_base_gguf'"
    ).fetchone()
    assert next_attempt is not None
    assert next_attempt["execution_mode"] == "automatic"
    assert connection.execute(
        "SELECT state FROM mf0_training_experiment WHERE id=?", (experiment_id,)
    ).fetchone()[0] == "running_phase"


def test_automatic_next_phase_does_not_jump_a_preexisting_fifo_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = _connection()
    experiment_id, _ = _seed(connection, tmp_path)
    task, _attempt, _plan, _created = runtime.create_phase_attempt(
        connection,
        tmp_path,
        experiment_id=experiment_id,
        phase="acquire_base_model",
        execution_mode="automatic",
        request_id="request-auto-fifo-first",
    )
    connection.execute(
        "UPDATE autodl_remote_task SET state='succeeded', finished_at='now' WHERE id=?",
        (task.id,),
    )
    connection.execute(
        "UPDATE mf0_training_experiment SET state='awaiting_user' WHERE id=?",
        (experiment_id,),
    )
    connection.commit()
    earlier, _ = create_bootstrap_task(
        connection, profile_id="profile", request_id="user-queued-before-auto"
    )
    connection.commit()
    completed = get_remote_task(connection, task.id)
    submitted: list[str] = []

    original_submit = runtime.submit_phase_task

    def guarded_submit(**kwargs: Any):
        submitted.append(kwargs["task"].id)
        return original_submit(**kwargs)

    monkeypatch.setattr(runtime, "submit_phase_task", guarded_submit)
    result = runtime._continue_automatic_pipeline(
        connection=connection,
        data_home=tmp_path,
        backend=object(),  # type: ignore[arg-type]
        profile=object(),  # type: ignore[arg-type]
        secret=None,
        known_hosts_path=tmp_path / "known",
        completed=completed,
    )
    assert result.phase == "prepare_base_gguf"
    assert result.state == "queued"
    assert result.queue_seq == earlier.queue_seq + 1
    assert submitted == []
    assert remote_task_queue_status(connection, result.id)["queue_head_id"] == earlier.id


def test_minimal_remote_lost_contract_is_exact() -> None:
    assert runtime.RECONCILE_SCHEMA == "model-factory-mf0-qlora-reconcile/v1"
    minimal = {
        "schema": runtime.RECONCILE_SCHEMA,
        "state": "remote_lost",
        "phase_receipt": None,
        "checkpoint": None,
    }
    assert set(minimal) == {"schema", "state", "phase_receipt", "checkpoint"}


def test_reconcile_accepts_minimal_remote_lost_and_fails_pipeline(tmp_path: Path) -> None:
    connection = _connection()
    experiment_id, profile_id = _seed(connection, tmp_path)
    task, _attempt, _plan, _created = runtime.create_phase_attempt(
        connection,
        tmp_path,
        experiment_id=experiment_id,
        phase="acquire_base_model",
        execution_mode="stepwise",
        request_id="request-remote-lost",
    )
    connection.execute(
        "UPDATE autodl_remote_task SET state='running', started_at='now' WHERE id=?",
        (task.id,),
    )
    connection.commit()
    task = get_remote_task(connection, task.id)
    profile = get_profile(connection, profile_id)

    class Session:
        def exists(self, path: str, *, after_launch: bool = False) -> bool:
            del after_launch
            return path == INSTANCE_MARKER_PATH

        def read_bytes(self, path: str) -> bytes:
            assert path == INSTANCE_MARKER_PATH
            return json.dumps(
                {
                    "schema": "model-factory-autodl-instance/v1",
                    "marker": "d" * 32,
                    "created_at": "now",
                }
            ).encode()

        def run(self, command: str, *, timeout: float) -> ExecResult:
            assert " reconcile " in command
            assert timeout == 60.0
            payload = {
                "schema": runtime.RECONCILE_SCHEMA,
                "state": "remote_lost",
                "phase_receipt": None,
                "checkpoint": None,
            }
            return ExecResult(exit_code=0, stdout=canonical_json(payload) + b"\n", stderr=b"")

        def close(self) -> None:
            pass

    class Backend:
        def connect(self, profile: Any, *, secret: str | None, known_hosts_path: Path) -> Session:
            del profile, secret, known_hosts_path
            return Session()

    result = runtime.reconcile_phase_task(
        connection=connection,
        data_home=tmp_path,
        backend=Backend(),  # type: ignore[arg-type]
        profile=profile,
        secret="secret",
        known_hosts_path=tmp_path / "known",
        task=task,
    )
    assert result.state == "remote_lost"
    assert connection.execute(
        "SELECT state FROM mf0_training_experiment WHERE id=?", (experiment_id,)
    ).fetchone()[0] == "pipeline_failed"
