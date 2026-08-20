from __future__ import annotations

import sqlite3
import uuid

import pytest
from fastapi.testclient import TestClient

from model_factory.autodl.credentials import WindowsCredentialStore
from model_factory.autodl.profiles import AutoDLError, parse_ssh_command
from model_factory.server.app import create_app
from tests.fakes_autodl import FakeCredentialStore, FakeSshBackend


@pytest.mark.parametrize(
    ("command", "host", "port", "username", "identity_file"),
    [
        ("ssh -p 22440 root@connect.example.com", "connect.example.com", 22440, "root", None),
        (
            'ssh -i "C:\\ssh\\autodl" -p 22 root@127.0.0.1',
            "127.0.0.1",
            22,
            "root",
            "C:\\ssh\\autodl",
        ),
        ("ssh -6 -l root [2001:db8::1]", "2001:db8::1", 22, "root", None),
    ],
)
def test_parse_official_ssh_forms(command, host, port, username, identity_file) -> None:
    parsed = parse_ssh_command(command)
    assert (parsed.host, parsed.port, parsed.username, parsed.identity_file) == (
        host,
        port,
        username,
        identity_file,
    )


@pytest.mark.parametrize(
    "command",
    [
        "ssh -p bad root@host",
        "ssh -p 0 root@host",
        "ssh -p 22 -p 23 root@host",
        "ssh -o StrictHostKeyChecking=accept-new root@host",
        "ssh root@host rm -rf /",
        "ssh root@host other@host",
        "ssh -l root other@host",
        "ssh root@@host",
        "ssh root@-host",
        "ssh root@host\nwhoami",
    ],
)
def test_parse_rejects_ambiguous_or_executable_input(command) -> None:
    with pytest.raises(AutoDLError):
        parse_ssh_command(command)


def test_profile_secret_only_enters_credential_store_and_validation_never_echoes_it(
    tmp_path,
) -> None:
    secret = "never-persist-this-password"
    credentials = FakeCredentialStore()
    app = create_app(
        data_dir=tmp_path,
        credential_store=credentials,
        ssh_backend=FakeSshBackend(),
    )
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/autodl/profiles",
            json={
                "name": "AutoDL 测试实例",
                "host": "connect.example.com",
                "port": 22440,
                "username": "root",
                "auth_kind": "password",
                "secret": secret,
            },
        )
        invalid = client.post(
            "/api/v1/autodl/profiles",
            json={
                "name": "错误实例",
                "host": "connect.example.com",
                "port": 70000,
                "username": "root",
                "auth_kind": "password",
                "secret": secret,
            },
        )
        listing = client.get("/api/v1/autodl/profiles")

    assert response.status_code == 200
    assert secret not in response.text
    assert secret not in invalid.text
    assert secret not in listing.text
    profile = response.json()["data"]
    assert profile["has_credential"] is True
    assert "credential_ref" not in profile
    with sqlite3.connect(tmp_path / "database" / "model-factory.sqlite3") as connection:
        row = connection.execute(
            "SELECT credential_ref, identity_file FROM remote_instance_profile"
        ).fetchone()
        assert row[0].startswith("fake:autodl-")
        assert row[1] is None
        assert secret not in "\n".join(
            str(value)
            for table in ("remote_instance_profile", "autodl_preflight_attempt")
            for record in connection.execute(f"SELECT * FROM {table}")
            for value in record
        )


class PlaintextBackend:
    priority = 1


def test_credential_adapter_rejects_non_windows_and_plaintext_backends() -> None:
    with pytest.raises(AutoDLError, match="Windows Credential Manager"):
        WindowsCredentialStore(platform_name="posix", backend=PlaintextBackend()).put("id", "x")
    with pytest.raises(AutoDLError, match="非 Windows Credential Manager"):
        WindowsCredentialStore(platform_name="nt", backend=PlaintextBackend()).put("id", "x")


def test_credential_adapter_reports_only_validated_backend_identity() -> None:
    backend_type = type(
        "WinVaultKeyring",
        (),
        {"__module__": "keyring.backends.Windows", "priority": 1},
    )
    store = WindowsCredentialStore(platform_name="nt", backend=backend_type())

    assert store.backend_identity() == "keyring.backends.Windows.WinVaultKeyring"


@pytest.mark.skipif(__import__("os").name != "nt", reason="real Windows Credential Manager test")
def test_real_windows_credential_manager_round_trip() -> None:
    store = WindowsCredentialStore()
    profile_id = f"autodl-{uuid.uuid4().hex}"
    secret = f"credential-smoke-{uuid.uuid4().hex}"
    reference = store.put(profile_id, secret)
    try:
        assert reference.startswith("wincred:autodl/")
        assert store.get(reference) == secret
    finally:
        store.delete(reference)
