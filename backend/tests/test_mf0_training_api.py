from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from model_factory.autodl.profiles import get_profile
from model_factory.autodl.remote_tasks import (
    create_bootstrap_task,
    current_toolchain_lock_sha256,
    get_remote_task,
)
from model_factory.autodl.ssh import (
    HostKeyProbe,
    INSTANCE_MARKER_PATH,
    write_confirmed_host_key,
)
from model_factory.core.database import migrate
from model_factory.mf0 import training_runtime_service, training_service
from model_factory.mf0.selection import canonical_json
from model_factory.server.app import create_app
from tests.fakes_autodl import FakeCredentialStore, FakeSshBackend
from tests.test_mf0_training_runtime import _seed


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _canonical_line(payload: dict[str, Any]) -> bytes:
    return canonical_json(payload) + b"\n"


def _training_dataset_source(root: Path) -> Path:
    train_record = {
        "sample_id": "sample-train",
        "messages": [
            {"content": "从原文中提取人物决定。", "role": "user"},
            {"content": "人物决定离开故乡。", "role": "assistant"},
        ],
    }
    validation_record = {
        "sample_id": "sample-validation",
        "messages": [
            {"content": "从原文中提取人物承诺。", "role": "user"},
            {"content": "人物承诺会按时归来。", "role": "assistant"},
        ],
    }
    train = _canonical_line(train_record)
    validation = _canonical_line(validation_record)
    (root / "train.jsonl").write_bytes(train)
    (root / "validation.jsonl").write_bytes(validation)
    manifest: dict[str, Any] = {
        "schema": training_service.TRAINING_DATASET_SCHEMA,
        "purpose": "training",
        "members": [
            {
                "sample_id": "sample-train",
                "work_id": "work-train",
                "split": "train",
                "relpath": "train.jsonl",
                "record_sha256": _sha256(canonical_json(train_record)),
            },
            {
                "sample_id": "sample-validation",
                "work_id": "work-validation",
                "split": "validation",
                "relpath": "validation.jsonl",
            },
        ],
        "files": [
            {"path": "train.jsonl", "sha256": _sha256(train), "size": len(train)},
            {
                "path": "validation.jsonl",
                "sha256": _sha256(validation),
                "size": len(validation),
            },
        ],
    }
    manifest["members"][1]["record_sha256"] = _sha256(canonical_json(validation_record))
    manifest["members"] = sorted(manifest["members"], key=lambda item: item["sample_id"])
    manifest["files"] = sorted(manifest["files"], key=lambda item: item["path"])
    manifest["root_sha256"] = _sha256(canonical_json(manifest))
    path = root / "training-dataset-manifest.json"
    path.write_bytes(_canonical_line(manifest))
    return path


def _seed_authoritative_training_dataset(
    connection: sqlite3.Connection, home: Path, source_manifest: Path
) -> dict[str, Any]:
    dataset_id = "training-dataset-authoritative-api"
    manifest = json.loads(source_manifest.read_text(encoding="utf-8"))
    manifest["dataset_id"] = dataset_id
    manifest["root_sha256"] = _sha256(
        canonical_json({key: value for key, value in manifest.items() if key != "root_sha256"})
    )
    root = home / "workspace" / "projects" / "project-authority" / "datasets" / dataset_id
    root.mkdir(parents=True, exist_ok=True)
    for item in manifest["files"]:
        shutil.copyfile(source_manifest.parent / item["path"], root / item["path"])
    manifest_path = root / "manifest.json"
    manifest_path.write_bytes(_canonical_line(manifest))
    manifest_relpath = manifest_path.relative_to(home / "workspace").as_posix()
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
            _sha256(manifest_path.read_bytes()),
            manifest["root_sha256"],
            "unused-validation-report.json",
            "c" * 64,
            len(manifest["members"]),
        ),
    )
    connection.commit()
    return training_service.materialize_authoritative_mf2_dataset(
        connection, home, dataset_id, manifest["root_sha256"]
    )


def _training_spec() -> dict[str, Any]:
    return {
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
        "target_modules": ["v_proj", "q_proj"],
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


def _seed_ready_autodl_dependencies(connection: sqlite3.Connection, home: Path) -> None:
    lock_sha256 = current_toolchain_lock_sha256()
    receipt = {
        "workspace": {
            "path": "/root/autodl-tmp/Novel-Agent-Model-Factory",
            "free_bytes": 200 * 1024**3,
            "total_bytes": 400 * 1024**3,
        },
        "torch_runtime": {
            "devices": [
                {
                    "index": 0,
                    "name": "Fixture GPU",
                    "total_memory_bytes": 24 * 1024**3,
                    "compute_capability": "8.9",
                }
            ]
        },
    }
    receipt_raw = _canonical_line(receipt)
    receipt_path = home / "workspace" / "autodl" / "preflight" / "preflight-ready.json"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_bytes(receipt_raw)
    receipt_relpath = receipt_path.relative_to(home).as_posix()
    connection.execute(
        """
        INSERT INTO remote_instance_profile(
            id, name, host, port, username, auth_kind, credential_ref,
            known_hosts_relpath, hostkey_algorithm, hostkey_sha256,
            hostkey_confirmed_at, instance_marker, enabled
        ) VALUES (
            'profile-ready', 'Ready AutoDL', 'autodl.example', 22022, 'root',
            'password', 'credential-ready', 'ssh/profile-ready/known_hosts',
            'ssh-ed25519', ?, '2026-08-12T00:00:00Z', ?, 1
        )
        """,
        ("SHA256:" + "a" * 43, "instance-ready"),
    )
    connection.execute(
        """
        INSERT INTO autodl_remote_task(
            id, profile_id, phase, request_id, run_id, input_fingerprint,
            state, queue_seq, runner_sha256, toolchain_lock_sha256, remote_relpath,
            created_at, started_at, finished_at
        ) VALUES (
            'bootstrap-ready', 'profile-ready', 'bootstrap_toolchain',
            'request-bootstrap', 'run-bootstrap', 'input-bootstrap', 'succeeded',
            1, ?, ?, 'bootstrap/ready', '2026-08-12T00:00:03Z',
            '2026-08-12T00:00:03Z', '2026-08-12T00:00:04Z'
        )
        """,
        ("c" * 64, lock_sha256),
    )
    connection.execute(
        """
        INSERT INTO autodl_remote_task(
            id, profile_id, phase, request_id, run_id, input_fingerprint,
            state, queue_seq, runner_sha256, toolchain_lock_sha256, remote_relpath,
            created_at, started_at, finished_at
        ) VALUES (
            'preflight-task-ready', 'profile-ready', 'training_preflight',
            'request-preflight', 'run-preflight', 'input-preflight', 'succeeded',
            2, ?, ?, 'preflight/ready', '2026-08-12T00:00:01Z',
            '2026-08-12T00:00:01Z', '2026-08-12T00:00:02Z'
        )
        """,
        ("b" * 64, lock_sha256),
    )
    connection.execute(
        """
        INSERT INTO autodl_preflight_attempt(
            id, profile_id, phase, request_id, run_id, input_fingerprint,
            state, runner_sha256, toolchain_lock_sha256, remote_relpath, remote_task_id,
            receipt_relpath, receipt_sha256,
            created_at, started_at, finished_at
        ) VALUES (
            'preflight-ready', 'profile-ready', 'training', 'request-preflight',
            'run-preflight', 'input-preflight', 'succeeded', ?, ?,
            'preflight/ready', 'preflight-task-ready', ?, ?, '2026-08-12T00:00:01Z',
            '2026-08-12T00:00:01Z', '2026-08-12T00:00:02Z'
        )
        """,
        ("b" * 64, lock_sha256, receipt_relpath, _sha256(receipt_raw)),
    )
    connection.commit()


def _selected_base() -> dict[str, str]:
    return {
        "study_id": "study-finalized",
        "pair_id": "pair-finalized",
        "candidate_id": "qwen25-7b-instruct",
        "repository": "Qwen/Qwen2.5-7B-Instruct",
        "revision": "a09a35458c702b33eeacc393d103063234e8bc28",
        "report_sha256": "d" * 64,
        "report_root_sha256": "e" * 64,
    }


def test_qlora_routes_expose_clean_readiness_and_require_explicit_confirmations(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    manifest = _training_dataset_source(tmp_path)
    with TestClient(create_app(data_dir=home)) as client:
        templates = client.get("/api/v1/mf0/qlora/templates")
        assert templates.status_code == 200
        assert len(templates.json()["data"]["templates"]) == 5
        readiness = client.get("/api/v1/mf0/qlora/readiness")
        datasets = client.get("/api/v1/mf0/qlora/datasets")
        experiments = client.get("/api/v1/mf0/qlora/experiments")
        rejected_import = client.post(
            "/api/v1/mf0/qlora/datasets/import",
            json={"manifest_path": str(manifest), "confirmation": "not-confirmed"},
        )
        rejected_create = client.post(
            "/api/v1/mf0/qlora/experiments",
            json={
                "dataset_id": "training-dataset-missing",
                "profile_id": "profile-ready",
                "spec": _training_spec(),
                "confirmation": "not-confirmed",
            },
        )

    assert readiness.status_code == 200
    readiness_data = readiness.json()["data"]
    assert readiness_data["ready"] is False
    assert set(readiness_data) == {
        "selected_base",
        "dataset",
        "profile",
        "preflight",
        "bootstrap",
        "ready",
    }
    assert datasets.json() == {"ok": True, "data": {"datasets": []}}
    assert experiments.json() == {"ok": True, "data": {"experiments": []}}
    assert rejected_import.status_code == 404
    assert rejected_create.status_code == 422
    assert rejected_create.json()["error"]["code"] == "request_validation_error"
    assert not (home / "workspace" / "mf0" / "training-datasets").exists()


def test_training_dataset_experiment_create_query_list_and_freeze_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    manifest = _training_dataset_source(tmp_path)
    monkeypatch.setattr(
        training_service,
        "get_finalized_selected_base",
        lambda _connection, *, data_home: _selected_base(),
    )

    app = create_app(data_dir=home)
    with TestClient(app) as client:
        assert client.portal is not None
        client.portal.call(_seed_ready_autodl_dependencies, app.state.database, home)

        imported = client.portal.call(
            _seed_authoritative_training_dataset,
            app.state.database,
            home,
            manifest,
        )
        assert imported["id"] == "training-dataset-authoritative-api"
        assert len(imported["root_sha256"]) == 64

        readiness = client.get(
            "/api/v1/mf0/qlora/readiness", params={"profile_id": "profile-ready"}
        )
        assert readiness.status_code == 200, readiness.text
        assert readiness.json()["data"]["ready"] is True
        assert readiness.json()["data"]["dataset"]["ready"] is True

        original_preflight = training_service._preflight
        preflight_reads = 0

        def counted_preflight(connection, profile_id, lock):
            nonlocal preflight_reads
            preflight_reads += 1
            return original_preflight(connection, profile_id, lock)

        monkeypatch.setattr(training_service, "_preflight", counted_preflight)
        template = next(
            item
            for item in client.get("/api/v1/mf0/qlora/templates").json()["data"]["templates"]
            if item["id"] == "general"
        )

        create_payload = {
            "dataset_id": imported["id"],
            "profile_id": "profile-ready",
            "spec": template["spec"],
            "template_id": "general",
            "confirmation": "create-training-experiment",
        }
        created_response = client.post("/api/v1/mf0/qlora/experiments", json=create_payload)
        assert created_response.status_code == 200, created_response.text
        assert preflight_reads == 1
        created = created_response.json()["data"]
        assert created["state"] == "draft"
        assert created["dataset"]["id"] == imported["id"]
        assert created["dataset"]["member_count"] == 2
        assert [member["split"] for member in created["dataset"]["members"]] == [
            "train",
            "validation",
        ]
        assert created["profile_id"] == "profile-ready"
        assert created["selected_base"] == _selected_base()
        assert created["spec"]["target_modules"] == ["q_proj", "v_proj"]

        duplicate_response = client.post("/api/v1/mf0/qlora/experiments", json=create_payload)
        assert duplicate_response.status_code == 200, duplicate_response.text
        assert duplicate_response.json()["data"]["id"] == created["id"]
        conflicting_binding = client.post(
            "/api/v1/mf0/qlora/experiments",
            json={**create_payload, "template_id": None},
        )
        assert conflicting_binding.status_code == 409, conflicting_binding.text
        assert (
            conflicting_binding.json()["error"]["code"]
            == "training_experiment_binding_conflict"
        )

        listed_datasets = client.get("/api/v1/mf0/qlora/datasets")
        assert listed_datasets.status_code == 200, listed_datasets.text
        assert [item["id"] for item in listed_datasets.json()["data"]["datasets"]] == [
            imported["id"]
        ]
        listed_experiments = client.get("/api/v1/mf0/qlora/experiments")
        assert listed_experiments.status_code == 200, listed_experiments.text
        assert [item["id"] for item in listed_experiments.json()["data"]["experiments"]] == [
            created["id"]
        ]
        fetched = client.get(f"/api/v1/mf0/qlora/experiments/{created['id']}")
        assert fetched.status_code == 200, fetched.text
        assert fetched.json()["data"] == created

        rejected_freeze = client.post(
            f"/api/v1/mf0/qlora/experiments/{created['id']}/freeze",
            json={"confirmation": "not-confirmed"},
        )
        assert rejected_freeze.status_code == 422
        assert rejected_freeze.json()["error"]["code"] == "request_validation_error"

        frozen_response = client.post(
            f"/api/v1/mf0/qlora/experiments/{created['id']}/freeze",
            json={"confirmation": "freeze-training-experiment"},
        )
        assert frozen_response.status_code == 200, frozen_response.text
        frozen = frozen_response.json()["data"]
        assert frozen["state"] == "frozen"
        assert frozen["frozen_at"] is not None
        assert set(frozen["artifacts"]) == {
            "normalized_spec",
            "llamafactory_yaml",
            "command",
            "manifest",
        }
        for artifact in frozen["artifacts"].values():
            path = home.joinpath(*Path(artifact["relpath"]).parts)
            assert path.is_file()
            assert _sha256(path.read_bytes()) == artifact["sha256"]

        repeated_freeze = client.post(
            f"/api/v1/mf0/qlora/experiments/{created['id']}/freeze",
            json={"confirmation": "freeze-training-experiment"},
        )
        assert repeated_freeze.status_code == 200, repeated_freeze.text
        assert repeated_freeze.json()["data"] == frozen

        missing = client.get("/api/v1/mf0/qlora/experiments/training-experiment-missing")
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "training_experiment_not_found"

    with sqlite3.connect(home / "database" / "model-factory.sqlite3") as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT COUNT(*) FROM mf0_training_dataset").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM mf0_training_experiment").fetchone()[0] == 1


def test_0016_legacy_draft_backfills_estimate_once_and_freezes(tmp_path: Path) -> None:
    home = tmp_path / "legacy-home"
    source_migrations = (
        Path(__file__).resolve().parents[1] / "model_factory" / "core" / "migrations"
    )
    old_migrations = tmp_path / "old-migrations"
    old_migrations.mkdir()
    for source in source_migrations.glob("*.sql"):
        if source.name < "0016_mf5_training_template_estimate.sql":
            shutil.copy2(source, old_migrations / source.name)

    connection = sqlite3.connect(tmp_path / "legacy.sqlite3")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    migrate(connection, old_migrations)
    _seed_ready_autodl_dependencies(connection, home)
    imported = _seed_authoritative_training_dataset(
        connection, home, _training_dataset_source(tmp_path)
    )
    normalized = training_service._normalize_spec(_training_spec())
    normalized_json = canonical_json(normalized).decode("utf-8")
    spec_sha256 = _sha256(normalized_json.encode("utf-8"))
    selected = _selected_base()
    connection.execute(
        "INSERT INTO mf0_training_spec(id,spec_sha256,normalized_json,state) "
        "VALUES ('legacy-spec',?,?,'frozen')",
        (spec_sha256, normalized_json),
    )
    connection.execute(
        """
        INSERT INTO mf0_training_experiment(
            id,dataset_id,profile_id,spec_id,selected_candidate_id,base_repository,
            base_revision,selection_study_id,selection_pair_id,selection_report_sha256,
            selection_report_root_sha256,toolchain_lock_sha256,preflight_attempt_id,
            bootstrap_task_id,state
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'draft')
        """,
        (
            "legacy-experiment",
            imported["id"],
            "profile-ready",
            "legacy-spec",
            selected["candidate_id"],
            selected["repository"],
            selected["revision"],
            selected["study_id"],
            selected["pair_id"],
            selected["report_sha256"],
            selected["report_root_sha256"],
            current_toolchain_lock_sha256(),
            "preflight-ready",
            "bootstrap-ready",
        ),
    )
    connection.commit()

    # Apply 0016 plus any later migrations already present in the current tree.
    assert migrate(connection, source_migrations) == len(
        [source for source in source_migrations.glob("*.sql") if source.name >= "0016_"]
    )
    migrated = connection.execute(
        "SELECT template_id,estimate_json FROM mf0_training_experiment WHERE id=?",
        ("legacy-experiment",),
    ).fetchone()
    assert migrated["template_id"] is None
    assert migrated["estimate_json"] is None

    frozen = training_service.freeze_experiment(
        connection,
        home,
        "legacy-experiment",
        training_service.EXPERIMENT_FREEZE_CONFIRMATION,
    )
    assert frozen["state"] == "frozen"
    assert frozen["template_id"] is None
    assert frozen["estimate"]["dataset"]["train_member_count"] == 1
    receipt = connection.execute(
        "SELECT template_catalog_sha256,estimate_json,estimate_sha256 "
        "FROM mf0_training_experiment WHERE id=?",
        ("legacy-experiment",),
    ).fetchone()
    assert receipt["template_catalog_sha256"] is not None
    assert receipt["estimate_json"] is not None
    assert receipt["estimate_sha256"] == frozen["estimate"]["estimate_sha256"]
    connection.close()


def test_runtime_get_lazily_starts_claimable_automatic_fifo_once(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    credentials = FakeCredentialStore()
    ssh = FakeSshBackend()
    app = create_app(data_dir=home, credential_store=credentials, ssh_backend=ssh)

    with TestClient(app) as client:

        def prepare() -> tuple[str, str, str, str]:
            experiment_id, profile_id = _seed(app.state.database, home)
            probe = HostKeyProbe.from_key(ssh.key)
            app.state.database.execute(
                """
                UPDATE remote_instance_profile
                SET hostkey_algorithm = ?, hostkey_sha256 = ?
                WHERE id = ?
                """,
                (probe.algorithm, probe.fingerprint, profile_id),
            )
            app.state.database.commit()
            first, _attempt, _plan, _created = training_runtime_service.create_phase_attempt(
                app.state.database,
                home,
                experiment_id=experiment_id,
                phase="acquire_base_model",
                execution_mode="automatic",
                request_id="automatic-fifo-first",
            )
            app.state.database.execute(
                "UPDATE autodl_remote_task SET state='succeeded', finished_at='now' WHERE id=?",
                (first.id,),
            )
            app.state.database.execute(
                "UPDATE mf0_training_experiment SET state='awaiting_user' WHERE id=?",
                (experiment_id,),
            )
            app.state.database.commit()
            earlier, _created = create_bootstrap_task(
                app.state.database,
                profile_id=profile_id,
                request_id="automatic-fifo-earlier-user-task",
            )
            app.state.database.commit()
            queued = training_runtime_service._continue_automatic_pipeline(
                connection=app.state.database,
                data_home=home,
                backend=object(),  # type: ignore[arg-type]
                profile=object(),  # type: ignore[arg-type]
                secret=None,
                known_hosts_path=home / "unused-known-hosts",
                completed=get_remote_task(app.state.database, first.id),
            )
            return experiment_id, profile_id, earlier.id, queued.id

        assert client.portal is not None
        experiment_id, profile_id, earlier_task_id, queued_task_id = client.portal.call(prepare)
        profile = client.portal.call(get_profile, app.state.database, profile_id)
        credentials.secrets[profile.credential_ref or ""] = "fixture-secret"
        write_confirmed_host_key(
            home / profile.known_hosts_relpath,
            profile,
            HostKeyProbe.from_key(ssh.key),
        )
        ssh.remote_files[INSTANCE_MARKER_PATH] = (
            '{"created_at":"2026-08-12T00:00:00Z","marker":"'
            + (profile.instance_marker or "")
            + '","schema":"model-factory-autodl-instance/v1"}\n'
        ).encode("utf-8")

        waiting = client.get(f"/api/v1/mf0/qlora/experiments/{experiment_id}/runtime")
        assert waiting.status_code == 200, waiting.text
        assert waiting.json()["data"]["attempts"][-1]["task_state"] == "queued"
        assert credentials.get_calls == 0
        assert ssh.probe_calls == 0
        assert ssh.connect_calls == 0

        def finish_earlier_task() -> None:
            app.state.database.execute(
                "UPDATE autodl_remote_task SET state='succeeded', finished_at='now' WHERE id=?",
                (earlier_task_id,),
            )
            app.state.database.commit()

        client.portal.call(finish_earlier_task)
        advanced = client.get(f"/api/v1/mf0/qlora/remote-tasks/{queued_task_id}")
        assert advanced.status_code == 200, advanced.text
        assert advanced.json()["data"]["state"] == "running"
        assert advanced.json()["data"]["id"] == queued_task_id
        assert credentials.get_calls == 1
        assert ssh.probe_calls == 1
        assert ssh.connect_calls == 1

        remote_counts = (
            credentials.get_calls,
            ssh.probe_calls,
            ssh.connect_calls,
            len(ssh.commands),
        )
        repeated = client.get(f"/api/v1/mf0/qlora/experiments/{experiment_id}/runtime")
        assert repeated.status_code == 200, repeated.text
        assert repeated.json()["data"]["attempts"][-1]["task_state"] == "running"
        assert len(repeated.json()["data"]["attempts"]) == 2
        assert (
            credentials.get_calls,
            ssh.probe_calls,
            ssh.connect_calls,
            len(ssh.commands),
        ) == remote_counts
