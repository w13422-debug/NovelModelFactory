from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from model_factory.autodl.profiles import AutoDLError
from model_factory.core.database import migrate
from model_factory.mf0 import training_service
from model_factory.mf0.selection import canonical_json



def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _line(value: dict) -> bytes:
    return canonical_json(value) + b"\n"


def _migrate() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    root = Path(__file__).resolve().parents[1] / "model_factory" / "core" / "migrations"
    migrate(connection, root)
    return connection


def _dataset(tmp_path: Path, *, split: str = "train", work_id: str = "work-a") -> Path:
    record = {"sample_id": "sample-a", "messages": [{"content": "x", "role": "user"}]}
    member = _line(record)
    (tmp_path / "data.jsonl").write_bytes(member)
    manifest = {
        "schema": training_service.TRAINING_DATASET_SCHEMA,
        "purpose": "training",
        "members": [
            {
                "sample_id": "sample-a",
                "work_id": work_id,
                "split": split,
                "relpath": "data.jsonl",
                "record_sha256": _sha(canonical_json(record)),
            }
        ],
        "files": [{"path": "data.jsonl", "sha256": _sha(member), "size": len(member)}],
    }
    manifest["root_sha256"] = _sha(canonical_json(manifest))
    path = tmp_path / "manifest.json"
    path.write_bytes(_line(manifest))
    return path


def _dual_split_dataset(tmp_path: Path) -> Path:
    records = {
        "train": {
            "sample_id": "sample-train",
            "messages": [{"content": "train", "role": "user"}],
        },
        "validation": {
            "sample_id": "sample-validation",
            "messages": [{"content": "validation", "role": "user"}],
        },
    }
    files: list[dict] = []
    members: list[dict] = []
    for split, record in records.items():
        relpath = f"{split}.jsonl"
        raw = _line(record)
        (tmp_path / relpath).write_bytes(raw)
        files.append({"path": relpath, "sha256": _sha(raw), "size": len(raw)})
        members.append(
            {
                "sample_id": record["sample_id"],
                "work_id": f"work-{split}",
                "split": split,
                "relpath": relpath,
                "record_sha256": _sha(canonical_json(record)),
            }
        )
    manifest = {
        "schema": training_service.TRAINING_DATASET_SCHEMA,
        "purpose": "training",
        "members": sorted(members, key=lambda item: item["sample_id"]),
        "files": sorted(files, key=lambda item: item["path"]),
    }
    manifest["root_sha256"] = _sha(canonical_json(manifest))
    path = tmp_path / "manifest.json"
    path.write_bytes(_line(manifest))
    return path


def _authorize_and_materialize(
    connection: sqlite3.Connection, data_home: Path, source_manifest: Path
) -> dict:
    dataset_id = "training-dataset-authoritative"
    manifest = json.loads(source_manifest.read_text(encoding="utf-8"))
    manifest["dataset_id"] = dataset_id
    manifest["root_sha256"] = _sha(
        canonical_json({key: value for key, value in manifest.items() if key != "root_sha256"})
    )
    root = data_home / "workspace" / "projects" / "project-authority" / "datasets" / dataset_id
    root.mkdir(parents=True, exist_ok=True)
    for item in manifest["files"]:
        shutil.copyfile(source_manifest.parent / item["path"], root / item["path"])
    manifest_path = root / "manifest.json"
    manifest_path.write_bytes(_line(manifest))
    manifest_relpath = manifest_path.relative_to(data_home / "workspace").as_posix()
    connection.execute(
        "INSERT INTO mf_project(id,name,root_relpath,mode,language) "
        "VALUES ('project-authority','authority','projects/project-authority',"
        "'book_atom_extraction','zh-CN')"
    )
    connection.execute(
        "INSERT INTO mf_work_partition_plan("
        "id,project_id,generation_no,state,manifest_relpath,manifest_sha256,root_sha256,frozen_at"
        ") VALUES ('plan-authority','project-authority',1,'frozen','plan.json',?,?, 'now')",
        ("a" * 64, "b" * 64),
    )
    connection.execute(
        "INSERT INTO mf_training_dataset("
        "id,project_id,partition_plan_id,generation_no,purpose,state,manifest_relpath,"
        "manifest_sha256,root_sha256,validation_report_relpath,validation_report_sha256,"
        "member_count,frozen_at) VALUES (?,?,?,?,?,'frozen',?,?,?,?,?,?, 'now')",
        (
            dataset_id,
            "project-authority",
            "plan-authority",
            1,
            "training",
            manifest_relpath,
            _sha(manifest_path.read_bytes()),
            manifest["root_sha256"],
            "unused-validation-report.json",
            "c" * 64,
            len(manifest["members"]),
        ),
    )
    connection.commit()
    return training_service.materialize_authoritative_mf2_dataset(
        connection, data_home, dataset_id, manifest["root_sha256"]
    )


def _profile(connection: sqlite3.Connection, profile_id: str = "profile-a") -> None:
    connection.execute(
        """
        INSERT INTO remote_instance_profile(
            id, name, host, port, username, auth_kind, credential_ref, known_hosts_relpath,
            hostkey_algorithm, hostkey_sha256, hostkey_confirmed_at, instance_marker, enabled
        ) VALUES (?, ?, 'host', 22, 'root', 'password', 'secret', ?, 'ssh-ed25519', ?, 'now', ?, 1)
        """,
        (profile_id, profile_id, f"ssh/{profile_id}", "SHA256:" + "a" * 43, "a" * 32),
    )


def test_mf5_template_catalog_is_complete_stable_and_normalized() -> None:
    first = training_service.training_template_catalog()
    second = training_service.training_template_catalog()
    assert first == second
    assert len(first["catalog_sha256"]) == 64
    assert [item["id"] for item in first["templates"]] == [
        "quick_validation",
        "general",
        "high_quality_slow",
        "low_vram",
        "long_context",
    ]
    assert all(
        training_service._normalize_spec(item["spec"]) == item["spec"]
        for item in first["templates"]
    )


def test_mf5_estimate_is_deterministic_and_rejects_template_drift() -> None:
    catalog = training_service.training_template_catalog()
    template = next(item for item in catalog["templates"] if item["id"] == "general")
    dataset = {
        "id": "dataset-a",
        "root_sha256": "a" * 64,
        "member_count": 200,
        "members": [
            {"sample_id": f"sample-{index}", "split": "train" if index < 180 else "validation"}
            for index in range(200)
        ],
    }
    row = {"id": "preflight-a", "receipt_sha256": "b" * 64}
    receipt = {
        "workspace": {"free_bytes": 200 * 1024**3},
        "torch_runtime": {
            "devices": [{"name": "Fixture GPU", "total_memory_bytes": 24 * 1024**3}]
        },
    }
    first = training_service._training_estimate(
        dataset=dataset,
        normalized_spec=template["spec"],
        preflight=row,  # type: ignore[arg-type]
        preflight_receipt=receipt,
        template_id="general",
        catalog_sha256=catalog["catalog_sha256"],
    )
    second = training_service._training_estimate(
        dataset=dataset,
        normalized_spec=template["spec"],
        preflight=row,  # type: ignore[arg-type]
        preflight_receipt=receipt,
        template_id="general",
        catalog_sha256=catalog["catalog_sha256"],
    )
    assert first == second
    assert first["ready"] is True
    assert first["estimated"]["cost"]["status"] == "unknown"
    assert first["dataset"]["train_member_count"] == 180
    assert first["estimated"]["optimizer_steps"] == 46
    assert first["estimated"]["token_work_upper_bound"] == 737_280
    assert first["estimated"]["training_minutes"] == 23
    assert len(first["estimate_sha256"]) == 64

    higher_accumulation = dict(template["spec"], gradient_accumulation_steps=16)
    alternative = training_service._training_estimate(
        dataset=dataset,
        normalized_spec=higher_accumulation,
        preflight=row,  # type: ignore[arg-type]
        preflight_receipt=receipt,
        template_id=None,
        catalog_sha256=catalog["catalog_sha256"],
    )
    assert alternative["estimated"]["optimizer_steps"] == 24
    assert alternative["estimated"]["training_minutes"] == 23


def test_mf5_estimate_uses_the_smallest_selected_gpu() -> None:
    catalog = training_service.training_template_catalog()
    template = next(item for item in catalog["templates"] if item["id"] == "general")
    spec = dict(template["spec"], world_size=2)
    dataset = {
        "id": "dataset-multi-gpu",
        "root_sha256": "a" * 64,
        "member_count": 2,
        "members": [
            {"sample_id": "train-a", "split": "train"},
            {"sample_id": "validation-a", "split": "validation"},
        ],
    }
    estimate = training_service._training_estimate(
        dataset=dataset,
        normalized_spec=spec,
        preflight={"id": "preflight-multi", "receipt_sha256": "b" * 64},  # type: ignore[arg-type]
        preflight_receipt={
            "workspace": {"free_bytes": 200 * 1024**3},
            "torch_runtime": {
                "devices": [
                    {"name": "GPU 24G", "total_memory_bytes": 24 * 1024**3},
                    {"name": "GPU 12G", "total_memory_bytes": 12 * 1024**3},
                    {"name": "unselected GPU", "total_memory_bytes": 48 * 1024**3},
                ]
            },
        },
        template_id=None,
        catalog_sha256=catalog["catalog_sha256"],
    )

    assert estimate["available"]["gpu_name"] == "GPU 24G + GPU 12G"
    assert estimate["available"]["vram_bytes"] == 12 * 1024**3
    assert estimate["ready"] is True


def test_mf5_v1_rejects_unverified_multi_gpu_launcher() -> None:
    catalog = training_service.training_template_catalog()
    template = next(item for item in catalog["templates"] if item["id"] == "general")
    with pytest.raises(AutoDLError) as error:
        training_service._normalize_spec(dict(template["spec"], world_size=2))
    assert error.value.code == "training_world_size_unsupported"
    with pytest.raises(AutoDLError) as error:
        training_service._normalize_spec(dict(template["spec"], deepspeed="zero2.json"))
    assert error.value.code == "training_deepspeed_unsupported"


def test_import_rejects_noncanonical_and_never_train(tmp_path: Path) -> None:
    manifest = _dataset(tmp_path)
    data = tmp_path / "data.jsonl"
    data.write_text('{"z":1,"a":2}\n', encoding="utf-8")
    with pytest.raises(AutoDLError, match="member hash mismatch"):
        training_service._validate_manifest(manifest)
    manifest = _dataset(tmp_path)
    value = json.loads(manifest.read_text(encoding="utf-8"))
    value["members"][0]["training_eligibility"] = "never"
    value["root_sha256"] = _sha(canonical_json({k: v for k, v in value.items() if k != "root_sha256"}))  # noqa: E501
    manifest.write_bytes(_line(value))
    with pytest.raises(AutoDLError, match="never-train"):
        training_service._validate_manifest(manifest)


def test_import_snapshot_and_migration_preserves_fk_children(tmp_path: Path) -> None:
    connection = _migrate()
    manifest = _dual_split_dataset(tmp_path)
    imported = _authorize_and_materialize(connection, tmp_path, manifest)
    row = training_service._dataset_row(connection, imported["id"])
    assert row["root_sha256"] == imported["root_sha256"]
    assert training_service.list_training_datasets(connection, tmp_path)[0]["id"] == imported["id"]
    assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    assert len(row["split_root_sha256"]) == 64
    snapshot = json.loads((tmp_path / row["snapshot_relpath"]).read_text(encoding="utf-8"))
    train_path = tmp_path / row["engine_jsonl_relpath"]
    validation_path = (tmp_path / row["snapshot_relpath"]).parent / snapshot[
        "validation_jsonl_relpath"
    ]
    train_records = [json.loads(line) for line in train_path.read_text().splitlines()]
    validation_records = [json.loads(line) for line in validation_path.read_text().splitlines()]
    assert train_records == [{"messages": [{"content": "train", "role": "user"}]}]
    assert validation_records == [
        {"messages": [{"content": "validation", "role": "user"}]}
    ]
    assert set(train_path.read_text().splitlines()).isdisjoint(
        validation_path.read_text().splitlines()
    )
    split_members = {
        split: {
            member["sample_id"]
            for member in imported["members"]
            if member["split"] == split
        }
        for split in ("train", "validation")
    }
    assert split_members["train"].isdisjoint(split_members["validation"])
    split_works = {
        split: {
            member["work_id"]
            for member in imported["members"]
            if member["split"] == split
        }
        for split in ("train", "validation")
    }
    assert split_works["train"].isdisjoint(split_works["validation"])
    dataset_info = json.loads(
        (tmp_path / row["dataset_info_relpath"]).read_text(encoding="utf-8")
    )
    assert set(dataset_info) == {
        training_service.TRAIN_DATASET_NAME,
        training_service.VALIDATION_DATASET_NAME,
    }


def record_messages() -> list[dict[str, str]]:
    return [{"content": "x", "role": "user"}]


def test_readiness_reports_exact_five_gates(tmp_path: Path) -> None:
    connection = _migrate()
    readiness = training_service.get_training_readiness(connection, tmp_path, "missing")
    assert set(readiness) == {"selected_base", "dataset", "profile", "preflight", "bootstrap", "ready"}  # noqa: E501
    assert readiness["ready"] is False
    assert all(readiness[name]["ready"] is False for name in readiness if name != "ready")


def test_register_dataset_never_discovers_orphan_or_legacy_snapshots(tmp_path: Path) -> None:
    connection = _migrate()
    orphan = tmp_path / "workspace" / "mf0" / "training-datasets" / "orphan"
    orphan.mkdir(parents=True)
    (orphan / "snapshot.json").write_bytes(
        _line(
            {
                "schema": training_service.TRAINING_DATASET_SCHEMA,
                "id": "orphan-dataset",
                "purpose": "training",
                "members": [{"sample_id": "forged"}],
            }
        )
    )
    with pytest.raises(AutoDLError) as error:
        training_service._register_dataset(connection, tmp_path, "orphan-dataset")
    assert error.value.code == "training_dataset_not_imported"
    assert connection.execute(
        "SELECT 1 FROM mf0_training_dataset WHERE id='orphan-dataset'"
    ).fetchone() is None


def test_registered_dataset_requires_matching_frozen_mf2_authority(tmp_path: Path) -> None:
    connection = _migrate()
    imported = _authorize_and_materialize(connection, tmp_path, _dual_split_dataset(tmp_path))
    dataset_id = imported["id"]

    connection.execute("DROP TRIGGER mf_training_dataset_no_delete")
    connection.execute("DELETE FROM mf_training_dataset WHERE id=?", (dataset_id,))
    connection.commit()
    with pytest.raises(AutoDLError) as missing:
        training_service._register_dataset(connection, tmp_path, dataset_id)
    assert missing.value.code == "training_dataset_authority_mismatch"


def test_registered_dataset_rejects_authority_drift_and_tampered_snapshot(
    tmp_path: Path,
) -> None:
    connection = _migrate()
    imported = _authorize_and_materialize(connection, tmp_path, _dual_split_dataset(tmp_path))
    dataset_id = imported["id"]
    connection.execute("DROP TRIGGER mf_training_dataset_transition")
    connection.execute(
        "UPDATE mf_training_dataset SET root_sha256=? WHERE id=?", ("f" * 64, dataset_id)
    )
    connection.commit()
    with pytest.raises(AutoDLError) as drift:
        training_service._register_dataset(connection, tmp_path, dataset_id)
    assert drift.value.code == "training_dataset_authority_mismatch"

    connection.execute(
        "UPDATE mf_training_dataset SET root_sha256=? WHERE id=?",
        (imported["root_sha256"], dataset_id),
    )
    connection.commit()
    snapshot_path = tmp_path / imported["snapshot_relpath"]
    snapshot_path.write_bytes(snapshot_path.read_bytes() + b" ")
    with pytest.raises(AutoDLError) as tampered:
        training_service._register_dataset(connection, tmp_path, dataset_id)
    assert tampered.value.code == "training_dataset_snapshot_invalid"


def test_registered_dataset_rejects_hash_coherent_forged_snapshot(tmp_path: Path) -> None:
    connection = _migrate()
    imported = _authorize_and_materialize(connection, tmp_path, _dual_split_dataset(tmp_path))
    dataset_id = imported["id"]
    snapshot_path = tmp_path / imported["snapshot_relpath"]
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    snapshot["members"][0]["work_id"] = "forged-work"
    forged_raw = _line(snapshot)
    snapshot_path.write_bytes(forged_raw)
    connection.execute("DROP TRIGGER mf0_training_dataset_immutable")
    connection.execute(
        "UPDATE mf0_training_dataset SET snapshot_sha256=? WHERE id=?",
        (_sha(forged_raw), dataset_id),
    )
    connection.commit()
    with pytest.raises(AutoDLError) as forged:
        training_service._register_dataset(connection, tmp_path, dataset_id)
    assert forged.value.code == "training_dataset_snapshot_invalid"


def test_registered_dataset_rejects_tampered_validation_projection(tmp_path: Path) -> None:
    connection = _migrate()
    imported = _authorize_and_materialize(connection, tmp_path, _dual_split_dataset(tmp_path))
    snapshot_path = tmp_path / imported["snapshot_relpath"]
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    validation_path = snapshot_path.parent / snapshot["validation_jsonl_relpath"]
    validation_path.write_bytes(b'{"messages":[{"content":"forged","role":"user"}]}\n')
    with pytest.raises(AutoDLError) as tampered:
        training_service._register_dataset(connection, tmp_path, imported["id"])
    assert tampered.value.code == "training_dataset_snapshot_invalid"


def test_spec_normalization_ignores_no_untrusted_command_or_base_fields() -> None:
    base = {
        "engine": "llama_factory",
        "finetuning_type": "lora",
        "quantization_bit": 4,
        "template": "qwen",
        "cutoff_len": 2048,
        "learning_rate": "0.0001",
        "num_train_epochs": 1,
        "per_device_train_batch_size": 1,
        "gradient_accumulation_steps": 4,
        "seed": 7,
        "lora_rank": 8,
        "lora_alpha": 16,
        "lora_dropout": "0.0",
        "target_modules": ["v_proj", "q_proj"],
        "warmup_ratio": "0.0",
        "logging_steps": 1,
        "save_steps": 1,
        "save_total_limit": 1,
        "bf16": True,
        "fp16": False,
        "gradient_checkpointing": True,
        "world_size": 1,
        "deepspeed": "none",
    }
    normalized = training_service._normalize_spec(base)
    assert normalized["target_modules"] == ["q_proj", "v_proj"]
    for field in ("repository", "revision", "command"):
        with pytest.raises(AutoDLError, match="untrusted"):
            training_service._normalize_spec({**base, field: "bad"})


def test_freeze_writes_single_derived_command(tmp_path: Path) -> None:
    connection = _migrate()
    _profile(connection)
    manifest = _dual_split_dataset(tmp_path)
    imported = _authorize_and_materialize(connection, tmp_path, manifest)
    assert "use_v1: false" in training_service._render_yaml(
        training_service._normalize_spec({
            "engine": "llama_factory", "finetuning_type": "lora", "quantization_bit": 4,
            "template": "qwen", "cutoff_len": 1, "learning_rate": "0.1", "num_train_epochs": 1,
            "per_device_train_batch_size": 1, "gradient_accumulation_steps": 1, "seed": 1,
            "lora_rank": 1, "lora_alpha": 1, "lora_dropout": "0", "target_modules": ["q"],
            "warmup_ratio": "0", "logging_steps": 1, "save_steps": 1, "save_total_limit": 1,
            "bf16": True, "fp16": False, "gradient_checkpointing": True, "world_size": 1, "deepspeed": "none",  # noqa: E501
        }), imported["id"], {"repository": "locked/repo", "revision": "a" * 40}
    ).decode("utf-8")



def test_0008_migrates_existing_remote_and_inference_graph() -> None:
    connection = sqlite3.connect(":memory:")
    connection.execute("PRAGMA foreign_keys = ON")
    migrations = Path(__file__).resolve().parents[1] / "model_factory" / "core" / "migrations"
    for path in sorted(migrations.glob("000[1-7]_*.sql")):
        connection.executescript(path.read_text(encoding="utf-8"))
    h = "a" * 64
    connection.execute(
        """
        INSERT INTO remote_instance_profile(
            id, name, host, port, username, auth_kind, credential_ref, known_hosts_relpath
        ) VALUES ('profile', 'profile', 'host', 22, 'root', 'password', 'secret', 'known')
        """
    )
    connection.execute(
        """
        INSERT INTO autodl_remote_task(
            id, profile_id, phase, request_id, run_id, input_fingerprint, state,
            runner_sha256, toolchain_lock_sha256, remote_relpath, created_at, finished_at
        ) VALUES ('task', 'profile', 'bootstrap_toolchain', 'request', 'remote-run', 'input',
                  'succeeded', ?, ?, 'job', 'now', 'now')
        """,
        (h, h),
    )
    connection.execute(
        """
        INSERT INTO mf0_selection_gold_generation(
            id, selection_generation_id, selection_root_sha256, manifest_relpath, manifest_sha256,
            root_sha256, record_count, item_count, state, authority_kind, local_reviewer_ref
        ) VALUES ('gold', 'selection', ?, 'gold.json', ?, ?, 1, 0, 'frozen', 'human_local', 'r')
        """,
        (h, h, h),
    )
    connection.execute(
        """
        INSERT INTO mf0_base_inference_pair(
            id, profile_id, selection_generation_id, selection_manifest_sha256,
            selection_root_sha256, gold_generation_id, gold_manifest_sha256, gold_root_sha256,
            model_lock_sha256, selection_gate_sha256, response_schema_sha256, prompt_sha256,
            toolchain_lock_sha256, bootstrap_task_id, runtime_manifest_relpath,
            runtime_manifest_sha256, chunk_count, confirmation
        ) VALUES ('pair', 'profile', 'selection', ?, ?, 'gold', ?, ?, ?, ?, ?, ?, ?, 'task',
                  'runtime.json', ?, 150, 'run-real-base-model-selection')
        """,
        (h, h, h, h, h, h, h, h, h, h),
    )
    connection.execute(
        """
        INSERT INTO mf0_base_inference_run(
            id, pair_id, candidate_id, repository, revision, thinking, chat_template_kwargs_json,
            bundle_relpath, bundle_sha256, bundle_root_sha256
        ) VALUES ('run', 'pair', 'qwen25-7b-instruct', 'repo', ?, 'not_applicable', '{}',
                  'bundle', ?, ?)
        """,
        ("b" * 40, h, h),
    )
    connection.execute(
        "INSERT INTO mf0_base_inference_attempt(run_id, remote_task_id, attempt_no) VALUES ('run', 'task', 1)"  # noqa: E501
    )
    connection.execute(
        """
        INSERT INTO mf0_model_selection_study(
            id, pair_id, state, gate_policy_sha256, randomization_seed, primary_count,
            control_count, score_receipt_relpath, score_receipt_sha256, score_root_sha256
        ) VALUES ('study', 'pair', 'reviewing', ?, 1, 100, 1, 'score.json', ?, ?)
        """,
        (h, h, h),
    )
    connection.executescript((migrations / "0008_mf0_qlora_runtime.sql").read_text(encoding="utf-8"))  # noqa: E501
    assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    assert connection.execute("SELECT count(*) FROM mf0_base_inference_attempt").fetchone()[0] == 1
    assert connection.execute("SELECT count(*) FROM mf0_model_selection_study").fetchone()[0] == 1


def test_0008_uses_protocol_phase_names_and_pipeline_state_edges() -> None:
    connection = _migrate()
    phase_sql = str(
        connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='autodl_remote_task'"
        ).fetchone()[0]
    )
    for phase in (
        "acquire_base_model",
        "prepare_base_gguf",
        "train_qlora",
        "merge_lora",
        "convert_gguf",
        "quantize_gguf",
        "gguf_smoke",
    ):
        assert f"'{phase}'" in phase_sql
        assert f"'mf0_{phase}'" not in phase_sql
    experiment_sql = str(
        connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='mf0_training_experiment'"
        ).fetchone()[0]
    )
    assert "'running_phase'" in experiment_sql
    assert "'delivered'" in experiment_sql


def test_manifest_root_sorts_members_and_files_and_rejects_duplicates(tmp_path: Path) -> None:
    record_a = {"sample_id": "sample-a", "messages": record_messages()}
    record_b = {"sample_id": "sample-b", "messages": record_messages()}
    record_validation = {
        "sample_id": "sample-validation",
        "messages": [{"content": "validation", "role": "user"}],
    }
    raw = _line(record_b) + _line(record_a) + _line(record_validation)
    (tmp_path / "samples.jsonl").write_bytes(raw)
    members = [
        {
            "sample_id": record["sample_id"],
            "work_id": f"work-{record['sample_id']}",
            "split": "train",
            "relpath": "samples.jsonl",
            "record_sha256": _sha(canonical_json(record)),
        }
        for record in (record_a, record_b)
    ]
    members.append(
        {
            "sample_id": record_validation["sample_id"],
            "work_id": "work-validation",
            "split": "validation",
            "relpath": "samples.jsonl",
            "record_sha256": _sha(canonical_json(record_validation)),
        }
    )
    manifest = {
        "schema": training_service.TRAINING_DATASET_SCHEMA,
        "purpose": "training",
        "members": members,
        "files": [{"path": "samples.jsonl", "sha256": _sha(raw), "size": len(raw)}],
    }
    manifest["root_sha256"] = _sha(canonical_json(manifest))
    path = tmp_path / "ordered.json"
    path.write_bytes(_line(manifest))
    connection = _migrate()
    imported = _authorize_and_materialize(connection, tmp_path, path)
    registered = training_service._dataset_row(connection, imported["id"])
    engine_records = [
        json.loads(line)
        for line in (tmp_path / registered["engine_jsonl_relpath"])
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert engine_records == [{"messages": record_messages()}, {"messages": record_messages()}]
    duplicated = json.loads(path.read_text(encoding="utf-8"))
    duplicated["members"].append(dict(duplicated["members"][0]))
    root_input = {key: value for key, value in duplicated.items() if key != "root_sha256"}
    root_input["members"] = sorted(root_input["members"], key=lambda item: item["sample_id"])
    duplicated["members"] = root_input["members"]
    duplicated["root_sha256"] = _sha(canonical_json(root_input))
    path.write_bytes(_line(duplicated))
    with pytest.raises(AutoDLError, match="sample_id is missing or duplicated"):
        training_service._validate_manifest(path)
