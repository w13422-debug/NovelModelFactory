from __future__ import annotations

import errno
import sqlite3
import socket
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from model_factory.server.app import create_app
from model_factory.autodl.profiles import AutoDLError, RemoteProfile
from model_factory.autodl.ssh import HostKeyProbe, ParamikoSshBackend, write_confirmed_host_key
import model_factory.autodl.ssh as ssh_module
from tests.fakes_autodl import FakeCredentialStore, FakeSshBackend


@pytest.mark.parametrize("error", [OSError(errno.EEXIST, "already exists"), OSError("Failure")])
def test_paramiko_exclusive_write_maps_sftp_existing_file_to_replayable_conflict(
    error,
) -> None:
    class Sftp:
        @staticmethod
        def open(_path: str, _mode: str):
            raise error

        @staticmethod
        def stat(_path: str):
            return object()

    session = object.__new__(ssh_module.ParamikoRemoteSession)
    session._sftp = Sftp()
    session.mkdir_p = lambda _path: None

    with pytest.raises(AutoDLError) as captured:
        session.write_exclusive(
            "/root/autodl-tmp/novel-model-factory-v1/jobs/task/asset.json", b"exact"
        )

    assert captured.value.code == "remote_write_conflict"
    assert captured.value.status_code == 409


def _create_profile(client: TestClient) -> dict:
    response = client.post(
        "/api/v1/autodl/profiles",
        json={
            "name": "AutoDL A",
            "host": "connect.example.com",
            "port": 22440,
            "username": "root",
            "auth_kind": "password",
            "secret": "fixture-secret",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_production_autodl_code_has_no_automatic_host_key_acceptance() -> None:
    root = Path(ssh_module.__file__).resolve().parent
    rendered = "\n".join(
        path.read_text(encoding="utf-8") for path in root.glob("*.py") if path.name != "__init__.py"
    )
    assert "AutoAddPolicy" not in rendered
    assert "WarningPolicy" not in rendered
    assert "accept-new" not in rendered


def test_timeout_after_remote_launch_is_ambiguous_not_a_clean_failure() -> None:
    before_launch = ssh_module._classify_transport_error(socket.timeout(), after_launch=False)
    after_launch = ssh_module._classify_transport_error(socket.timeout(), after_launch=True)

    assert before_launch.code == "ssh_timeout"
    assert after_launch.code == "remote_unknown"


def test_remote_command_drains_both_streams_before_reading_exit_status() -> None:
    class Channel:
        def __init__(self) -> None:
            self.stdout = [b"out-1", b"out-2"]
            self.stderr = [b"err-1"]
            self.polls = 0
            self.exit_read = False

        def recv_ready(self):
            return bool(self.stdout)

        def recv(self, _size):
            return self.stdout.pop(0)

        def recv_stderr_ready(self):
            return bool(self.stderr)

        def recv_stderr(self, _size):
            return self.stderr.pop(0)

        def exit_status_ready(self):
            self.polls += 1
            return self.polls >= 2

        def recv_exit_status(self):
            assert self.stdout == []
            assert self.stderr == []
            self.exit_read = True
            return 7

        def exec_command(self, command):
            assert command == "python3 runner.py"

        def settimeout(self, timeout):
            assert 0 < timeout <= 1.0

        def close(self):
            raise AssertionError("successful channel must not be closed as an error")

    channel = Channel()

    class Transport:
        def is_active(self):
            return True

        def open_session(self, timeout):
            assert 0 < timeout <= 1.0
            return channel

    class Client:
        def get_transport(self):
            return Transport()

    session = object.__new__(ssh_module.ParamikoRemoteSession)
    session._client = Client()
    result = session.run("python3 runner.py", timeout=1.0)

    assert result.exit_code == 7
    assert result.stdout == b"out-1out-2"
    assert result.stderr == b"err-1"
    assert channel.exit_read is True


def test_remote_command_deadline_closes_channel_and_returns_unknown() -> None:
    class Channel:
        closed = False

        def recv_ready(self):
            return False

        def recv_stderr_ready(self):
            return False

        def exit_status_ready(self):
            return False

        def exec_command(self, _command):
            return None

        def settimeout(self, timeout):
            assert 0 < timeout <= 0.01

        def close(self):
            self.closed = True

    channel = Channel()

    class Transport:
        def is_active(self):
            return True

        def open_session(self, timeout):
            assert 0 < timeout <= 0.01
            return channel

    class Client:
        def get_transport(self):
            return Transport()

    session = object.__new__(ssh_module.ParamikoRemoteSession)
    session._client = Client()
    with pytest.raises(AutoDLError) as captured:
        session.run("python3 runner.py", timeout=0.01)

    assert captured.value.code == "remote_unknown"
    assert channel.closed is True


def test_blocked_exec_request_is_closed_by_the_same_command_deadline() -> None:
    release = threading.Event()

    class Channel:
        closed = False

        def settimeout(self, timeout):
            assert 0 < timeout <= 0.02

        def exec_command(self, _command):
            release.wait()

        def recv_ready(self):
            return False

        def recv_stderr_ready(self):
            return False

        def exit_status_ready(self):
            return False

        def close(self):
            self.closed = True
            release.set()

    channel = Channel()

    class Transport:
        def is_active(self):
            return True

        def open_session(self, timeout):
            assert 0 < timeout <= 0.02
            return channel

    class Client:
        def get_transport(self):
            return Transport()

    session = object.__new__(ssh_module.ParamikoRemoteSession)
    session._client = Client()
    started = time.monotonic()
    with pytest.raises(AutoDLError) as captured:
        session.run("python3 runner.py", timeout=0.02)

    assert time.monotonic() - started < 0.5
    assert captured.value.code == "remote_unknown"
    assert channel.closed is True


def test_host_key_requires_fresh_explicit_confirmation_without_reading_secret(tmp_path) -> None:
    credentials = FakeCredentialStore()
    backend = FakeSshBackend()
    app = create_app(data_dir=tmp_path, credential_store=credentials, ssh_backend=backend)
    with TestClient(app) as client:
        profile = _create_profile(client)
        first = client.post(f"/api/v1/autodl/profiles/{profile['id']}/probe-host-key", json={})
        assert first.status_code == 200
        probe = first.json()["data"]
        assert probe["state"] == "confirmation_required"
        assert probe["endpoint"] == "[connect.example.com]:22440"
        assert credentials.get_calls == 0

        stale = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/probe-host-key",
            json={
                "confirmation": "confirm-exact-host-key",
                "expected_algorithm": probe["algorithm"],
                "expected_fingerprint": "SHA256:" + "A" * 43,
            },
        )
        assert stale.status_code == 409

        confirmed = client.post(
            f"/api/v1/autodl/profiles/{profile['id']}/probe-host-key",
            json={
                "confirmation": "confirm-exact-host-key",
                "expected_algorithm": probe["algorithm"],
                "expected_fingerprint": probe["fingerprint"],
            },
        )
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["data"]["state"] == "trusted"
        assert credentials.get_calls == 0

        trusted = client.post(f"/api/v1/autodl/profiles/{profile['id']}/probe-host-key", json={})
        assert trusted.status_code == 200
        backend.replace_host_key()
        changed = client.post(f"/api/v1/autodl/profiles/{profile['id']}/probe-host-key", json={})
        assert changed.status_code == 409
        assert changed.json()["error"]["code"] == "host_key_changed"
        assert credentials.get_calls == 0

    with sqlite3.connect(tmp_path / "database" / "model-factory.sqlite3") as connection:
        saved = connection.execute(
            "SELECT hostkey_algorithm, hostkey_sha256, known_hosts_relpath "
            "FROM remote_instance_profile WHERE id = ?",
            (profile["id"],),
        ).fetchone()
    assert saved[0] == probe["algorithm"]
    assert saved[1] == probe["fingerprint"]
    assert (tmp_path / saved[2]).is_file()


def test_paramiko_auth_disables_agent_and_default_key_discovery(tmp_path, monkeypatch) -> None:
    backend = ParamikoSshBackend()
    key = FakeSshBackend().key
    probe = HostKeyProbe.from_key(key)
    now = datetime.now(UTC).isoformat()
    profile = RemoteProfile(
        id="autodl-" + "a" * 32,
        name="A",
        host="connect.example.com",
        port=22440,
        username="root",
        auth_kind="password",
        credential_ref="fake",
        identity_file=None,
        known_hosts_relpath="ssh/known-hosts/a",
        hostkey_algorithm=probe.algorithm,
        hostkey_sha256=probe.fingerprint,
        hostkey_confirmed_at=now,
        instance_marker=None,
        enabled=True,
        revision=1,
        created_at=now,
        updated_at=now,
    )
    known_hosts = tmp_path / "known_hosts"
    unconfirmed = replace(
        profile,
        hostkey_algorithm=None,
        hostkey_sha256=None,
        hostkey_confirmed_at=None,
    )
    write_confirmed_host_key(known_hosts, unconfirmed, probe)

    class Transport:
        def is_active(self):
            return True

        def get_remote_server_key(self):
            return key

        def set_keepalive(self, _seconds):
            return None

    class Client:
        def __init__(self):
            self.arguments = None

        def load_host_keys(self, _path):
            return None

        def set_missing_host_key_policy(self, policy):
            assert policy.__class__.__name__ == "RejectPolicy"

        def connect(self, **kwargs):
            self.arguments = kwargs

        def get_transport(self):
            return Transport()

        def close(self):
            return None

    client = Client()
    monkeypatch.setattr(ssh_module.paramiko, "SSHClient", lambda: client)
    monkeypatch.setattr(ssh_module, "ParamikoRemoteSession", lambda item: item)
    assert backend.connect(profile, secret="secret", known_hosts_path=known_hosts) is client
    assert client.arguments["allow_agent"] is False
    assert client.arguments["look_for_keys"] is False
    assert client.arguments["password"] == "secret"
