from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from model_factory.autodl.profiles import AutoDLError
from model_factory.autodl.remote_tasks import (
    RemoteBootstrapResult,
    RemoteReconcileResult,
    _write_nonreplace,
    create_bootstrap_task,
    current_toolchain_lock_sha256,
    persist_bootstrap_submission,
    persist_reconcile_result,
    remote_runtime_paths,
    transition_remote_task,
)
from model_factory.autodl.ssh import INSTANCE_MARKER_PATH
from model_factory.core.database import connect_database
from model_factory.server.app import create_app
from tests.fakes_autodl import FakeCredentialStore, FakeSshBackend


def _client_with_confirmed_profile(
    tmp_path,
) -> tuple[TestClient, FakeCredentialStore, FakeSshBackend, dict]:
    credentials = FakeCredentialStore()
    backend = FakeSshBackend()
    client = TestClient(
        create_app(data_dir=tmp_path, credential_store=credentials, ssh_backend=backend)
    )
    client.__enter__()
    profile_response = client.post(
        "/api/v1/autodl/profiles",
        json={
            "name": "Toolchain fixture",
            "host": "connect.example.com",
            "port": 22440,
            "username": "root",
            "auth_kind": "password",
            "secret": "fixture-secret",
        },
    )
    assert profile_response.status_code == 200, profile_response.text
    profile = profile_response.json()["data"]
    probe = client.post(f"/api/v1/autodl/profiles/{profile['id']}/probe-host-key", json={})
    assert probe.status_code == 200, probe.text
    probe_data = probe.json()["data"]
    confirmed = client.post(
        f"/api/v1/autodl/profiles/{profile['id']}/probe-host-key",
        json={
            "confirmation": "confirm-exact-host-key",
            "expected_algorithm": probe_data["algorithm"],
            "expected_fingerprint": probe_data["fingerprint"],
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    return client, credentials, backend, profile


def _bind_marker_with_host_preflight(client: TestClient, profile: dict, request_id: str) -> None:
    response = client.post(
        f"/api/v1/autodl/profiles/{profile['id']}/preflight",
        json={"phase": "host", "request_id": request_id},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["state"] == "succeeded"


def _submit_bootstrap(client: TestClient, profile: dict, request_id: str = "bootstrap-001") -> dict:
    response = client.post(
        f"/api/v1/autodl/profiles/{profile['id']}/toolchain-bootstrap",
        json={"request_id": request_id},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_local_immutable_artifact_publish_reuses_exact_bytes_and_rejects_conflict(
    tmp_path,
) -> None:
    path = tmp_path / "receipt.json"
    expected = _write_nonreplace(path, b"exact\n")
    assert _write_nonreplace(path, b"exact\n") == expected
    with pytest.raises(AutoDLError) as captured:
        _write_nonreplace(path, b"different\n")
    assert captured.value.code == "local_receipt_conflict"
    assert path.read_bytes() == b"exact\n"


@pytest.mark.parametrize("published_count", [1, 2, 3])
def test_bootstrap_persistence_recovers_after_each_exact_artifact_crash_boundary(
    tmp_path, published_count
) -> None:
    client, _credentials, _backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        database_path = tmp_path / "database" / "model-factory.sqlite3"
        with sqlite3.connect(database_path) as connection:
            connection.row_factory = sqlite3.Row
            task, _created = create_bootstrap_task(
                connection, profile_id=profile["id"], request_id=f"persist-submit-{published_count}"
            )
            task = transition_remote_task(
                connection, task.id, expected_state="queued", state="submitting"
            )
            result = RemoteBootstrapResult(
                marker="fixture-marker",
                state="running",
                error_code=None,
                submission_receipt_bytes=b'{"state":"submitted"}\n',
                stdout=b'{"state":"submitted"}\n',
                stderr=b"",
            )
            artifact_dir = tmp_path / "workspace" / "autodl" / "remote-tasks" / task.id
            attempt_dir = artifact_dir / "attempts" / f"{task.attempt_no:04d}"
            artifacts = [
                (attempt_dir / "submit.stdout", result.stdout),
                (attempt_dir / "submit.stderr", result.stderr),
                (artifact_dir / "submission-receipt.json", result.submission_receipt_bytes),
            ]
            for path, payload in artifacts[:published_count]:
                _write_nonreplace(path, payload)

            persisted = persist_bootstrap_submission(
                connection=connection, data_home=tmp_path, task=task, result=result
            )
            assert persisted.state == "running"
            assert persisted.submission_receipt_sha256
            for path, payload in artifacts:
                assert path.read_bytes() == payload
    finally:
        client.__exit__(None, None, None)


@pytest.mark.parametrize("published_count", [1, 2])
def test_reconcile_persistence_recovers_after_each_exact_artifact_crash_boundary(
    tmp_path, published_count
) -> None:
    client, _credentials, _backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        database_path = tmp_path / "database" / "model-factory.sqlite3"
        with sqlite3.connect(database_path) as connection:
            connection.row_factory = sqlite3.Row
            task, _created = create_bootstrap_task(
                connection,
                profile_id=profile["id"],
                request_id=f"persist-reconcile-{published_count}",
            )
            task = transition_remote_task(
                connection, task.id, expected_state="queued", state="submitting"
            )
            task = transition_remote_task(
                connection, task.id, expected_state="submitting", state="running"
            )
            result = RemoteReconcileResult(
                marker="fixture-marker",
                state="succeeded",
                error_code=None,
                phase_receipt_bytes=b'{"state":"succeeded"}\n',
                runtime_manifest_bytes=b'{"runtime":"verified"}\n',
                stdout=b"",
                stderr=b"",
            )
            artifact_dir = tmp_path / "workspace" / "autodl" / "remote-tasks" / task.id
            artifacts = [
                (artifact_dir / "phase-receipt.json", result.phase_receipt_bytes),
                (artifact_dir / "runtime-manifest.json", result.runtime_manifest_bytes),
            ]
            for path, payload in artifacts[:published_count]:
                _write_nonreplace(path, payload)

            persisted = persist_reconcile_result(
                connection=connection, data_home=tmp_path, task=task, result=result
            )
            assert persisted.state == "succeeded"
            assert persisted.phase_receipt_sha256
            for path, payload in artifacts:
                assert path.read_bytes() == payload
    finally:
        client.__exit__(None, None, None)


def test_bootstrap_is_single_remote_task_with_receipt_bound_reconcile_and_training_gate(
    tmp_path,
) -> None:
    client, credentials, backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        missing_marker = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/toolchain-bootstrap",
            json={"request_id": "bootstrap-marker-required"},
        )
        assert missing_marker.status_code == 409
        assert missing_marker.json()["error"]["code"] == "instance_marker_required"
        assert credentials.get_calls == 0
        assert backend.commands == []
    finally:
        client.__exit__(None, None, None)

    client, credentials, backend, profile = _client_with_confirmed_profile(tmp_path / "bound")
    try:
        _bind_marker_with_host_preflight(client, profile, "bootstrap-host-bind-001")
        secret_reads_before = credentials.get_calls
        task = _submit_bootstrap(client, profile, "bootstrap-happy-001")
        assert task["state"] == "running"
        assert task["submission_receipt_sha256"]
        assert task["toolchain_lock_sha256"] == current_toolchain_lock_sha256()
        assert task["submission_receipt_relpath"].startswith("workspace/autodl/remote-tasks/")
        competing = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/toolchain-bootstrap",
            json={"request_id": "bootstrap-competing-001"},
        )
        assert competing.status_code == 200
        queued = competing.json()["data"]
        assert queued["state"] == "queued"
        assert queued["queue_position"] == 1
        assert queued["active_task_id"] == task["id"]
        assert queued["claimable"] is False
        assert credentials.get_calls == secret_reads_before + 1
        assert len(backend.commands) == 2  # host preflight + first bootstrap only
        submit_command = backend.commands[-1]
        assert "/mf0_toolchain_bootstrap.py submit " in submit_command
        assert "/jobs/remote-task-" in submit_command
        for flag in (
            "--workspace",
            "--task-dir",
            "--run-id",
            "--request-id",
            "--toolchain-lock",
            "--expected-toolchain-lock-sha256",
            "--requirements-lock",
            "--expected-requirements-lock-sha256",
            "--expected-runner-sha256",
            "--submission-receipt",
        ):
            assert flag in submit_command

        replay = _submit_bootstrap(client, profile, "bootstrap-happy-001")
        assert replay["id"] == task["id"]
        assert replay["idempotent_replay"] is True
        assert backend.commands == [backend.commands[0], submit_command]
        assert credentials.get_calls == secret_reads_before + 1

        listed = client.get(f"/api/v1/autodl/remote-tasks?profile_id={profile['id']}")
        assert listed.status_code == 200, listed.text
        listed_tasks = listed.json()["data"]["remote_tasks"]
        assert listed_tasks[0]["phase"] == "host_preflight"
        assert [item["id"] for item in listed_tasks[1:]] == [
            task["id"],
            queued["id"],
        ]

        reconciled = client.get(f"/api/v1/autodl/remote-tasks/{task['id']}")
        assert reconciled.status_code == 200, reconciled.text
        final = reconciled.json()["data"]
        assert final["state"] == "succeeded"
        assert final["phase_receipt_sha256"]
        receipt_path = tmp_path / "bound" / final["phase_receipt_relpath"]
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert receipt["runner_sha256"] == final["runner_sha256"]
        assert receipt["toolchain_lock_sha256"] == final["toolchain_lock_sha256"]
        assert (receipt_path.parent / "runtime-manifest.json").is_file()

        training = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "training", "request_id": "training-after-bootstrap-001"},
        )
        assert training.status_code == 200, training.text
        queued_training = training.json()["data"]
        assert queued_training["state"] == "queued"
        assert queued_training["active_task_id"] is None
        assert queued_training["claimable"] is False
        assert queued_training["queue_head_id"] == queued["id"]
        command_count_before_training = len(backend.commands)
        assert not any(
            "--phase training" in command
            for command in backend.commands[:command_count_before_training]
        )
        # The earlier competing bootstrap owns the FIFO head. Training preflight
        # must not jump ahead merely because the preceding active task settled.
        connection = connect_database(
            tmp_path / "bound" / "database" / "model-factory.sqlite3"
        )
        connection.execute(
            """
            UPDATE autodl_remote_task
            SET state='failed', finished_at='2026-08-13T00:00:00Z', error_code='fixture'
            WHERE id=? AND state='queued'
            """,
            (queued["id"],),
        )
        connection.commit()
        connection.close()
        training = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "training", "request_id": "training-after-bootstrap-001"},
        )
        assert training.status_code == 200, training.text
        assert training.json()["data"]["state"] == "succeeded"
        assert len(backend.commands) == command_count_before_training + 1
        runtime = remote_runtime_paths(final["toolchain_lock_sha256"])
        training_command = backend.commands[-1]
        assert training_command.startswith(f"{runtime['python']} ")
        for name in (
            "venv_dir",
            "python",
            "llama_factory_dir",
            "llama_cpp_dir",
            "llamafactory_cli",
            "llama_cli",
        ):
            assert runtime[name] in training_command
        assert "--requirements-lock" in training_command
        assert "--expected-requirements-lock-sha256" in training_command
        assert "python-requirements.lock.txt" in training_command
        assert f"--cmake {runtime['venv_dir']}/bin/cmake" in training_command

        database_path = tmp_path / "bound" / "database" / "model-factory.sqlite3"
        with sqlite3.connect(database_path) as connection:
            with pytest.raises(sqlite3.DatabaseError, match="remote_task_terminal"):
                connection.execute(
                    "UPDATE autodl_remote_task SET error_code = 'rewrite' WHERE id = ?",
                    (task["id"],),
                )
    finally:
        client.__exit__(None, None, None)


def test_bootstrap_rejects_untrusted_marker_and_forged_hash_or_receipts(tmp_path) -> None:
    client, _credentials, backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        _bind_marker_with_host_preflight(client, profile, "bootstrap-negative-host-001")
        backend.remote_files[INSTANCE_MARKER_PATH] = json.dumps(
            {"schema": "model-factory-autodl-instance/v1", "marker": "0" * 32}
        ).encode("utf-8")
        marker = _submit_bootstrap(client, profile, "bootstrap-marker-tampered")
        assert marker["state"] == "failed"
        assert marker["error_code"] == "instance_marker_mismatch"

        # Restore the exact marker created by host preflight, then corrupt uploaded runner readback.
        profile_marker = client.get("/api/v1/autodl/profiles").json()["data"]["profiles"][0][
            "instance_marker"
        ]
        backend.remote_files[INSTANCE_MARKER_PATH] = json.dumps(
            {"schema": "model-factory-autodl-instance/v1", "marker": profile_marker}
        ).encode("utf-8")
        backend.remote_read_mutation = lambda path, data: (
            b"corrupt" if path.endswith("mf0_toolchain_bootstrap.py") else data
        )
        bad_hash = _submit_bootstrap(client, profile, "bootstrap-hash-tampered")
        assert bad_hash["state"] == "failed"
        assert bad_hash["error_code"] == "remote_upload_hash_mismatch"
        backend.remote_read_mutation = None

        backend.bootstrap_submission_mutation = lambda receipt: receipt.__setitem__(
            "runner_sha256", "0" * 64
        )
        bad_submission = _submit_bootstrap(client, profile, "bootstrap-submission-tampered")
        assert bad_submission["state"] == "remote_unknown"
        assert bad_submission["error_code"] == "remote_unknown"
        backend.bootstrap_submission_mutation = None
        submission_recovered = client.get(f"/api/v1/autodl/remote-tasks/{bad_submission['id']}")
        assert submission_recovered.json()["data"]["state"] == "succeeded"

        phase = _submit_bootstrap(client, profile, "bootstrap-phase-tampered")
        backend.bootstrap_phase_mutation = lambda receipt: receipt.__setitem__(
            "toolchain_lock_sha256", "0" * 64
        )
        bad_phase = client.get(f"/api/v1/autodl/remote-tasks/{phase['id']}")
        assert bad_phase.status_code == 200, bad_phase.text
        assert bad_phase.json()["data"]["state"] == "remote_unknown"
        assert bad_phase.json()["data"]["error_code"] == "phase_receipt_invalid"
        backend.bootstrap_phase_mutation = None
        recovered = client.get(f"/api/v1/autodl/remote-tasks/{phase['id']}")
        assert recovered.json()["data"]["state"] == "succeeded"

        manifest_task = _submit_bootstrap(client, profile, "bootstrap-manifest-tampered")
        backend.remote_read_mutation = lambda path, data: (
            b'{"schema":"tampered"}\n' if path.endswith("runtime-manifest.json") else data
        )
        bad_manifest = client.get(f"/api/v1/autodl/remote-tasks/{manifest_task['id']}")
        assert bad_manifest.json()["data"]["state"] == "remote_unknown"
        assert bad_manifest.json()["data"]["error_code"] == "phase_receipt_invalid"
        backend.remote_read_mutation = None
        recovered_manifest = client.get(f"/api/v1/autodl/remote-tasks/{manifest_task['id']}")
        assert recovered_manifest.json()["data"]["state"] == "succeeded"
    finally:
        client.__exit__(None, None, None)


def test_disconnect_after_submit_is_remote_unknown_and_is_reconciled_once(tmp_path) -> None:
    client, _credentials, backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        _bind_marker_with_host_preflight(client, profile, "bootstrap-disconnect-host-001")
        backend.disconnect_after_submit = True
        task = _submit_bootstrap(client, profile, "bootstrap-disconnect-001")
        assert task["state"] == "remote_unknown"
        assert task["error_code"] == "remote_unknown"
        assert task["submission_receipt_sha256"] is None
        backend.disconnect_after_submit = False

        first_get = client.get(f"/api/v1/autodl/remote-tasks/{task['id']}")
        assert first_get.status_code == 200, first_get.text
        assert first_get.json()["data"]["state"] == "succeeded"
        assert first_get.json()["data"]["error_code"] is None
        commands_after_reconcile = len(backend.commands)
        second_get = client.get(f"/api/v1/autodl/remote-tasks/{task['id']}")
        assert second_get.status_code == 200, second_get.text
        assert second_get.json()["data"]["state"] == "succeeded"
        assert len(backend.commands) == commands_after_reconcile
    finally:
        client.__exit__(None, None, None)


def test_sftp_disconnect_after_submit_receipt_launch_is_remote_unknown(tmp_path) -> None:
    client, _credentials, backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        _bind_marker_with_host_preflight(client, profile, "bootstrap-sftp-host-001")
        backend.disconnect_on_exists_after_submit = True
        task = _submit_bootstrap(client, profile, "bootstrap-sftp-disconnect-001")
        assert task["state"] == "remote_unknown"
        assert task["submission_receipt_sha256"] is None

        backend.disconnect_on_exists_after_submit = False
        recovered = client.get(f"/api/v1/autodl/remote-tasks/{task['id']}")
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["data"]["state"] == "succeeded"
    finally:
        client.__exit__(None, None, None)


def test_failed_remote_submission_receipt_is_validated_and_persisted(tmp_path) -> None:
    client, _credentials, backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        _bind_marker_with_host_preflight(client, profile, "bootstrap-submit-fail-host-001")
        backend.bootstrap_submit_state = "failed"

        task = _submit_bootstrap(client, profile, "bootstrap-submit-fail-001")

        assert task["state"] == "failed"
        assert task["error_code"] == "bootstrap_submit_failed"
        assert task["submission_receipt_sha256"]
        receipt_path = tmp_path / task["submission_receipt_relpath"]
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert receipt["state"] == "failed"
        assert receipt["error"] == "fixture_submit_failed"
        assert receipt["request_id"] == "bootstrap-submit-fail-001"
        assert task["phase_receipt_sha256"]
        phase_path = tmp_path / task["phase_receipt_relpath"]
        phase = json.loads(phase_path.read_text(encoding="utf-8"))
        assert phase["state"] == "failed"
        assert phase["error"] == receipt["error"]
    finally:
        client.__exit__(None, None, None)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda receipt: receipt.__setitem__("tmux_session", "forged-session"),
        lambda receipt: receipt.__setitem__("task_dir", "/tmp/forged-task"),
        lambda receipt: receipt.__setitem__(
            "requirements_lock_path", "/tmp/forged-requirements.lock"
        ),
        lambda receipt: receipt.pop("error"),
        lambda receipt: receipt.__setitem__("error", "   "),
        lambda receipt: receipt.__setitem__("error", "different failure"),
    ],
    ids=(
        "tmux-session",
        "task-dir",
        "requirements-path",
        "missing-error",
        "blank-error",
        "error-mismatch",
    ),
)
def test_failed_remote_submission_requires_a_strict_matching_phase_receipt(
    tmp_path, mutation
) -> None:
    client, _credentials, backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        _bind_marker_with_host_preflight(client, profile, "bootstrap-failed-phase-host")
        backend.bootstrap_submit_state = "failed"
        backend.bootstrap_phase_mutation = mutation

        task = _submit_bootstrap(client, profile, "bootstrap-failed-phase-request")

        assert task["state"] == "remote_unknown"
        assert task["error_code"] == "remote_unknown"
        assert task["phase_receipt_sha256"] is None
    finally:
        client.__exit__(None, None, None)


def test_submission_receipt_requires_the_exact_derived_tmux_session(tmp_path) -> None:
    client, _credentials, backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        _bind_marker_with_host_preflight(client, profile, "bootstrap-submission-tmux-host")
        backend.bootstrap_submission_mutation = lambda receipt: receipt.__setitem__(
            "tmux_session", "forged-session"
        )

        task = _submit_bootstrap(client, profile, "bootstrap-submission-tmux-request")

        assert task["state"] == "remote_unknown"
        assert task["error_code"] == "remote_unknown"
        assert task["submission_receipt_sha256"] is None
    finally:
        client.__exit__(None, None, None)


def test_prelaunch_transport_loss_is_terminal_and_does_not_strand_active_slot(tmp_path) -> None:
    client, _credentials, backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        _bind_marker_with_host_preflight(client, profile, "bootstrap-prelaunch-host-001")

        def disconnect_before_launch(_path: str, _data: bytes) -> bytes:
            raise AutoDLError("remote_unknown", "fixture transport lost before launch")

        backend.remote_read_mutation = disconnect_before_launch
        task = _submit_bootstrap(client, profile, "bootstrap-prelaunch-loss-001")
        assert task["state"] == "failed"
        assert task["error_code"] == "remote_unknown"
        assert len(backend.commands) == 1  # host preflight only; bootstrap was never launched.

        backend.remote_read_mutation = None
        retry = _submit_bootstrap(client, profile, "bootstrap-after-prelaunch-loss-001")
        assert retry["state"] == "running"
    finally:
        client.__exit__(None, None, None)


def test_ambiguous_submit_transport_loss_replays_same_remote_unknown_request(tmp_path) -> None:
    client, _credentials, backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        _bind_marker_with_host_preflight(client, profile, "bootstrap-ambiguous-host")
        backend.disconnect_before_bootstrap_submit = True
        first = _submit_bootstrap(client, profile, "bootstrap-ambiguous-request")
        assert first["state"] == "remote_unknown"
        assert not backend.bootstrap_tasks

        backend.disconnect_before_bootstrap_submit = False
        replay = _submit_bootstrap(client, profile, "bootstrap-ambiguous-request")
        assert replay["id"] == first["id"]
        assert replay["idempotent_replay"] is True
        assert replay["attempt_no"] == 2
        assert replay["state"] == "running"
        assert replay["error_code"] is None
        assert backend.bootstrap_tasks
    finally:
        client.__exit__(None, None, None)


def test_submitting_crash_replay_allocates_a_new_local_attempt_generation(tmp_path) -> None:
    client, _credentials, backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        _bind_marker_with_host_preflight(client, profile, "bootstrap-crash-window-host")
        backend.disconnect_after_submit = True
        first = _submit_bootstrap(client, profile, "bootstrap-crash-window-request")
        assert first["state"] == "remote_unknown"
        assert first["attempt_no"] == 1

        artifact_dir = tmp_path / "workspace" / "autodl" / "remote-tasks" / first["id"] / "attempts"
        attempt_one_stderr = (artifact_dir / "0001" / "submit.stderr").read_bytes()
        assert attempt_one_stderr

        # Reconstruct the exact crash boundary: attempt-1 artifacts reached disk, the
        # remote receipt exists, but SQLite never committed submitting -> remote_unknown.
        database_path = tmp_path / "database" / "model-factory.sqlite3"
        with sqlite3.connect(database_path) as connection:
            connection.execute(
                """
                UPDATE autodl_remote_task
                SET state = 'submitting', error_code = NULL
                WHERE id = ?
                """,
                (first["id"],),
            )
            connection.commit()

        backend.disconnect_after_submit = False
        replay = _submit_bootstrap(client, profile, "bootstrap-crash-window-request")

        assert replay["id"] == first["id"]
        assert replay["idempotent_replay"] is True
        assert replay["attempt_no"] == 2
        assert replay["state"] == "running"
        assert (artifact_dir / "0001" / "submit.stderr").read_bytes() == attempt_one_stderr
        assert (artifact_dir / "0002" / "submit.stdout").read_bytes()
        assert (artifact_dir / "0002" / "submit.stderr").read_bytes() == b""
    finally:
        client.__exit__(None, None, None)


def test_inactive_remote_process_restarts_same_request_after_reconcile(tmp_path) -> None:
    client, _credentials, backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        _bind_marker_with_host_preflight(client, profile, "bootstrap-inactive-host")
        backend.bootstrap_reconcile_state = "remote_unknown"
        first = _submit_bootstrap(client, profile, "bootstrap-inactive-request")
        assert first["state"] == "running"

        reconciled = client.get(f"/api/v1/autodl/remote-tasks/{first['id']}")
        assert reconciled.status_code == 200, reconciled.text
        assert reconciled.json()["data"]["state"] == "remote_unknown"

        backend.bootstrap_reconcile_state = "running"
        replay = _submit_bootstrap(client, profile, "bootstrap-inactive-request")
        assert replay["id"] == first["id"]
        assert replay["attempt_no"] == 2
        assert replay["state"] == "running"
        submit_commands = [
            command
            for command in backend.commands
            if "/mf0_toolchain_bootstrap.py submit " in command
        ]
        assert len(submit_commands) == 2
    finally:
        client.__exit__(None, None, None)


def test_submitting_task_replay_restages_and_launches_same_request(tmp_path) -> None:
    client, _credentials, backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        _bind_marker_with_host_preflight(client, profile, "bootstrap-restart-host-001")
        database_path = tmp_path / "database" / "model-factory.sqlite3"
        with sqlite3.connect(database_path) as connection:
            connection.row_factory = sqlite3.Row
            task, created = create_bootstrap_task(
                connection,
                profile_id=profile["id"],
                request_id="bootstrap-restart-replay-001",
            )
            assert created is True
            task = transition_remote_task(
                connection,
                task.id,
                expected_state="queued",
                state="submitting",
            )

        assert backend.commands == [backend.commands[0]]  # host preflight only
        read_only = client.get(f"/api/v1/autodl/remote-tasks/{task.id}")
        assert read_only.status_code == 200, read_only.text
        assert read_only.json()["data"]["state"] == "submitting"
        assert backend.commands == [backend.commands[0]]
        replay = _submit_bootstrap(client, profile, task.request_id)
        assert replay["id"] == task.id
        assert replay["idempotent_replay"] is True
        assert replay["state"] == "running"
        assert "/mf0_toolchain_bootstrap.py submit " in backend.commands[-1]
    finally:
        client.__exit__(None, None, None)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda receipt: receipt.pop("platform"),
        lambda receipt: receipt["python_packages"]["torch"].update(importable=False),
        lambda receipt: receipt["python_packages"]["transformers"].update(version="0.0.0"),
        lambda receipt: receipt["torch_runtime"].update(cuda_available=False),
        lambda receipt: receipt["toolchain"]["checkouts"]["llama_cpp"].update(
            actual_revision="0" * 40
        ),
        lambda receipt: receipt["training_clis"]["checks"]["llamafactory_cli"].update(
            executable="/tmp/forged-cli"
        ),
        lambda receipt: receipt["pip_freeze"].update(stdout=""),
    ],
    ids=(
        "platform",
        "package-import",
        "package-version",
        "torch-cuda",
        "checkout-revision",
        "cli-path",
        "pip-freeze",
    ),
)
def test_training_preflight_rejects_incomplete_or_forged_success_receipt(
    tmp_path, mutation
) -> None:
    client, _credentials, backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        _bind_marker_with_host_preflight(client, profile, "bootstrap-strict-receipt-host")
        task = _submit_bootstrap(client, profile, "bootstrap-strict-receipt")
        completed = client.get(f"/api/v1/autodl/remote-tasks/{task['id']}")
        assert completed.json()["data"]["state"] == "succeeded"

        backend.receipt_mutation = mutation
        response = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "training", "request_id": "training-forged-receipt"},
        )
        assert response.status_code == 200, response.text
        result = response.json()["data"]
        assert result["state"] == "failed"
        assert result["error_code"] == "preflight_receipt_invalid"
    finally:
        client.__exit__(None, None, None)


def test_training_preflight_accepts_locked_torch_public_versions_with_cuda_local_tags(
    tmp_path,
) -> None:
    client, _credentials, backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        _bind_marker_with_host_preflight(client, profile, "bootstrap-local-version-host")
        task = _submit_bootstrap(client, profile, "bootstrap-local-version")
        completed = client.get(f"/api/v1/autodl/remote-tasks/{task['id']}")
        assert completed.json()["data"]["state"] == "succeeded"

        def add_cuda_local_versions(receipt: dict) -> None:
            local_versions = {
                "torch": "2.6.0+cu124",
                "torchvision": "0.21.0+cu124",
                "torchaudio": "2.6.0+cu124",
            }
            for name, version in local_versions.items():
                receipt["python_packages"][name]["version"] = version
            receipt["torch_runtime"]["version"] = local_versions["torch"]
            lines = receipt["pip_freeze"]["stdout"].splitlines()
            receipt["pip_freeze"]["stdout"] = (
                "\n".join(
                    f"{name}=={local_versions[name]}" if name in local_versions else line
                    for line in lines
                    for name in [line.split("==", 1)[0]]
                )
                + "\n"
            )

        backend.receipt_mutation = add_cuda_local_versions
        response = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "training", "request_id": "training-local-version"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["state"] == "succeeded"
    finally:
        client.__exit__(None, None, None)


def test_training_preflight_requires_matching_successful_bootstrap_hash(tmp_path) -> None:
    client, _credentials, _backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        denied = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "training", "request_id": "training-before-bootstrap-001"},
        )
        assert denied.status_code == 409
        assert denied.json()["error"]["code"] == "toolchain_bootstrap_required"
    finally:
        client.__exit__(None, None, None)


@pytest.mark.parametrize("cuda_value", [None, "12.6"])
def test_bootstrap_reconcile_rejects_missing_or_wrong_runtime_manifest_cuda(
    tmp_path, cuda_value
) -> None:
    client, _credentials, backend, profile = _client_with_confirmed_profile(tmp_path)
    try:
        _bind_marker_with_host_preflight(client, profile, "bootstrap-manifest-cuda-host")
        task = _submit_bootstrap(client, profile, "bootstrap-manifest-cuda")

        def mutate_manifest(manifest: dict) -> None:
            if cuda_value is None:
                manifest["runtime"].pop("cuda")
            else:
                manifest["runtime"]["cuda"]["toolkit_major_minor"] = cuda_value

        backend.bootstrap_manifest_mutation = mutate_manifest
        reconciled = client.get(f"/api/v1/autodl/remote-tasks/{task['id']}")
        assert reconciled.status_code == 200, reconciled.text
        assert reconciled.json()["data"]["state"] == "remote_unknown"
        assert reconciled.json()["data"]["error_code"] == "runtime_manifest_invalid"
    finally:
        client.__exit__(None, None, None)
