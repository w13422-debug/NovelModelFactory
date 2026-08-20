from __future__ import annotations

import shutil
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from model_factory.autodl.profiles import AutoDLError, create_profile
from model_factory.autodl.remote_tasks import (
    claim_remote_task,
    create_bootstrap_task,
    remote_task_queue_status,
    transition_remote_task,
)
from model_factory.core.database import connect_database, migrate


MIGRATIONS = Path(__file__).parents[1] / "model_factory" / "core" / "migrations"


def _database() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    migrate(connection, MIGRATIONS)
    return connection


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


def _terminal(connection: sqlite3.Connection, task_id: str) -> None:
    submitting = claim_remote_task(connection, task_id)
    running = transition_remote_task(
        connection, submitting.id, expected_state="submitting", state="running"
    )
    finished = transition_remote_task(
        connection, running.id, expected_state="running", state="succeeded"
    )
    assert finished.state == "succeeded"


def test_profile_fifo_allows_multiple_queued_and_reports_head_position() -> None:
    connection = _database()
    profile_id = _profile(connection, "FIFO one")

    first, first_created = create_bootstrap_task(
        connection, profile_id=profile_id, request_id="fifo-one-first"
    )
    second, second_created = create_bootstrap_task(
        connection, profile_id=profile_id, request_id="fifo-one-second"
    )
    replay, replay_created = create_bootstrap_task(
        connection, profile_id=profile_id, request_id="fifo-one-first"
    )

    assert (first_created, second_created, replay_created) == (True, True, False)
    assert replay.id == first.id
    assert (first.queue_seq, second.queue_seq) == (1, 2)
    assert [row["state"] for row in connection.execute(
        "SELECT state FROM autodl_remote_task WHERE profile_id=? ORDER BY queue_seq", (profile_id,)
    )] == ["queued", "queued"]
    assert remote_task_queue_status(connection, first.id) == {
        "profile_id": profile_id,
        "queue_seq": 1,
        "queue_position": 1,
        "queue_head_id": first.id,
        "is_queue_head": True,
        "active_task_id": None,
        "claimable": True,
    }
    second_status = remote_task_queue_status(connection, second.id)
    assert second_status["queue_position"] == 2
    assert second_status["queue_head_id"] == first.id
    assert second_status["claimable"] is False
    with pytest.raises(sqlite3.IntegrityError, match="autodl_remote_task_queue_seq_immutable"):
        connection.execute(
            "UPDATE autodl_remote_task SET queue_seq=NULL WHERE id=?", (first.id,)
        )
    connection.rollback()


def test_only_fifo_head_can_claim_and_terminal_releases_next_task() -> None:
    connection = _database()
    profile_id = _profile(connection, "FIFO head")
    first, _ = create_bootstrap_task(connection, profile_id=profile_id, request_id="head-first")
    second, _ = create_bootstrap_task(connection, profile_id=profile_id, request_id="head-second")
    third, _ = create_bootstrap_task(connection, profile_id=profile_id, request_id="head-third")

    with pytest.raises(AutoDLError) as direct_claim:
        claim_remote_task(connection, second.id)
    assert direct_claim.value.code == "remote_task_not_queue_head"
    with pytest.raises(AutoDLError) as transition_claim:
        transition_remote_task(
            connection, second.id, expected_state="queued", state="submitting"
        )
    assert transition_claim.value.code == "remote_task_not_queue_head"
    with pytest.raises(sqlite3.IntegrityError, match="autodl_remote_task_queue_head_required"):
        connection.execute(
            "UPDATE autodl_remote_task SET state='submitting' WHERE id=?", (third.id,)
        )
    connection.rollback()

    _terminal(connection, first.id)
    assert remote_task_queue_status(connection, second.id)["claimable"] is True
    _terminal(connection, second.id)
    assert remote_task_queue_status(connection, third.id)["claimable"] is True


def test_active_singleton_is_per_profile_and_profiles_can_claim_in_parallel() -> None:
    connection = _database()
    left_profile = _profile(connection, "FIFO left")
    right_profile = _profile(connection, "FIFO right")
    left, _ = create_bootstrap_task(connection, profile_id=left_profile, request_id="left-first")
    right, _ = create_bootstrap_task(connection, profile_id=right_profile, request_id="right-first")

    assert claim_remote_task(connection, left.id).state == "submitting"
    assert claim_remote_task(connection, right.id).state == "submitting"
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
        connection.execute(
            """
            INSERT INTO autodl_remote_task(
                id,profile_id,phase,attempt_no,request_id,run_id,input_fingerprint,state,
                queue_seq,runner_sha256,toolchain_lock_sha256,remote_relpath
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "duplicate-active", left_profile, "bootstrap_toolchain", 1,
                "duplicate-active-request", "duplicate-active-run", "a" * 64, "running",
                2, "b" * 64, "c" * 64, "jobs/duplicate-active",
            ),
        )
    connection.rollback()


def test_enqueue_uses_immediate_transaction_for_concurrent_per_profile_sequence(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "fifo.sqlite3"
    setup = connect_database(database_path)
    migrate(setup, MIGRATIONS)
    profile_id = _profile(setup, "FIFO concurrent")
    setup.close()

    barrier = threading.Barrier(2)

    def enqueue(request_id: str) -> int:
        connection = connect_database(database_path)
        try:
            barrier.wait(timeout=5)
            task, created = create_bootstrap_task(
                connection, profile_id=profile_id, request_id=request_id
            )
            assert created is True
            return task.queue_seq
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        sequences = list(executor.map(enqueue, ("concurrent-first", "concurrent-second")))
    assert sorted(sequences) == [1, 2]

    connection = connect_database(database_path)
    try:
        tasks = connection.execute(
            "SELECT queue_seq FROM autodl_remote_task WHERE profile_id=? ORDER BY queue_seq",
            (profile_id,),
        ).fetchall()
        assert [row["queue_seq"] for row in tasks] == [1, 2]
    finally:
        connection.close()


def test_migration_from_0013_backfills_existing_profile_sequences(tmp_path: Path) -> None:
    old_migrations = tmp_path / "old-migrations"
    old_migrations.mkdir()
    for source in MIGRATIONS.glob("*.sql"):
        if source.name < "0014_mf4_autodl_fifo.sql":
            shutil.copy2(source, old_migrations / source.name)
    connection = connect_database(tmp_path / "upgrade.sqlite3")
    migrate(connection, old_migrations)
    profile_id = _profile(connection, "FIFO upgrade")
    connection.execute(
        """
        INSERT INTO autodl_remote_task(
            id,profile_id,phase,attempt_no,request_id,run_id,input_fingerprint,state,
            runner_sha256,toolchain_lock_sha256,remote_relpath,created_at,finished_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "old-terminal", profile_id, "bootstrap_toolchain", 1, "old-terminal-request",
            "old-terminal-run", "a" * 64, "succeeded", "b" * 64, "c" * 64,
            "jobs/old-terminal", "2026-08-13T00:00:00Z", "2026-08-13T00:01:00Z",
        ),
    )
    connection.execute(
        """
        INSERT INTO autodl_remote_task(
            id,profile_id,phase,attempt_no,request_id,run_id,input_fingerprint,state,
            runner_sha256,toolchain_lock_sha256,remote_relpath,created_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "old-queued", profile_id, "bootstrap_toolchain", 1, "old-queued-request",
            "old-queued-run", "d" * 64, "queued", "e" * 64, "f" * 64,
            "jobs/old-queued", "2026-08-13T00:02:00Z",
        ),
    )
    connection.commit()

    assert migrate(connection, MIGRATIONS) == len(
        [source for source in MIGRATIONS.glob("*.sql") if source.name >= "0014_"]
    )
    rows = connection.execute(
        "SELECT id,queue_seq FROM autodl_remote_task WHERE profile_id=? ORDER BY queue_seq",
        (profile_id,),
    ).fetchall()
    assert [(row["id"], row["queue_seq"]) for row in rows] == [
        ("old-terminal", 1),
        ("old-queued", 2),
    ]
    next_task, created = create_bootstrap_task(
        connection, profile_id=profile_id, request_id="post-upgrade-request"
    )
    assert created is True and next_task.queue_seq == 3
