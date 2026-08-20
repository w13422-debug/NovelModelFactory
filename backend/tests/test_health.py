from __future__ import annotations

import hashlib
import importlib.util
import sqlite3
import sys
import types
from pathlib import Path

import pytest

from fastapi.testclient import TestClient

from model_factory.server.app import create_app
import model_factory.server.app as server_app
from model_factory.core.database import connect_database, migrate


def _load_desktop_main(monkeypatch: pytest.MonkeyPatch):
    """Load only the packaged-asset helper without importing a real webview backend."""

    webview = types.ModuleType("webview")
    webview.windows = []
    monkeypatch.setitem(sys.modules, "webview", webview)
    path = Path(__file__).resolve().parents[2] / "desktop" / "main.py"
    spec = importlib.util.spec_from_file_location("model_factory_desktop_main_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def test_health_bootstraps_independent_database(tmp_path) -> None:
    app = create_app(data_dir=tmp_path)
    with TestClient(app) as client:
        response = client.get("/api/v1/health")
        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True
        assert payload["data"]["status"] == "ok"
        assert payload["data"]["capability"] == "book_atom_extraction"
        assert payload["data"]["language"] == "zh-CN"

    database_path = tmp_path / "database" / "model-factory.sqlite3"
    assert database_path.is_file()
    with sqlite3.connect(database_path) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        }
    assert tables == {
        "schema_migration",
        "app_metadata",
        "remote_instance_profile",
        "autodl_preflight_attempt",
        "autodl_remote_task",
        "mf0_selection_gold_record",
        "mf0_selection_gold_item",
        "mf0_selection_gold_item_decision",
        "mf0_selection_gold_record_decision",
        "mf0_selection_gold_generation",
        "mf0_selection_gold_generation_member",
        "mf0_base_inference_pair",
        "mf0_base_inference_run",
        "mf0_base_inference_attempt",
        "mf0_model_selection_study",
        "mf0_model_selection_blind_item",
        "mf0_model_selection_blind_decision",
        "mf0_training_dataset",
        "mf0_training_dataset_member",
        "mf0_training_spec",
        "mf0_training_experiment",
        "mf0_training_phase_attempt",
        "mf0_training_checkpoint",
        "mf0_training_log_cursor",
        "mf0_training_artifact",
        "mf0_artifact_transfer",
        "mf0_local_gguf_smoke",
        "mf_project",
        "mf_source_work",
        "mf_mf0_reserved_work",
        "mf_work_partition_plan",
        "mf_work_partition_assignment",
        "mf_work_partition_assignment_snapshot",
        "mf_source_alias",
        "mf_source_document",
        "mf_source_document_mf0_match",
        "mf_source_node",
        "mf_source_paragraph",
        "mf_source_chunk_plan",
        "mf_source_chunk",
        "mf_source_chunk_member",
        "mf_import_session",
        "mf_import_node",
        "mf_import_issue",
        "mf_atom_attempt",
        "mf_atom_candidate",
        "mf_atom_binding",
        "mf_atom_decision",
        "mf_provider_profile",
        "mf_provider_model_snapshot",
        "mf_teacher_profile",
        "mf_distillation_batch",
        "mf_teacher_role_binding",
        "mf_distillation_batch_chunk",
        "mf_distillation_attempt",
        "mf_distillation_budget_event",
        "mf_distillation_attempt_atom_attempt",
        "mf_distillation_validator_receipt",
        "mf_cross_review_unit",
        "mf_cross_review_receipt",
        "mf_sample_record",
        "mf_sample_record_candidate",
        "mf_sample_record_decision",
        "mf_training_dataset",
        "mf_training_dataset_split",
        "mf_training_dataset_member",
        "mf_training_dataset_validation",
        "mf0_selection_chunk_lifecycle_event",
    }
    with sqlite3.connect(database_path) as connection:
        databases = connection.execute("PRAGMA database_list").fetchall()
        migrations = [
            row[0]
            for row in connection.execute("SELECT version FROM schema_migration ORDER BY version")
        ]
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchall()
    assert migrations == [
        "0001_bootstrap",
        "0002_autodl_profile_preflight",
        "0003_autodl_remote_task",
        "0004_autodl_remote_task_active_slot",
        "0005_mf0_selection_gold",
        "0006_mf0_base_inference",
        "0007_mf0_model_selection_evaluation",
        "0008_mf0_qlora_runtime",
        "0009_mf0_local_gguf_smoke",
        "0010_mf1_source_partition",
        "0011_mf1b_atom_candidate",
        "0012_mf3_teacher_distillation",
        "0013_mf2_training_dataset",
        "0014_mf4_autodl_fifo",
        "0015_mf4_preflight_fifo",
        "0016_mf5_training_template_estimate",
        "0017_mf5_training_log_projection",
        "0018_mf0_selection_chunk_lifecycle",
    ]
    assert integrity == "ok"
    assert foreign_key_errors == []
    assert [(row[1], row[2]) for row in databases] == [("main", str(database_path))]


def test_startup_failure_releases_controller_lock(tmp_path, monkeypatch) -> None:
    original_migrate = server_app.migrate
    calls = 0

    def fail_once(connection, migrations_dir):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("fixture startup failure")
        return original_migrate(connection, migrations_dir)

    monkeypatch.setattr(server_app, "migrate", fail_once)
    with pytest.raises(RuntimeError, match="fixture startup failure"):
        with TestClient(create_app(data_dir=tmp_path)):
            pass
    with TestClient(create_app(data_dir=tmp_path)) as client:
        assert client.get("/api/v1/health").status_code == 200


def test_version_declares_mf2_local_runtime(tmp_path) -> None:
    app = create_app(data_dir=tmp_path)
    with TestClient(app) as client:
        payload = client.get("/api/v1/version").json()
    assert payload == {
        "ok": True,
        "data": {
            "version": "0.1.0",
            "api": "v1",
            "stage": "MF-2",
            "runtime": "local-only",
        },
    }


def test_selected_base_is_empty_before_a_finalized_mf0_study(tmp_path) -> None:
    app = create_app(data_dir=tmp_path)
    with TestClient(app) as client:
        response = client.get("/api/v1/mf0/evaluation/selected-base")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "data": {"selection": None}}


def test_mf0_plan_exposes_frozen_real_validation_contract(tmp_path) -> None:
    app = create_app(data_dir=tmp_path)
    with TestClient(app) as client:
        response = client.get("/api/v1/mf0/plan")
    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    plan = payload["data"]
    assert plan["stage"] == "MF-0F"
    assert plan["language"] == "zh-CN"
    assert plan["capability"] == "book_atom_extraction"
    assert plan["selection_policy"] == {
        "policy_id": "mf0-qwen25-vs-qwen3-book-atom-candidate-v1-20260812",
        "state": "preregistered",
        "raw_output_contract": "book-atom-candidate/v1",
        "minimum_works": 5,
        "minimum_chunks": 150,
        "maximum_chunks": 300,
        "training_eligibility": "never",
    }
    assert plan["gold_policy"] == {
        "state": "preregistered",
        "record_contract": "book-atom-candidate/v1",
        "authority_kind": "human_local",
        "binder_version": "mf0-selection-gold-binder/v1",
        "training_eligibility": "never",
    }
    assert [candidate["id"] for candidate in plan["candidates"]] == [
        "qwen25-7b-instruct",
        "qwen3-8b-nonthinking",
    ]
    assert all(len(value) == 64 for value in plan["contract_hashes"].values())
    app = create_app(data_dir=tmp_path / "runner")
    with TestClient(app) as client:
        runner = client.get("/api/v1/mf0/preflight-runner")
    assert runner.status_code == 200
    assert (
        hashlib.sha256(runner.content).hexdigest()
        == plan["contract_hashes"]["preflight_runner_sha256"]
    )


def test_packaged_mf0_contract_assets_match_plan_and_reject_mismatch(tmp_path, monkeypatch) -> None:
    app = create_app(data_dir=tmp_path / "app")
    with TestClient(app) as client:
        plan = client.get("/api/v1/mf0/plan").json()["data"]

    desktop_main = _load_desktop_main(monkeypatch)
    project_root = Path(__file__).resolve().parents[2]
    source_assets = {
        "model_lock_sha256": project_root
        / "backend"
        / "model_factory"
        / "mf0"
        / "config"
        / "model-candidates.lock.json",
        "selection_gate_sha256": project_root
        / "backend"
        / "model_factory"
        / "mf0"
        / "config"
        / "model-selection-gate.v1.json",
        "gold_policy_sha256": project_root
        / "backend"
        / "model_factory"
        / "mf0"
        / "config"
        / "model-selection-gold-policy.v1.json",
        "response_schema_sha256": project_root
        / "backend"
        / "model_factory"
        / "mf0"
        / "config"
        / "book-atom-candidate.v1.schema.json",
        "prompt_sha256": project_root
        / "backend"
        / "model_factory"
        / "mf0"
        / "prompts"
        / "book-atom-extraction.v2.txt",
        "toolchain_lock_sha256": project_root
        / "backend"
        / "model_factory"
        / "mf0"
        / "config"
        / "toolchain-lock.v1.json",
        "python_requirements_lock_sha256": project_root
        / "backend"
        / "model_factory"
        / "mf0"
        / "config"
        / "python-requirements.lock.txt",
        "preflight_runner_sha256": project_root / "scripts" / "remote" / "mf0_preflight.py",
        "toolchain_bootstrap_runner_sha256": project_root
        / "scripts"
        / "remote"
        / "mf0_toolchain_bootstrap.py",
        "base_inference_runner_sha256": project_root
        / "scripts"
        / "remote"
        / "mf0_base_inference.py",
        "qlora_runtime_runner_sha256": project_root / "scripts" / "remote" / "mf0_qlora_runtime.py",
    }
    package_root = tmp_path / "package" / "_internal"
    for name, source in source_assets.items():
        destination = package_root.joinpath(*desktop_main.PACKAGED_MF0_CONTRACT_ASSETS[name])
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(source.read_bytes())

    assert desktop_main.verify_packaged_mf0_contract_assets(
        plan["contract_hashes"], asset_root=package_root
    ) == {name: plan["contract_hashes"][name] for name in source_assets}

    bootstrap = package_root.joinpath(
        *desktop_main.PACKAGED_MF0_CONTRACT_ASSETS["toolchain_bootstrap_runner_sha256"]
    )
    bootstrap.write_bytes(bootstrap.read_bytes() + b"\n# altered after packaging\n")
    with pytest.raises(RuntimeError, match="toolchain_bootstrap_runner_sha256"):
        desktop_main.verify_packaged_mf0_contract_assets(
            plan["contract_hashes"], asset_root=package_root
        )


def test_failed_migration_rolls_back_and_can_be_retried(tmp_path) -> None:
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    broken = migrations / "0001_broken.sql"
    broken.write_text(
        "CREATE TABLE partial_commit(id INTEGER PRIMARY KEY);\n"
        "INSERT INTO missing_table(value) VALUES (1);\n",
        encoding="utf-8",
    )
    connection = connect_database(tmp_path / "model-factory.sqlite3")
    with pytest.raises(sqlite3.Error, match="missing_table"):
        migrate(connection, migrations)
    tables = {
        row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert "partial_commit" not in tables
    assert connection.execute("SELECT COUNT(*) FROM schema_migration").fetchone()[0] == 0

    broken.write_text("CREATE TABLE partial_commit(id INTEGER PRIMARY KEY);\n", encoding="utf-8")
    assert migrate(connection, migrations) == 1
    assert connection.execute("SELECT COUNT(*) FROM schema_migration").fetchone()[0] == 1
    connection.close()
