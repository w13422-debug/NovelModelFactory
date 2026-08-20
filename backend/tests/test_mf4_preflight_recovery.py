from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from model_factory.autodl.preflight import (
    RemotePreflightResult,
    create_attempt,
    get_attempt,
    persist_remote_result,
    recover_interrupted_preflight_attempt,
    transition_attempt,
)
from model_factory.autodl.profiles import AutoDLError, create_profile
from model_factory.autodl.remote_tasks import (
    claim_preflight_remote_task,
    remote_task_queue_status,
)
from model_factory.core.database import connect_database, migrate
from model_factory.server.app import create_app


MIGRATIONS = Path(__file__).parents[1] / "model_factory" / "core" / "migrations"


def _profile(connection: sqlite3.Connection, name: str) -> str:
    return create_profile(
        connection,
        name=name,
        host=f"{name.lower().replace(' ', '-')}.example.test",
        port=22,
        username="autodl",
        auth_kind="password",
        credential_ref=f"credential:{name}",
        identity_file=None,
    ).id


def _through_0013(tmp_path: Path) -> Path:
    migrations = tmp_path / "through-0013"
    migrations.mkdir()
    for source in MIGRATIONS.glob("*.sql"):
        if source.name < "0014_mf4_autodl_fifo.sql":
            shutil.copy2(source, migrations / source.name)
    return migrations


def test_upgrade_from_0013_backfills_historical_preflight_remote_tasks(tmp_path: Path) -> None:
    connection = connect_database(tmp_path / "upgrade.sqlite3")
    migrate(connection, _through_0013(tmp_path))
    profile_id = _profile(connection, "Preflight upgrade")
    rows = (
        ("legacy-pass", "host", "succeeded", "2026-08-13T00:00:00Z", "2026-08-13T00:01:00Z"),
        ("legacy-running", "training", "running", "2026-08-13T00:02:00Z", None),
    )
    for attempt_id, phase, state, created_at, finished_at in rows:
        connection.execute(
            """
            INSERT INTO autodl_preflight_attempt(
                id,profile_id,phase,attempt_no,request_id,run_id,input_fingerprint,state,
                runner_sha256,toolchain_lock_sha256,remote_relpath,created_at,started_at,finished_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                attempt_id, profile_id, phase, 1, f"{attempt_id}-request",
                f"{attempt_id}-run", "a" * 64, state, "b" * 64, "c" * 64,
                f"preflights/{attempt_id}", created_at, created_at, finished_at,
            ),
        )
    connection.commit()

    assert migrate(connection, MIGRATIONS) == len(
        [source for source in MIGRATIONS.glob("*.sql") if source.name >= "0014_"]
    )
    upgraded = connection.execute(
        """
        SELECT attempt.id,attempt.state,attempt.error_code,attempt.remote_task_id,
               task.phase,task.state AS task_state,task.queue_seq
        FROM autodl_preflight_attempt AS attempt
        JOIN autodl_remote_task AS task ON task.id=attempt.remote_task_id
        ORDER BY task.queue_seq
        """
    ).fetchall()
    assert [row["id"] for row in upgraded] == ["legacy-pass", "legacy-running"]
    assert upgraded[0]["state"] == upgraded[0]["task_state"] == "succeeded"
    assert upgraded[1]["state"] == upgraded[1]["task_state"] == "failed"
    assert upgraded[1]["error_code"] == "preflight_interrupted"
    assert [row["queue_seq"] for row in upgraded] == [1, 2]
    assert all(row["remote_task_id"] for row in upgraded)


def test_preflight_claim_is_atomic_and_only_fifo_head_can_win() -> None:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    migrate(connection, MIGRATIONS)
    profile_id = _profile(connection, "Preflight claim")
    first, _ = create_attempt(
        connection, profile_id=profile_id, phase="host", request_id="claim-first"
    )
    second, _ = create_attempt(
        connection, profile_id=profile_id, phase="host", request_id="claim-second"
    )

    with pytest.raises(AutoDLError) as blocked:
        claim_preflight_remote_task(connection, second.remote_task_id)
    assert getattr(blocked.value, "code", None) == "remote_task_not_queue_head"
    claim_preflight_remote_task(connection, first.remote_task_id)
    assert get_attempt(connection, first.id).state == "staging"
    assert remote_task_queue_status(connection, second.remote_task_id)["claimable"] is False


def test_attempt_and_parent_terminal_settlement_is_one_transaction(tmp_path: Path) -> None:
    connection = connect_database(tmp_path / "atomic-settlement.sqlite3")
    migrate(connection, MIGRATIONS)
    profile_id = _profile(connection, "Atomic settlement")
    attempt, _ = create_attempt(
        connection, profile_id=profile_id, phase="host", request_id="atomic-settlement"
    )
    claim_preflight_remote_task(connection, attempt.remote_task_id)
    attempt = transition_attempt(
        connection, attempt.id, expected_state="staging", state="running"
    )
    connection.execute(
        """
        CREATE TRIGGER fail_success_parent_update
        BEFORE UPDATE OF state ON autodl_remote_task
        WHEN OLD.id = '%s' AND NEW.state = 'succeeded'
        BEGIN SELECT RAISE(ABORT, 'fixture_parent_failure'); END
        """ % attempt.remote_task_id
    )
    connection.commit()
    result = RemotePreflightResult(
        marker="",
        state="succeeded",
        exit_code=0,
        error_code=None,
        receipt_bytes=None,
        stdout=b"ok",
        stderr=b"",
    )
    with pytest.raises(sqlite3.IntegrityError, match="fixture_parent_failure"):
        persist_remote_result(
            connection=connection,
            data_home=tmp_path,
            attempt=attempt,
            result=result,
        )
    # The attempted success was rolled back for both rows.  The API cleanup
    # path can now close the synchronous execution without leaking the slot.
    assert get_attempt(connection, attempt.id).state == "running"
    assert recover_interrupted_preflight_attempt(connection, attempt.id) is True
    final = get_attempt(connection, attempt.id)
    parent = connection.execute(
        "SELECT state,error_code FROM autodl_remote_task WHERE id=?",
        (attempt.remote_task_id,),
    ).fetchone()
    assert final.state == parent["state"] == "failed"
    assert final.error_code == parent["error_code"] == "preflight_interrupted"


def test_live_same_process_claim_is_not_failed_by_repeated_request_replay() -> None:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    migrate(connection, MIGRATIONS)
    profile_id = _profile(connection, "Preflight recovery")
    stale, _ = create_attempt(
        connection, profile_id=profile_id, phase="host", request_id="recovery-stale"
    )
    queued, _ = create_attempt(
        connection, profile_id=profile_id, phase="host", request_id="recovery-next"
    )
    claim_preflight_remote_task(connection, stale.remote_task_id)
    connection.execute(
        "UPDATE autodl_preflight_attempt SET state='running' WHERE id=?", (stale.id,)
    )
    connection.commit()
    for _ in range(2):
        replay, created = create_attempt(
            connection, profile_id=profile_id, phase="host", request_id="recovery-stale"
        )
        assert created is False
        assert replay.id == stale.id
        assert replay.state == "running"
    assert remote_task_queue_status(connection, queued.remote_task_id)["claimable"] is False


@pytest.mark.parametrize("stale_state", ["staging", "running"])
def test_stale_preflight_from_prior_process_recovers_on_same_request_replay(
    stale_state: str,
) -> None:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    migrate(connection, MIGRATIONS)
    profile_id = _profile(connection, f"Replay {stale_state}")
    stale, _ = create_attempt(
        connection,
        profile_id=profile_id,
        phase="host",
        request_id=f"replay-{stale_state}",
    )
    connection.execute(
        "UPDATE autodl_preflight_attempt SET state=?,started_at=? WHERE id=?",
        (stale_state, "2026-08-13T00:00:00Z", stale.id),
    )
    connection.commit()

    replay, created = create_attempt(
        connection,
        profile_id=profile_id,
        phase="host",
        request_id=f"replay-{stale_state}",
    )
    assert created is False
    assert replay.id == stale.id
    assert replay.state == "failed"
    assert replay.error_code == "preflight_interrupted"
    task = connection.execute(
        "SELECT state,error_code FROM autodl_remote_task WHERE id=?",
        (stale.remote_task_id,),
    ).fetchone()
    assert task["state"] == "failed"
    assert task["error_code"] == "preflight_interrupted"


def test_app_startup_recovers_stale_preflights_and_releases_fifo(tmp_path: Path) -> None:
    database_path = tmp_path / "database" / "model-factory.sqlite3"
    connection = connect_database(database_path)
    migrate(connection, MIGRATIONS)
    profile_id = _profile(connection, "Startup recovery")
    stale_attempts = []
    for state in ("staging", "running"):
        stale, _ = create_attempt(
            connection,
            profile_id=profile_id,
            phase="host",
            request_id=f"startup-recovery-{state}",
        )
        connection.execute(
            "UPDATE autodl_preflight_attempt SET state=?,started_at=? WHERE id=?",
            (state, "2026-08-13T00:00:00Z", stale.id),
        )
        connection.commit()
        stale_attempts.append(stale)
    queued, _ = create_attempt(
        connection,
        profile_id=profile_id,
        phase="host",
        request_id="startup-recovery-queued",
    )
    connection.commit()
    connection.close()

    with TestClient(create_app(data_dir=tmp_path)) as client:
        inspector = connect_database(database_path)
        for stale in stale_attempts:
            fetched = client.get(f"/api/v1/autodl/preflights/{stale.id}")
            assert fetched.status_code == 200
            recovered = fetched.json()["data"]
            parent = inspector.execute(
                "SELECT state,error_code FROM autodl_remote_task WHERE id=?",
                (stale.remote_task_id,),
            ).fetchone()
            assert recovered["state"] == parent["state"] == "failed"
            assert recovered["error_code"] == parent["error_code"] == (
                "preflight_interrupted"
            )
        queue = remote_task_queue_status(inspector, queued.remote_task_id)
        inspector.close()
        assert queue["claimable"] is True
        assert queue["active_task_id"] is None
