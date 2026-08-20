from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from model_factory.autodl.profiles import get_profile
from model_factory.autodl.remote_tasks import get_remote_task
from model_factory.autodl.ssh import (
    HostKeyProbe,
    INSTANCE_MARKER_PATH,
    write_confirmed_host_key,
)
from model_factory.mf0 import training_runtime_service
from model_factory.mf0.selection import canonical_json
from model_factory.mf0.training_runtime_service import PHASES
from model_factory.server.app import create_app
from tests.fakes_autodl import FakeCredentialStore, FakeSshBackend
from tests.test_mf0_training_runtime import _seed


def _prepare_remote_profile(
    app, home: Path, credentials: FakeCredentialStore, ssh: FakeSshBackend
) -> tuple[str, str]:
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
    profile = get_profile(app.state.database, profile_id)
    credentials.secrets[profile.credential_ref or ""] = "fixture-secret"
    write_confirmed_host_key(home / profile.known_hosts_relpath, profile, probe)
    ssh.remote_files[INSTANCE_MARKER_PATH] = (
        '{"created_at":"2026-08-12T00:00:00Z","marker":"'
        + (profile.instance_marker or "")
        + '","schema":"model-factory-autodl-instance/v1"}\n'
    ).encode("utf-8")
    return experiment_id, profile_id


@pytest.mark.parametrize("blocker_state", ["running", "remote_unknown"])
def test_submit_phase_blocked_fifo_has_no_remote_side_effects(
    tmp_path: Path, blocker_state: str
) -> None:
    home = tmp_path / blocker_state
    credentials = FakeCredentialStore()
    ssh = FakeSshBackend()
    app = create_app(data_dir=home, credential_store=credentials, ssh_backend=ssh)

    with TestClient(app) as client:
        def prepare() -> str:
            experiment_id, profile_id = _prepare_remote_profile(app, home, credentials, ssh)
            app.state.database.execute(
                """
                INSERT INTO autodl_remote_task(
                    id, profile_id, phase, attempt_no, request_id, run_id, input_fingerprint,
                    state, queue_seq, runner_sha256, toolchain_lock_sha256, remote_relpath,
                    started_at
                ) VALUES (?, ?, 'bootstrap_toolchain', 1, ?, ?, ?, ?, 3, ?, ?, ?, ?)
                """,
                (
                    f"phase-api-blocker-{blocker_state}",
                    profile_id,
                    f"phase-api-blocker-request-{blocker_state}",
                    f"phase-api-blocker-run-{blocker_state}",
                    "a" * 64,
                    blocker_state,
                    "b" * 64,
                    "c" * 64,
                    f"jobs/phase-api-blocker-{blocker_state}",
                    "2026-08-13T00:00:00+00:00",
                ),
            )
            app.state.database.commit()
            return experiment_id

        assert client.portal is not None
        experiment_id = client.portal.call(prepare)
        submitted = client.post(
            f"/api/v1/mf0/qlora/experiments/{experiment_id}/phases/"
            "acquire_base_model/submit",
            json={
                "request_id": f"blocked-phase-{blocker_state}",
                "confirmation": "submit-frozen-training-phase",
            },
        )

        assert submitted.status_code == 200, submitted.text
        assert submitted.json()["data"]["state"] == "queued"
        assert credentials.get_calls == 0
        assert ssh.probe_calls == 0
        assert ssh.connect_calls == 0

        events = client.get(
            f"/api/v1/mf0/qlora/remote-tasks/{submitted.json()['data']['id']}/events"
        )
        assert events.status_code == 409, events.text
        assert events.json()["error"]["code"] == "training_events_not_available"
        assert credentials.get_calls == 0
        assert ssh.probe_calls == 0
        assert ssh.connect_calls == 0


def test_submit_phase_claimable_fifo_preserves_remote_submission(tmp_path: Path) -> None:
    home = tmp_path / "claimable"
    credentials = FakeCredentialStore()
    ssh = FakeSshBackend()
    app = create_app(data_dir=home, credential_store=credentials, ssh_backend=ssh)

    with TestClient(app) as client:
        assert client.portal is not None
        experiment_id, _profile_id = client.portal.call(
            _prepare_remote_profile, app, home, credentials, ssh
        )
        submitted = client.post(
            f"/api/v1/mf0/qlora/experiments/{experiment_id}/phases/"
            "acquire_base_model/submit",
            json={
                "request_id": "claimable-phase-api",
                "confirmation": "submit-frozen-training-phase",
            },
        )

        assert submitted.status_code == 200, submitted.text
        assert submitted.json()["data"]["state"] == "running"
        assert credentials.get_calls == 1
        assert ssh.probe_calls == 1
        assert ssh.connect_calls == 1


@pytest.mark.parametrize(
    "mutation",
    [
        lambda receipt: receipt.update(state="garbage"),
        lambda receipt: receipt.pop("state"),
    ],
)
def test_submit_phase_rejects_invalid_submission_receipt(
    tmp_path: Path, mutation
) -> None:
    home = tmp_path / "invalid-submission"
    credentials = FakeCredentialStore()
    ssh = FakeSshBackend()
    ssh.qlora_submission_mutation = mutation
    app = create_app(data_dir=home, credential_store=credentials, ssh_backend=ssh)
    with TestClient(app) as client:
        assert client.portal is not None
        experiment_id, _profile_id = client.portal.call(
            _prepare_remote_profile, app, home, credentials, ssh
        )
        response = client.post(
            f"/api/v1/mf0/qlora/experiments/{experiment_id}/phases/"
            "acquire_base_model/submit",
            json={
                "request_id": "invalid-submission-receipt",
                "confirmation": "submit-frozen-training-phase",
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["state"] == "failed"
        assert response.json()["data"]["error_code"] == "training_submission_invalid"
        assert response.json()["data"]["submission_receipt_sha256"] is None


def test_submit_phase_requires_formal_remote_submission_receipt(tmp_path: Path) -> None:
    home = tmp_path / "missing-formal-submission"
    credentials = FakeCredentialStore()
    ssh = FakeSshBackend()
    ssh.qlora_omit_submission_receipt = True
    app = create_app(data_dir=home, credential_store=credentials, ssh_backend=ssh)
    with TestClient(app) as client:
        assert client.portal is not None
        experiment_id, _profile_id = client.portal.call(
            _prepare_remote_profile, app, home, credentials, ssh
        )
        response = client.post(
            f"/api/v1/mf0/qlora/experiments/{experiment_id}/phases/"
            "acquire_base_model/submit",
            json={
                "request_id": "missing-formal-submission-receipt",
                "confirmation": "submit-frozen-training-phase",
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["state"] == "failed"
        assert response.json()["data"]["error_code"] == "training_submission_invalid"


def test_reconcile_rejects_top_level_and_phase_receipt_state_mismatch(tmp_path: Path) -> None:
    home = tmp_path / "invalid-reconcile"
    credentials = FakeCredentialStore()
    ssh = FakeSshBackend()
    app = create_app(data_dir=home, credential_store=credentials, ssh_backend=ssh)
    with TestClient(app) as client:
        assert client.portal is not None
        experiment_id, _profile_id = client.portal.call(
            _prepare_remote_profile, app, home, credentials, ssh
        )
        submitted = client.post(
            f"/api/v1/mf0/qlora/experiments/{experiment_id}/phases/"
            "acquire_base_model/submit",
            json={
                "request_id": "invalid-reconcile-receipt",
                "confirmation": "submit-frozen-training-phase",
            },
        )
        assert submitted.status_code == 200, submitted.text
        task_id = submitted.json()["data"]["id"]
        ssh.qlora_reconcile_mutation = lambda payload: payload.update(state="failed")
        reconciled = client.get(f"/api/v1/mf0/qlora/remote-tasks/{task_id}")
        assert reconciled.status_code == 422, reconciled.text
        assert reconciled.json()["error"]["code"] == "training_reconcile_invalid"
        row = client.portal.call(get_remote_task, app.state.database, task_id)
        assert row.state == "running"


@pytest.mark.parametrize(
    ("state", "mutation"),
    [
        ("running", lambda payload: payload.update(checkpoint={"unexpected": True})),
        ("resume_available", lambda payload: None),
        ("interrupted", lambda payload: payload.update(checkpoint={"unexpected": True})),
    ],
)
def test_reconcile_rejects_invalid_state_asset_equivalence(
    tmp_path: Path, state: str, mutation
) -> None:
    home = tmp_path / f"invalid-{state}"
    credentials = FakeCredentialStore()
    ssh = FakeSshBackend()
    app = create_app(data_dir=home, credential_store=credentials, ssh_backend=ssh)
    with TestClient(app) as client:
        assert client.portal is not None
        experiment_id, _profile_id = client.portal.call(
            _prepare_remote_profile, app, home, credentials, ssh
        )
        submitted = client.post(
            f"/api/v1/mf0/qlora/experiments/{experiment_id}/phases/"
            "acquire_base_model/submit",
            json={
                "request_id": f"invalid-{state}-assets",
                "confirmation": "submit-frozen-training-phase",
            },
        )
        task_id = submitted.json()["data"]["id"]
        ssh.qlora_reconcile_state = state
        ssh.qlora_reconcile_mutation = mutation
        response = client.get(f"/api/v1/mf0/qlora/remote-tasks/{task_id}")
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "training_reconcile_invalid"
        row = client.portal.call(get_remote_task, app.state.database, task_id)
        assert row.state == "running"


def test_reconcile_rejects_checkpoint_outside_current_plan_root(tmp_path: Path) -> None:
    home = tmp_path / "checkpoint-root"
    credentials = FakeCredentialStore()
    ssh = FakeSshBackend()
    app = create_app(data_dir=home, credential_store=credentials, ssh_backend=ssh)
    files = [
        {"path": name, "size": 1, "sha256": "a" * 64}
        for name in sorted(
            {
                "trainer_state.json",
                "optimizer.pt",
                "scheduler.pt",
                "adapter_config.json",
                "adapter_model.safetensors",
                "rng_state_0.pth",
            }
        )
    ]
    manifest_without_root = {
        "schema": training_runtime_service.CHECKPOINT_MANIFEST_SCHEMA,
        "files": files,
    }
    manifest = {
        **manifest_without_root,
        "root_sha256": hashlib.sha256(canonical_json(manifest_without_root)).hexdigest(),
    }
    with TestClient(app) as client:
        assert client.portal is not None
        experiment_id, _profile_id = client.portal.call(
            _prepare_remote_profile, app, home, credentials, ssh
        )
        submitted = client.post(
            f"/api/v1/mf0/qlora/experiments/{experiment_id}/phases/"
            "acquire_base_model/submit",
            json={
                "request_id": "checkpoint-wrong-root",
                "confirmation": "submit-frozen-training-phase",
            },
        )
        assert submitted.status_code == 200, submitted.text
        task_id = submitted.json()["data"]["id"]
        ssh.qlora_reconcile_state = "resume_available"
        ssh.qlora_reconcile_mutation = lambda payload: payload.update(
            checkpoint={
                "step": 10,
                "relpath": "experiments/another-experiment/checkpoints/checkpoint-10",
                "manifest": manifest,
            }
        )

        response = client.get(f"/api/v1/mf0/qlora/remote-tasks/{task_id}")
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "training_checkpoint_receipt_invalid"
        row = client.portal.call(get_remote_task, app.state.database, task_id)
        assert row.state == "running"
        checkpoint_count = client.portal.call(
            lambda: app.state.database.execute(
                "SELECT count(*) FROM mf0_training_checkpoint"
            ).fetchone()[0]
        )
        assert checkpoint_count == 0


def test_training_events_are_incremental_redacted_and_rotate_generation(tmp_path: Path) -> None:
    home = tmp_path / "event-projection"
    credentials = FakeCredentialStore()
    ssh = FakeSshBackend()
    app = create_app(data_dir=home, credential_store=credentials, ssh_backend=ssh)

    def event(sequence: int, message: str, *, step: int, loss: float) -> bytes:
        return (
            json.dumps(
                {
                "schema": training_runtime_service.TRAINING_EVENT_SCHEMA,
                "sequence": sequence,
                "emitted_at": f"2026-08-13T00:00:0{sequence}Z",
                "kind": "log",
                "phase": "acquire_base_model",
                "stream": "stdout",
                "level": "info",
                "message": message,
                "step": step,
                "epoch": 1.0,
                "loss": loss,
                "peak_vram_bytes": 1024 * sequence,
                "checkpoint_step": None,
                },
                allow_nan=False,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            + b"\n"
        )

    with TestClient(app) as client:
        assert client.portal is not None
        experiment_id, _profile_id = client.portal.call(
            _prepare_remote_profile, app, home, credentials, ssh
        )
        submitted = client.post(
            f"/api/v1/mf0/qlora/experiments/{experiment_id}/phases/"
            "acquire_base_model/submit",
            json={
                "request_id": "events-incremental",
                "confirmation": "submit-frozen-training-phase",
            },
        )
        task_id = submitted.json()["data"]["id"]
        task_root = submitted.json()["data"]["remote_relpath"]
        events_path = f"/root/autodl-tmp/novel-model-factory-v1/{task_root}/logs/events.jsonl"
        first_raw = event(
            1,
            "loss sample token=top-secret WANDB_API_KEY=wandb-secret",
            step=1,
            loss=1.5,
        )
        ssh.remote_files[events_path] = first_raw + event(
            2, "next loss", step=2, loss=1.0
        ).rstrip(b"\n")

        first = client.get(f"/api/v1/mf0/qlora/remote-tasks/{task_id}/events")
        assert first.status_code == 200, first.text
        first_data = first.json()["data"]
        assert first_data["generation"] == 1
        assert first_data["offset"] == len(first_raw)
        assert first_data["eof"] is False
        assert first_data["events"][0]["message"] == (
            "loss sample token=[REDACTED] WANDB_API_KEY=[REDACTED]"
        )
        assert "wandb-secret" not in first_data["events"][0]["message"]
        assert first_data["projection"] == {
            "latest_step": 1,
            "latest_loss": 1.5,
            "peak_vram_bytes": 1024,
        }

        second_raw = event(2, "next loss", step=2, loss=1.0)
        ssh.remote_files[events_path] = first_raw + second_raw
        second = client.get(f"/api/v1/mf0/qlora/remote-tasks/{task_id}/events")
        assert second.status_code == 200, second.text
        second_data = second.json()["data"]
        assert [item["sequence"] for item in second_data["events"]] == [2]
        assert second_data["projection"]["latest_step"] == 2

        rotated = event(1, "new generation", step=0, loss=2.0)
        ssh.remote_files[events_path] = rotated
        third = client.get(f"/api/v1/mf0/qlora/remote-tasks/{task_id}/events")
        assert third.status_code == 200, third.text
        third_data = third.json()["data"]
        assert third_data["generation"] == 2
        assert [item["sequence"] for item in third_data["events"]] == [1]
        assert third_data["projection"]["latest_step"] == 0


def test_invalid_training_event_does_not_advance_cursor(tmp_path: Path) -> None:
    home = tmp_path / "invalid-event"
    credentials = FakeCredentialStore()
    ssh = FakeSshBackend()
    app = create_app(data_dir=home, credential_store=credentials, ssh_backend=ssh)
    with TestClient(app) as client:
        assert client.portal is not None
        experiment_id, _profile_id = client.portal.call(
            _prepare_remote_profile, app, home, credentials, ssh
        )
        submitted = client.post(
            f"/api/v1/mf0/qlora/experiments/{experiment_id}/phases/"
            "acquire_base_model/submit",
            json={
                "request_id": "events-invalid",
                "confirmation": "submit-frozen-training-phase",
            },
        ).json()["data"]
        path = (
            "/root/autodl-tmp/novel-model-factory-v1/"
            f"{submitted['remote_relpath']}/logs/events.jsonl"
        )
        ssh.remote_files[path] = b'{"schema":"wrong"}\n'
        response = client.get(
            f"/api/v1/mf0/qlora/remote-tasks/{submitted['id']}/events"
        )
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "training_events_invalid"
        cursor = client.portal.call(
            lambda: app.state.database.execute(
                "SELECT offset,last_sequence FROM mf0_training_log_cursor"
            ).fetchone()
        )
        assert tuple(cursor) == (0, 0)


def test_automatic_pipeline_runs_all_frozen_phases_through_http_api(tmp_path: Path) -> None:
    home = tmp_path / "home"
    credentials = FakeCredentialStore()
    ssh = FakeSshBackend()
    app = create_app(data_dir=home, credential_store=credentials, ssh_backend=ssh)

    with TestClient(app) as client:
        def prepare() -> tuple[str, str]:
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
            return experiment_id, profile_id

        assert client.portal is not None
        experiment_id, profile_id = client.portal.call(prepare)
        profile = client.portal.call(get_profile, app.state.database, profile_id)
        credentials.secrets[profile.credential_ref or ""] = "fixture-secret"
        known_hosts = home / profile.known_hosts_relpath
        write_confirmed_host_key(known_hosts, profile, HostKeyProbe.from_key(ssh.key))
        ssh.remote_files[INSTANCE_MARKER_PATH] = (
            '{"created_at":"2026-08-12T00:00:00Z","marker":"'
            + (profile.instance_marker or "")
            + '","schema":"model-factory-autodl-instance/v1"}\n'
        ).encode("utf-8")

        submitted = client.post(
            f"/api/v1/mf0/qlora/experiments/{experiment_id}/phases/"
            "acquire_base_model/submit",
            json={
                "execution_mode": "automatic",
                "request_id": "automatic-http-pipeline",
                "confirmation": "submit-frozen-training-phase",
            },
        )
        assert submitted.status_code == 200, submitted.text

        for expected_phase in PHASES:
            runtime = client.get(f"/api/v1/mf0/qlora/experiments/{experiment_id}/runtime")
            assert runtime.status_code == 200, runtime.text
            attempts = runtime.json()["data"]["attempts"]
            current = attempts[-1]
            assert current["phase"] == expected_phase
            assert current["execution_mode"] == "automatic"
            assert current["task_state"] == "running"
            reconciled = client.get(
                f"/api/v1/mf0/qlora/remote-tasks/{current['remote_task_id']}"
            )
            assert reconciled.status_code == 200, reconciled.text
            assert reconciled.json()["data"]["state"] == "succeeded"

        final_runtime = client.get(
            f"/api/v1/mf0/qlora/experiments/{experiment_id}/runtime"
        ).json()["data"]
        assert [item["phase"] for item in final_runtime["attempts"]] == list(PHASES)
        assert {item["task_state"] for item in final_runtime["attempts"]} == {"succeeded"}
        assert len(final_runtime["artifacts"]) == 7

        def final_state() -> str:
            return str(
                app.state.database.execute(
                    "SELECT state FROM mf0_training_experiment WHERE id = ?",
                    (experiment_id,),
                ).fetchone()[0]
            )

        assert client.portal.call(final_state) == "remote_succeeded"

        probe_calls = ssh.probe_calls
        connect_calls = ssh.connect_calls
        final_replay = client.get(
            f"/api/v1/mf0/qlora/remote-tasks/{current['remote_task_id']}"
        )
        assert final_replay.status_code == 200, final_replay.text
        assert final_replay.json()["data"]["state"] == "succeeded"
        assert ssh.probe_calls == probe_calls
        assert ssh.connect_calls == connect_calls

    with sqlite3.connect(home / "database" / "model-factory.sqlite3") as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_terminal_get_recovers_automatic_crash_window_idempotently(tmp_path: Path) -> None:
    home = tmp_path / "home"
    credentials = FakeCredentialStore()
    ssh = FakeSshBackend()
    app = create_app(data_dir=home, credential_store=credentials, ssh_backend=ssh)
    completed_task_id = ""

    with TestClient(app) as client:
        def prepare() -> tuple[str, str]:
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
            return experiment_id, profile_id

        assert client.portal is not None
        experiment_id, profile_id = client.portal.call(prepare)
        profile = client.portal.call(get_profile, app.state.database, profile_id)
        credentials.secrets[profile.credential_ref or ""] = "fixture-secret"
        write_confirmed_host_key(
            home / profile.known_hosts_relpath, profile, HostKeyProbe.from_key(ssh.key)
        )
        ssh.remote_files[INSTANCE_MARKER_PATH] = (
            '{"created_at":"2026-08-12T00:00:00Z","marker":"'
            + (profile.instance_marker or "")
            + '","schema":"model-factory-autodl-instance/v1"}\n'
        ).encode("utf-8")

        submitted = client.post(
            f"/api/v1/mf0/qlora/experiments/{experiment_id}/phases/"
            "acquire_base_model/submit",
            json={
                "execution_mode": "automatic",
                "request_id": "automatic-crash-window",
                "confirmation": "submit-frozen-training-phase",
            },
        )
        assert submitted.status_code == 200, submitted.text
        completed_task_id = submitted.json()["data"]["id"]

        def persist_crash_window() -> None:
            app.state.database.execute(
                """
                UPDATE autodl_remote_task
                SET state = 'succeeded', finished_at = '2026-08-12T00:00:01Z'
                WHERE id = ?
                """,
                (completed_task_id,),
            )
            app.state.database.execute(
                "UPDATE mf0_training_experiment SET state = 'awaiting_user' WHERE id = ?",
                (experiment_id,),
            )
            app.state.database.commit()

        client.portal.call(persist_crash_window)

    restarted = create_app(data_dir=home, credential_store=credentials, ssh_backend=ssh)
    with TestClient(restarted) as client:
        runtime = client.get(
            f"/api/v1/mf0/qlora/experiments/{experiment_id}/runtime"
        )
        assert runtime.status_code == 200, runtime.text
        runtime = runtime.json()["data"]
        assert [item["phase"] for item in runtime["attempts"]] == [
            "acquire_base_model",
            "prepare_base_gguf",
        ]
        assert runtime["attempts"][-1]["task_state"] == "running"

        probe_calls = ssh.probe_calls
        connect_calls = ssh.connect_calls
        replayed = client.get(
            f"/api/v1/mf0/qlora/experiments/{experiment_id}/runtime"
        )
        assert replayed.status_code == 200, replayed.text
        assert ssh.probe_calls == probe_calls
        assert ssh.connect_calls == connect_calls
        replay_runtime = client.get(
            f"/api/v1/mf0/qlora/experiments/{experiment_id}/runtime"
        ).json()["data"]
        assert len(replay_runtime["attempts"]) == 2
