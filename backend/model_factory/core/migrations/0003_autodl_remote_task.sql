CREATE TABLE autodl_remote_task (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES remote_instance_profile(id),
    phase TEXT NOT NULL CHECK(phase = 'bootstrap_toolchain'),
    attempt_no INTEGER NOT NULL DEFAULT 1 CHECK(attempt_no >= 1),
    request_id TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL UNIQUE,
    input_fingerprint TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN (
        'queued', 'submitting', 'running', 'succeeded', 'failed', 'remote_unknown'
    )),
    runner_sha256 TEXT NOT NULL CHECK(length(runner_sha256) = 64),
    toolchain_lock_sha256 TEXT NOT NULL CHECK(length(toolchain_lock_sha256) = 64),
    remote_relpath TEXT NOT NULL UNIQUE,
    submission_receipt_relpath TEXT,
    submission_receipt_sha256 TEXT,
    phase_receipt_relpath TEXT,
    phase_receipt_sha256 TEXT,
    error_code TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    started_at TEXT,
    finished_at TEXT,
    CHECK(
        (submission_receipt_relpath IS NULL AND submission_receipt_sha256 IS NULL)
        OR
        (submission_receipt_relpath IS NOT NULL AND submission_receipt_sha256 IS NOT NULL)
    ),
    CHECK(
        (phase_receipt_relpath IS NULL AND phase_receipt_sha256 IS NULL)
        OR
        (phase_receipt_relpath IS NOT NULL AND phase_receipt_sha256 IS NOT NULL)
    ),
    CHECK(
        (state IN ('succeeded', 'failed') AND finished_at IS NOT NULL)
        OR state NOT IN ('succeeded', 'failed')
    )
);

CREATE INDEX idx_autodl_remote_task_profile_created
ON autodl_remote_task(profile_id, created_at DESC);

CREATE TRIGGER autodl_remote_task_terminal_immutable
BEFORE UPDATE ON autodl_remote_task
WHEN OLD.state IN ('succeeded', 'failed')
BEGIN
    SELECT RAISE(ABORT, 'autodl_remote_task_terminal');
END;
