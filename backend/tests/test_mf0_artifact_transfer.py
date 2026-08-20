from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from model_factory.autodl.profiles import AutoDLError, RemoteProfile
from model_factory.autodl.ssh import HostKeyProbe, REMOTE_ROOT
from model_factory.core.database import migrate
from model_factory.mf0.training_runtime_service import (
    download_artifact,
    recover_stale_artifact_transfers,
    transfer_summary,
)
from model_factory.server.app import create_app
from tests.fakes_autodl import FakeCredentialStore, FakeSshBackend


EXPERIMENT_ID = "experiment-download"
ARTIFACT_ID = "artifact-download"
REMOTE_RELPATH = "experiments/experiment-download/outputs/gguf/merged-q4-k-m.gguf"


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    migrations = Path(__file__).resolve().parents[1] / "model_factory" / "core" / "migrations"
    migrate(connection, migrations)
    return connection


def _profile() -> RemoteProfile:
    return RemoteProfile(
        id="profile-download",
        name="Download Profile",
        host="autodl.example",
        port=22,
        username="root",
        auth_kind="password",
        credential_ref="fake:profile-download",
        identity_file=None,
        known_hosts_relpath="ssh/download-known-hosts",
        hostkey_algorithm="ssh-rsa",
        hostkey_sha256="SHA256:fixture",
        hostkey_confirmed_at="2026-08-12T00:00:00Z",
        instance_marker="a" * 32,
        enabled=True,
        revision=0,
        created_at="2026-08-12T00:00:00Z",
        updated_at="2026-08-12T00:00:00Z",
    )


def _seed(
    connection: sqlite3.Connection, content: bytes, *, experiment_state: str = "remote_succeeded"
) -> None:
    digest = _sha256(content)
    connection.execute("PRAGMA foreign_keys = OFF")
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
        ) VALUES (
            ?, 'dataset', ?, 'spec', 'qwen25-7b-instruct', 'Qwen/Qwen2.5-7B-Instruct',
            ?, 'study', 'pair', ?, ?, ?, 'preflight', 'bootstrap', ?,
            'freeze-training-experiment', 'spec.json', ?, 'train.yaml', ?, 'command.txt', ?,
            'manifest.json', ?, ?, '2026-08-12T00:00:00Z'
        )
        """,
        (
            EXPERIMENT_ID,
            _profile().id,
            "a" * 40,
            "b" * 64,
            "c" * 64,
            "d" * 64,
            experiment_state,
            "e" * 64,
            "f" * 64,
            "1" * 64,
            "2" * 64,
            "3" * 64,
        ),
    )
    connection.execute(
        """
        INSERT INTO mf0_training_artifact(
            id, experiment_id, kind, format, quantization, role, remote_relpath,
            artifact_sha256, size, generation_no, state
        ) VALUES (?, ?, 'gguf_q4_k_m', 'gguf', 'Q4_K_M', 'merged', ?, ?, ?, 1,
                  'remote_frozen')
        """,
        (ARTIFACT_ID, EXPERIMENT_ID, REMOTE_RELPATH, digest, len(content)),
    )
    connection.commit()
    connection.execute("PRAGMA foreign_keys = ON")


class DownloadSession:
    def __init__(self, content: bytes, marker: str, *, fail_at: int | None = None) -> None:
        self.content = content
        self.marker = marker
        self.fail_at = fail_at
        self.closed = False
        self.ranges: list[tuple[int, int]] = []

    def exists(self, path: str, *, after_launch: bool = False) -> bool:
        del after_launch
        return path.endswith("instance.json")

    def read_bytes(self, path: str) -> bytes:
        assert path.endswith("instance.json")
        return (
            '{"created_at":"2026-08-12T00:00:00Z","marker":"'
            + self.marker
            + '","schema":"model-factory-autodl-instance/v1"}\n'
        ).encode()

    def stat_size(self, path: str) -> int:
        assert path == f"{REMOTE_ROOT}/{REMOTE_RELPATH}"
        return len(self.content)

    def read_range(self, path: str, offset: int, length: int) -> bytes:
        assert path == f"{REMOTE_ROOT}/{REMOTE_RELPATH}"
        self.ranges.append((offset, length))
        if self.fail_at is not None and offset >= self.fail_at:
            raise AutoDLError("remote_unknown", "fixture download interrupted")
        return self.content[offset : offset + length]

    def close(self) -> None:
        self.closed = True


class DownloadBackend:
    def __init__(self, session: DownloadSession) -> None:
        self.session = session
        self.connect_calls = 0

    def connect(self, *_args, **_kwargs) -> DownloadSession:
        self.connect_calls += 1
        return self.session


def test_transfer_failure_persists_offset_and_next_attempt_resumes(tmp_path: Path) -> None:
    content = bytes(range(251)) * 5
    connection = _connection()
    _seed(connection, content)
    profile = _profile()
    failed_session = DownloadSession(content, profile.instance_marker or "", fail_at=512)

    with pytest.raises(AutoDLError, match="fixture download interrupted"):
        download_artifact(
            connection=connection,
            data_home=tmp_path,
            backend=DownloadBackend(failed_session),
            profile=profile,
            secret="secret",
            known_hosts_path=tmp_path / "known-hosts",
            experiment_id=EXPERIMENT_ID,
            artifact_id=ARTIFACT_ID,
            chunk_size=256,
        )

    first = transfer_summary(connection, EXPERIMENT_ID)[0]
    assert first["state"] == "failed"
    assert first["attempt_no"] == 1
    assert first["offset"] == 512
    assert first["error_code"] == "remote_unknown"
    assert connection.execute(
        "SELECT state FROM mf0_training_experiment WHERE id = ?", (EXPERIMENT_ID,)
    ).fetchone()[0] == "download_failed"
    partial = tmp_path.joinpath(*Path(first["partial_relpath"]).parts)
    assert partial.stat().st_size == 512

    resumed_session = DownloadSession(content, profile.instance_marker or "")
    completed = download_artifact(
        connection=connection,
        data_home=tmp_path,
        backend=DownloadBackend(resumed_session),
        profile=profile,
        secret="secret",
        known_hosts_path=tmp_path / "known-hosts",
        experiment_id=EXPERIMENT_ID,
        artifact_id=ARTIFACT_ID,
        chunk_size=256,
    )

    assert completed["state"] == "succeeded"
    assert completed["attempt_no"] == 2
    assert completed["offset"] == len(content)
    assert resumed_session.ranges[0] == (512, 256)
    transfers = transfer_summary(connection, EXPERIMENT_ID)
    assert [row["state"] for row in transfers] == ["failed", "succeeded"]
    artifact = connection.execute(
        "SELECT * FROM mf0_training_artifact WHERE id = ?", (ARTIFACT_ID,)
    ).fetchone()
    assert artifact["state"] == "local_verified"
    local = tmp_path.joinpath(*Path(artifact["local_relpath"]).parts)
    assert local.read_bytes() == content
    # Download hash verification is not the Windows llama-cli smoke gate.
    assert connection.execute(
        "SELECT state FROM mf0_training_experiment WHERE id = ?", (EXPERIMENT_ID,)
    ).fetchone()[0] == "downloading"


def test_transfer_hash_failure_never_marks_artifact_local_verified(tmp_path: Path) -> None:
    expected = b"expected-artifact"
    remote = b"tampered-artifac!"
    assert len(remote) == len(expected)
    connection = _connection()
    _seed(connection, expected)
    profile = _profile()

    with pytest.raises(AutoDLError) as captured:
        download_artifact(
            connection=connection,
            data_home=tmp_path,
            backend=DownloadBackend(DownloadSession(remote, profile.instance_marker or "")),
            profile=profile,
            secret=None,
            known_hosts_path=tmp_path / "known-hosts",
            experiment_id=EXPERIMENT_ID,
            artifact_id=ARTIFACT_ID,
            chunk_size=4,
        )
    assert captured.value.code == "artifact_download_hash_mismatch"
    assert transfer_summary(connection, EXPERIMENT_ID)[0]["state"] == "failed"
    assert connection.execute(
        "SELECT state FROM mf0_training_artifact WHERE id = ?", (ARTIFACT_ID,)
    ).fetchone()[0] == "remote_frozen"


def test_succeeded_transfer_revalidates_and_repairs_missing_local_artifact(
    tmp_path: Path,
) -> None:
    content = b"repairable-gguf-content"
    connection = _connection()
    _seed(connection, content)
    profile = _profile()
    first = download_artifact(
        connection=connection,
        data_home=tmp_path,
        backend=DownloadBackend(DownloadSession(content, profile.instance_marker or "")),
        profile=profile,
        secret=None,
        known_hosts_path=tmp_path / "known-hosts",
        experiment_id=EXPERIMENT_ID,
        artifact_id=ARTIFACT_ID,
        chunk_size=5,
    )
    artifact = connection.execute(
        "SELECT * FROM mf0_training_artifact WHERE id = ?", (ARTIFACT_ID,)
    ).fetchone()
    local = tmp_path.joinpath(*Path(artifact["local_relpath"]).parts)
    local.unlink()

    repaired = download_artifact(
        connection=connection,
        data_home=tmp_path,
        backend=DownloadBackend(DownloadSession(content, profile.instance_marker or "")),
        profile=profile,
        secret=None,
        known_hosts_path=tmp_path / "known-hosts",
        experiment_id=EXPERIMENT_ID,
        artifact_id=ARTIFACT_ID,
        chunk_size=5,
    )
    assert first["attempt_no"] == 1
    assert repaired["attempt_no"] == 2
    assert local.read_bytes() == content
    assert [row["state"] for row in transfer_summary(connection, EXPERIMENT_ID)] == [
        "succeeded",
        "succeeded",
    ]


def test_startup_recovery_preserves_stale_running_partial_for_resume(tmp_path: Path) -> None:
    content = b"0123456789" * 20
    connection = _connection()
    _seed(connection, content, experiment_state="downloading")
    partial_relpath = "workspace/mf0/training-artifacts/experiment-download/stale.gguf.partial"
    partial = tmp_path.joinpath(*Path(partial_relpath).parts)
    partial.parent.mkdir(parents=True)
    partial.write_bytes(content[:73])
    connection.execute(
        """
        INSERT INTO mf0_artifact_transfer(
            id, artifact_id, direction, attempt_no, partial_relpath, offset,
            expected_sha256, state, started_at
        ) VALUES ('stale-transfer', ?, 'download', 1, ?, 12, ?, 'running', 'now')
        """,
        (ARTIFACT_ID, partial_relpath, _sha256(content)),
    )
    connection.commit()

    assert recover_stale_artifact_transfers(connection, tmp_path) == 1
    transfer = connection.execute(
        "SELECT * FROM mf0_artifact_transfer WHERE id = 'stale-transfer'"
    ).fetchone()
    assert transfer["state"] == "failed"
    assert transfer["offset"] == 73
    assert transfer["error_code"] == "local_process_interrupted"
    assert partial.read_bytes() == content[:73]
    assert connection.execute(
        "SELECT state FROM mf0_training_experiment WHERE id = ?", (EXPERIMENT_ID,)
    ).fetchone()[0] == "download_failed"


def test_download_api_reports_transfer_and_artifact_without_claiming_experiment_verified(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    content = b"gguf-model-content"
    credentials = FakeCredentialStore()
    ssh = FakeSshBackend()
    app = create_app(data_dir=home, credential_store=credentials, ssh_backend=ssh)
    with TestClient(app) as client:
        profile = replace(
            _profile(),
            hostkey_algorithm=HostKeyProbe.from_key(ssh.key).algorithm,
            hostkey_sha256=HostKeyProbe.from_key(ssh.key).fingerprint,
        )

        def prepare() -> None:
            _seed(app.state.database, content)
            app.state.database.execute(
                """
                INSERT INTO remote_instance_profile(
                    id, name, host, port, username, auth_kind, credential_ref,
                    known_hosts_relpath, hostkey_algorithm, hostkey_sha256,
                    hostkey_confirmed_at, instance_marker, enabled
                ) VALUES (?, ?, ?, ?, ?, 'password', ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    profile.id,
                    profile.name,
                    profile.host,
                    profile.port,
                    profile.username,
                    profile.credential_ref,
                    profile.known_hosts_relpath,
                    profile.hostkey_algorithm,
                    profile.hostkey_sha256,
                    profile.hostkey_confirmed_at,
                    profile.instance_marker,
                ),
            )
            app.state.database.commit()

        assert client.portal is not None
        client.portal.call(prepare)
        credentials.secrets[profile.credential_ref or ""] = "secret"
        known_hosts = home / profile.known_hosts_relpath
        known_hosts.parent.mkdir(parents=True, exist_ok=True)
        from model_factory.autodl.ssh import write_confirmed_host_key

        write_confirmed_host_key(known_hosts, profile, HostKeyProbe.from_key(ssh.key))
        marker_path = f"{REMOTE_ROOT}/instance.json"
        ssh.remote_files[marker_path] = DownloadSession(
            content, profile.instance_marker or ""
        ).read_bytes(marker_path)
        ssh.remote_files[f"{REMOTE_ROOT}/{REMOTE_RELPATH}"] = content
        response = client.post(
            f"/api/v1/mf0/qlora/experiments/{EXPERIMENT_ID}/artifacts/"
            f"{ARTIFACT_ID}/download",
            json={"confirmation": "download-frozen-training-artifact"},
        )
        assert response.status_code == 200, response.text
        downloaded = response.json()["data"]
        assert downloaded["id"] == ARTIFACT_ID
        assert downloaded["state"] == "local_verified"
        assert downloaded["local_relpath"]
        runtime = client.get(
            f"/api/v1/mf0/qlora/experiments/{EXPERIMENT_ID}/runtime"
        )

    payload = runtime.json()["data"]
    assert payload["transfers"][0]["state"] == "succeeded"
    assert payload["artifacts"][0]["state"] == "local_verified"
    with sqlite3.connect(home / "database" / "model-factory.sqlite3") as connection:
        assert connection.execute(
            "SELECT state FROM mf0_training_experiment WHERE id = ?", (EXPERIMENT_ID,)
        ).fetchone()[0] == "downloading"
