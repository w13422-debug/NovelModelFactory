from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from model_factory.autodl.preflight import (
    NETWORK_SCHEMA,
    _canonical_sha256,
    _validate_receipt,
    create_attempt,
    transition_attempt,
)
from model_factory.autodl.profiles import AutoDLError
from model_factory.autodl.remote_tasks import (
    _LOCAL_PREFLIGHT_CLAIMS,
    claim_preflight_remote_task,
    remote_task_queue_status,
)
from model_factory.core.database import connect_database, migrate
from model_factory.autodl.ssh import INSTANCE_MARKER_PATH
from model_factory.server.app import create_app
from tests.fakes_autodl import FakeCredentialStore, FakeRemoteSession, FakeSshBackend


def _ready_client(tmp_path) -> tuple[TestClient, FakeCredentialStore, FakeSshBackend, dict]:
    credentials = FakeCredentialStore()
    backend = FakeSshBackend()
    app = create_app(data_dir=tmp_path, credential_store=credentials, ssh_backend=backend)
    client = TestClient(app)
    client.__enter__()
    profile = client.post(
        "/api/v1/autodl/profiles",
        json={
            "name": "AutoDL Preflight",
            "host": "connect.example.com",
            "port": 22440,
            "username": "root",
            "auth_kind": "password",
            "secret": "fixture-secret",
        },
    ).json()["data"]
    probe = client.post(f"/api/v1/autodl/profiles/{profile['id']}/probe-host-key", json={}).json()[
        "data"
    ]
    confirmed = client.post(
        f"/api/v1/autodl/profiles/{profile['id']}/probe-host-key",
        json={
            "confirmation": "confirm-exact-host-key",
            "expected_algorithm": probe["algorithm"],
            "expected_fingerprint": probe["fingerprint"],
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    return client, credentials, backend, profile


def _bootstrap_success(client: TestClient, profile: dict) -> dict:
    host = client.post(
        f"/api/v1/autodl/profiles/{profile['id']}/preflight",
        json={"phase": "host", "request_id": "bootstrap-host-001"},
    )
    assert host.status_code == 200, host.text
    assert host.json()["data"]["state"] == "succeeded"
    submitted = client.post(
        f"/api/v1/autodl/profiles/{profile['id']}/toolchain-bootstrap",
        json={"request_id": "bootstrap-toolchain-001"},
    )
    assert submitted.status_code == 200, submitted.text
    task = submitted.json()["data"]
    assert task["state"] == "running"
    settled = client.get(f"/api/v1/autodl/remote-tasks/{task['id']}")
    assert settled.status_code == 200, settled.text
    assert settled.json()["data"]["state"] == "succeeded"
    return settled.json()["data"]


def test_preflight_is_receipt_bound_persistent_and_request_id_idempotent(tmp_path) -> None:
    client, credentials, backend, profile = _ready_client(tmp_path)
    try:
        request = {"phase": "host", "request_id": "host-contract-001"}
        first = client.post(f"/api/v1/autodl/profiles/{profile['id']}/preflight", json=request)
        assert first.status_code == 200, first.text
        result = first.json()["data"]
        assert result["state"] == "succeeded"
        assert result["receipt_sha256"]
        assert result["receipt_relpath"].startswith("workspace/autodl/preflights/")
        receipt_path = tmp_path / Path(result["receipt_relpath"])
        assert receipt_path.is_file()
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert receipt["run_id"] == result["run_id"]
        assert receipt["runner_sha256"] == result["runner_sha256"]
        assert backend.connect_secrets == ["fixture-secret"]
        assert credentials.get_calls == 1
        assert INSTANCE_MARKER_PATH in backend.remote_files

        replay = client.post(f"/api/v1/autodl/profiles/{profile['id']}/preflight", json=request)
        assert replay.status_code == 200
        assert replay.json()["data"]["id"] == result["id"]
        assert replay.json()["data"]["idempotent_replay"] is True
        assert backend.connect_calls == 1
        assert credentials.get_calls == 1
        fetched = client.get(f"/api/v1/autodl/preflights/{result['id']}")
        assert fetched.json()["data"]["state"] == "succeeded"
    finally:
        client.__exit__(None, None, None)


def test_preflight_queues_behind_active_task_without_remote_side_effects(tmp_path) -> None:
    client, credentials, backend, profile = _ready_client(tmp_path)
    try:
        connection = connect_database(tmp_path / "database" / "model-factory.sqlite3")
        connection.execute(
            """
            INSERT INTO autodl_remote_task(
                id,profile_id,phase,attempt_no,request_id,run_id,input_fingerprint,state,
                queue_seq,runner_sha256,toolchain_lock_sha256,remote_relpath,started_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "active-before-preflight",
                profile["id"],
                "bootstrap_toolchain",
                1,
                "active-before-preflight-request",
                "active-before-preflight-run",
                "a" * 64,
                "running",
                1,
                "b" * 64,
                "c" * 64,
                "jobs/active-before-preflight",
                "2026-08-13T00:00:00Z",
            ),
        )
        connection.commit()
        connection.close()
        before_probe = backend.probe_calls
        before_connect = backend.connect_calls
        before_credentials = credentials.get_calls

        response = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "host", "request_id": "queued-preflight-001"},
        )
        assert response.status_code == 200, response.text
        queued = response.json()["data"]
        assert queued["state"] == "queued"
        assert queued["queue_seq"] == 2
        assert queued["queue_position"] == 1
        assert queued["active_task_id"] == "active-before-preflight"
        assert queued["claimable"] is False
        assert backend.probe_calls == before_probe
        assert backend.connect_calls == before_connect
        assert credentials.get_calls == before_credentials

        replay = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "host", "request_id": "queued-preflight-001"},
        ).json()["data"]
        assert replay["id"] == queued["id"]
        assert replay["remote_task_id"] == queued["remote_task_id"]
        assert replay["queue_seq"] == queued["queue_seq"]
        assert replay["idempotent_replay"] is True
    finally:
        client.__exit__(None, None, None)


def test_unexpected_local_preflight_error_settles_claim_and_releases_fifo(
    tmp_path, monkeypatch
) -> None:
    client, _credentials, _backend, profile = _ready_client(tmp_path)
    try:
        import model_factory.autodl.api as autodl_api

        monkeypatch.setattr(
            autodl_api,
            "execute_remote_preflight",
            lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("fixture crash")),
        )
        with pytest.raises(RuntimeError, match="fixture crash"):
            client.post(
                f"/api/v1/autodl/profiles/{profile['id']}/preflight",
                json={"phase": "host", "request_id": "unexpected-crash-001"},
            )

        replay = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "host", "request_id": "unexpected-crash-001"},
        )
        assert replay.status_code == 200
        failed = replay.json()["data"]
        assert failed["state"] == "failed"
        assert failed["error_code"] == "preflight_interrupted"

        connection = connect_database(tmp_path / "database" / "model-factory.sqlite3")
        parent = connection.execute(
            "SELECT state,error_code FROM autodl_remote_task WHERE id=?",
            (failed["remote_task_id"],),
        ).fetchone()
        assert parent["state"] == "failed"
        assert parent["error_code"] == "preflight_interrupted"
        connection.close()

        monkeypatch.undo()
        next_attempt = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "host", "request_id": "unexpected-crash-002"},
        )
        assert next_attempt.status_code == 200
        assert next_attempt.json()["data"]["state"] == "succeeded"
    finally:
        client.__exit__(None, None, None)


def test_transition_error_after_claim_is_recovered_without_restart(
    tmp_path, monkeypatch
) -> None:
    client, _credentials, _backend, profile = _ready_client(tmp_path)
    try:
        import model_factory.autodl.api as autodl_api

        monkeypatch.setattr(
            autodl_api,
            "transition_attempt",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                RuntimeError("transition fixture crash")
            ),
        )
        with pytest.raises(RuntimeError, match="transition fixture crash"):
            client.post(
                f"/api/v1/autodl/profiles/{profile['id']}/preflight",
                json={"phase": "host", "request_id": "transition-crash-001"},
            )
        replay = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "host", "request_id": "transition-crash-001"},
        )
        assert replay.status_code == 200
        assert replay.json()["data"]["state"] == "failed"
        assert replay.json()["data"]["error_code"] == "preflight_interrupted"
        monkeypatch.undo()
        following = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "host", "request_id": "transition-crash-002"},
        )
        assert following.status_code == 200
        assert following.json()["data"]["state"] == "succeeded"
    finally:
        client.__exit__(None, None, None)


def test_preflight_before_host_key_confirmation_never_reads_or_uses_credentials(tmp_path) -> None:
    credentials = FakeCredentialStore()
    backend = FakeSshBackend()
    app = create_app(data_dir=tmp_path, credential_store=credentials, ssh_backend=backend)
    with TestClient(app) as client:
        profile = client.post(
            "/api/v1/autodl/profiles",
            json={
                "name": "Unconfirmed",
                "host": "connect.example.com",
                "port": 22440,
                "username": "root",
                "auth_kind": "password",
                "secret": "fixture-secret",
            },
        ).json()["data"]
        response = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "host", "request_id": "unconfirmed-001"},
        )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "host_key_confirmation_required"
    assert credentials.get_calls == 0
    assert backend.connect_calls == 0


def test_invalid_remote_receipt_cannot_be_reported_as_pass(tmp_path) -> None:
    client, _credentials, backend, profile = _ready_client(tmp_path)
    try:
        _bootstrap_success(client, profile)
        backend.receipt_mutation = lambda receipt: receipt.__setitem__("runner_sha256", "0" * 64)
        response = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "host", "request_id": "invalid-receipt-001"},
        )
        assert response.status_code == 200
        result = response.json()["data"]
        assert result["state"] == "failed"
        assert result["error_code"] == "preflight_receipt_invalid"
        assert result["receipt_sha256"] is None

        backend.receipt_mutation = lambda receipt: receipt["failures"].append(
            "torch_cuda_unavailable"
        )
        inconsistent = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "host", "request_id": "invalid-receipt-002"},
        )
        assert inconsistent.status_code == 200
        assert inconsistent.json()["data"]["state"] == "failed"
        assert inconsistent.json()["data"]["error_code"] == "preflight_receipt_invalid"

        backend.receipt_mutation = lambda receipt: receipt["toolchain"].__setitem__(
            "status", "fail"
        )
        bad_toolchain = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "training", "request_id": "invalid-receipt-003"},
        )
        assert bad_toolchain.status_code == 200
        assert bad_toolchain.json()["data"]["state"] == "failed"
        assert bad_toolchain.json()["data"]["error_code"] == "preflight_receipt_invalid"

        backend.receipt_mutation = lambda receipt: receipt["tools"]["nvcc"].__setitem__(
            "toolkit_major_minor", "12.6"
        )
        bad_nvcc = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "training", "request_id": "invalid-receipt-004"},
        )
        assert bad_nvcc.status_code == 200
        assert bad_nvcc.json()["data"]["state"] == "failed"
        assert bad_nvcc.json()["data"]["error_code"] == "preflight_receipt_invalid"
    finally:
        client.__exit__(None, None, None)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda receipt: receipt.pop("network"),
        lambda receipt: receipt["network"].update(status="fail"),
        lambda receipt: receipt["network"]["scope"].update(model_lock_sha256="0" * 64),
        lambda receipt: receipt["network"]["checks"].pop(),
        lambda receipt: receipt["network"]["checks"][0].update(required=False),
        lambda receipt: receipt["network"]["checks"][0]["stages"]["dns"].update(
            status="fail", error_code="dns_unavailable"
        ),
    ],
    ids=("missing", "forged-status", "forged-scope", "missing-check", "required", "stage"),
)
def test_pass_receipt_rejects_missing_or_forged_network(tmp_path, mutation) -> None:
    client, _credentials, backend, profile = _ready_client(tmp_path)
    try:
        backend.receipt_mutation = mutation
        response = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "host", "request_id": "network-forged-" + uuid.uuid4().hex},
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["state"] == "failed"
        assert response.json()["data"]["error_code"] == "preflight_receipt_invalid"
    finally:
        client.__exit__(None, None, None)


def test_fail_receipt_rejects_missing_or_forged_network(tmp_path) -> None:
    client, _credentials, backend, profile = _ready_client(tmp_path)
    try:
        backend.preflight_passes = False
        backend.receipt_mutation = lambda receipt: receipt.pop("network")
        missing = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "host", "request_id": "network-fail-missing"},
        )
        assert missing.status_code == 200, missing.text
        assert missing.json()["data"]["error_code"] == "preflight_receipt_invalid"

        def forged(receipt) -> None:
            first = receipt["network"]["checks"][0]
            first["status"] = "fail"
            first["failed_stage"] = "dns"
            first["stages"]["dns"] = {"status": "fail", "error_code": "dns_unavailable"}
            first["stages"]["tcp"] = {"status": "not_run", "error_code": None}
            first["stages"]["tls"] = {"status": "not_run", "error_code": None}
            first["stages"]["http_semantic"] = {"status": "not_run", "error_code": None}
            receipt["network"].update(status="fail", error_code="required_network_check_failed")
            # The failure list deliberately omits the exact network failure code.

        backend.receipt_mutation = forged
        forged_response = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "host", "request_id": "network-fail-forged"},
        )
        assert forged_response.status_code == 200, forged_response.text
        assert forged_response.json()["data"]["error_code"] == "preflight_receipt_invalid"
    finally:
        client.__exit__(None, None, None)


def test_instance_busy_receipt_has_one_strict_pre_network_contract(tmp_path) -> None:
    connection = connect_database(tmp_path / "busy.sqlite3")
    migrate(
        connection,
        Path(__file__).resolve().parents[1] / "model_factory" / "core" / "migrations",
    )
    connection.execute(
        """
        INSERT INTO remote_instance_profile(
            id,name,host,port,username,auth_kind,credential_ref,known_hosts_relpath
        ) VALUES (
            'profile-busy','Busy','example.invalid',22,'root','password',
            'credential-busy','busy'
        )
        """
    )
    connection.commit()
    attempt, created = create_attempt(
        connection,
        profile_id="profile-busy",
        phase="training",
        request_id="instance-busy-contract",
    )
    assert created is True
    scope = {
        "phase": "training",
        "toolchain_lock_sha256": None,
        "model_lock_sha256": None,
        "model_candidate_scope": ["qwen25-7b-instruct", "qwen3-8b-nonthinking"],
        "resources": [],
    }
    receipt = {
        "schema": "model-factory-autodl-preflight/v1",
        "run_id": attempt.run_id,
        "phase": "training",
        "status": "fail",
        "generated_at": "2026-08-13T00:00:00+00:00",
        "platform": {},
        "disk": {},
        "tools": {},
        "network": {
            "schema": NETWORK_SCHEMA,
            "phase": "training",
            "scope": scope,
            "scope_sha256": _canonical_sha256(scope),
            "status": "fail",
            "checks": [],
            "error_code": "instance_busy",
        },
        "packages": {},
        "pip_freeze": {},
        "torch": {},
        "toolchain": {},
        "training_clis": {},
        "runner_sha256": attempt.runner_sha256,
        "failures": ["instance_busy"],
    }
    raw = (json.dumps(receipt, sort_keys=True) + "\n").encode()
    assert _validate_receipt(raw, attempt=attempt, exit_code=2) == receipt

    forged = json.loads(raw)
    forged["network"]["checks"] = [{"id": "forged"}]
    with pytest.raises(AutoDLError, match="instance_busy"):
        _validate_receipt(json.dumps(forged).encode(), attempt=attempt, exit_code=2)
    with pytest.raises(AutoDLError, match="instance_busy"):
        _validate_receipt(raw, attempt=attempt, exit_code=1)
    connection.close()


def test_environment_failure_and_disconnect_are_not_reported_as_success(tmp_path) -> None:
    client, _credentials, backend, profile = _ready_client(tmp_path)
    try:
        _bootstrap_success(client, profile)
        backend.preflight_passes = False
        failed = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "training", "request_id": "training-fail-001"},
        )
        assert failed.status_code == 200, failed.text
        assert failed.json()["data"]["state"] == "failed"
        assert failed.json()["data"]["error_code"] == "environment_preflight_failed"
        assert failed.json()["data"]["receipt_sha256"]

        backend.preflight_passes = True
        backend.disconnect_after_launch = True
        unknown = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "host", "request_id": "host-unknown-001"},
        )
        assert unknown.status_code == 200, unknown.text
        assert unknown.json()["data"]["state"] == "remote_unknown"
        assert unknown.json()["data"]["error_code"] == "remote_unknown"
        assert unknown.json()["data"]["receipt_sha256"] is None
        profiles = client.get("/api/v1/autodl/profiles").json()["data"]["profiles"]
        assert profiles[0]["instance_marker"] is not None
    finally:
        client.__exit__(None, None, None)


def test_sftp_disconnect_while_reading_post_launch_receipt_is_remote_unknown(
    tmp_path, monkeypatch
) -> None:
    client, _credentials, _backend, profile = _ready_client(tmp_path)
    try:
        _bootstrap_success(client, profile)
        original_exists = FakeRemoteSession.exists
        observed_after_launch: list[bool] = []

        def disconnected_receipt_exists(self, path: str, *, after_launch: bool = False) -> bool:
            if path.endswith("/receipt.json"):
                observed_after_launch.append(after_launch)
                code = "remote_unknown" if after_launch else "remote_transport_error"
                raise AutoDLError(code, "fixture SFTP disconnected after command launch")
            return original_exists(self, path, after_launch=after_launch)

        monkeypatch.setattr(FakeRemoteSession, "exists", disconnected_receipt_exists)
        response = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "host", "request_id": "receipt-sftp-unknown-001"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["state"] == "remote_unknown"
        assert response.json()["data"]["error_code"] == "remote_unknown"
        assert observed_after_launch == [True]
    finally:
        client.__exit__(None, None, None)


def test_confirmed_profile_refuses_missing_instance_marker(tmp_path) -> None:
    client, _credentials, backend, profile = _ready_client(tmp_path)
    try:
        first = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "host", "request_id": "marker-first-001"},
        )
        assert first.json()["data"]["state"] == "succeeded"
        del backend.remote_files[INSTANCE_MARKER_PATH]
        second = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "host", "request_id": "marker-second-001"},
        )
        assert second.status_code == 200
        assert second.json()["data"]["state"] == "failed"
        assert second.json()["data"]["error_code"] == "instance_marker_mismatch"
    finally:
        client.__exit__(None, None, None)


@pytest.mark.parametrize(
    "marker_payload",
    [
        ["not-an-object"],
        {"schema": "model-factory-autodl-instance/v1", "marker": "not-a-uuid"},
    ],
)
def test_invalid_remote_marker_fails_attempt_before_runner_and_replays_terminal_state(
    tmp_path, marker_payload
) -> None:
    client, _credentials, backend, profile = _ready_client(tmp_path)
    try:
        backend.remote_files[INSTANCE_MARKER_PATH] = json.dumps(marker_payload).encode("utf-8")
        request = {"phase": "host", "request_id": "invalid-marker-001"}
        first = client.post(f"/api/v1/autodl/profiles/{profile['id']}/preflight", json=request)
        assert first.status_code == 200, first.text
        assert first.json()["data"]["state"] == "failed"
        assert first.json()["data"]["error_code"] == "instance_marker_invalid"
        assert backend.commands == []

        replay = client.post(f"/api/v1/autodl/profiles/{profile['id']}/preflight", json=request)
        assert replay.status_code == 200
        assert replay.json()["data"]["state"] == "failed"
        assert replay.json()["data"]["idempotent_replay"] is True
    finally:
        client.__exit__(None, None, None)


def test_losing_same_request_replay_claim_does_not_fail_live_attempt(tmp_path) -> None:
    client, _credentials, backend, profile = _ready_client(tmp_path)
    try:
        original_probe = backend.probe_host_key
        database_path = tmp_path / "database" / "model-factory.sqlite3"
        winner_claimed = False

        def probe_after_winner_claims(profile_arg):
            # A concurrent request with the same request_id wins the FIFO claim
            # between this request's claimable check and its own claim attempt.
            nonlocal winner_claimed
            if not winner_claimed:
                winner_claimed = True
                winner_connection = connect_database(database_path)
                queued = winner_connection.execute(
                    """
                    SELECT id, remote_task_id FROM autodl_preflight_attempt
                    WHERE state='queued' ORDER BY created_at, id LIMIT 1
                    """
                ).fetchone()
                assert queued is not None
                claim_preflight_remote_task(
                    winner_connection, str(queued["remote_task_id"])
                )
                transition_attempt(
                    winner_connection,
                    str(queued["id"]),
                    expected_state="staging",
                    state="running",
                )
                winner_connection.commit()
                winner_connection.close()
            return original_probe(profile_arg)

        backend.probe_host_key = probe_after_winner_claims
        response = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/preflight",
            json={"phase": "host", "request_id": "race-losing-replay-001"},
        )
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "remote_task_not_queue_head"
        assert winner_claimed is True

        inspector = connect_database(database_path)
        attempt = inspector.execute(
            """
            SELECT id, state, remote_task_id FROM autodl_preflight_attempt
            WHERE request_id='race-losing-replay-001'
            """
        ).fetchone()
        queue = remote_task_queue_status(inspector, str(attempt["remote_task_id"]))
        inspector.close()
        # The losing replay must not interrupt the live attempt the concurrent
        # request just claimed, and must not release its process-local marker.
        assert attempt["state"] == "running"
        assert queue["active_task_id"] == attempt["remote_task_id"]
        assert queue["claimable"] is False
        assert attempt["remote_task_id"] in _LOCAL_PREFLIGHT_CLAIMS
    finally:
        client.__exit__(None, None, None)
