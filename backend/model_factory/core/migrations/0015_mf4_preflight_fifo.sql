-- Extend the parent task phase CHECK without rebuilding the table. Rebuilding this
-- heavily referenced parent would require recreating every dependent trigger/table.
PRAGMA writable_schema = ON;
UPDATE sqlite_schema
SET sql = replace(
    sql,
    '''bootstrap_toolchain'', ''mf0_base_inference'',',
    '''host_preflight'', ''training_preflight'',
        ''bootstrap_toolchain'', ''mf0_base_inference'','
)
WHERE type = 'table'
  AND name = 'autodl_remote_task'
  AND instr(sql, '''host_preflight''') = 0
  AND instr(sql, '''bootstrap_toolchain'', ''mf0_base_inference'',') > 0;
PRAGMA schema_version = 10015;
PRAGMA writable_schema = RESET;

ALTER TABLE autodl_preflight_attempt ADD COLUMN remote_task_id TEXT
    REFERENCES autodl_remote_task(id);

-- Historical databases already contain preflight attempts from 0002. Give
-- each one a durable FIFO parent before the NOT NULL-by-trigger contract is
-- installed. The legacy request/run/receipt authority remains unchanged.
INSERT INTO autodl_remote_task(
    id, profile_id, phase, attempt_no, request_id, run_id, input_fingerprint,
    state, queue_seq, runner_sha256, toolchain_lock_sha256, remote_relpath,
    phase_receipt_relpath, phase_receipt_sha256, error_code,
    created_at, started_at, finished_at
)
SELECT
    'legacy-preflight-' || lower(hex(randomblob(16))),
    attempt.profile_id,
    attempt.phase || '_preflight',
    attempt.attempt_no,
    'legacy-preflight-request-' || attempt.id,
    'legacy-preflight-run-' || attempt.id,
    attempt.input_fingerprint,
    CASE attempt.state
        WHEN 'staging' THEN 'failed'
        WHEN 'running' THEN 'failed'
        ELSE attempt.state
    END,
    (
        SELECT count(*)
        FROM autodl_remote_task AS preceding
        WHERE preceding.profile_id = attempt.profile_id
    ) + row_number() OVER (
        PARTITION BY attempt.profile_id
        ORDER BY attempt.created_at, attempt.id
    ),
    attempt.runner_sha256,
    attempt.toolchain_lock_sha256,
    'legacy-preflights/' || attempt.id,
    attempt.receipt_relpath,
    attempt.receipt_sha256,
    CASE
        WHEN attempt.state IN ('staging', 'running') THEN 'preflight_interrupted'
        ELSE attempt.error_code
    END,
    attempt.created_at,
    attempt.started_at,
    CASE
        WHEN attempt.state IN ('staging', 'running', 'succeeded', 'failed')
            THEN COALESCE(attempt.finished_at, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        ELSE attempt.finished_at
    END
FROM autodl_preflight_attempt AS attempt
ORDER BY attempt.profile_id, attempt.created_at, attempt.id;

UPDATE autodl_preflight_attempt
SET remote_task_id = (
        SELECT task.id
        FROM autodl_remote_task AS task
        WHERE task.request_id = 'legacy-preflight-request-' || autodl_preflight_attempt.id
    ),
    state = CASE state
        WHEN 'staging' THEN 'failed'
        WHEN 'running' THEN 'failed'
        ELSE state
    END,
    error_code = CASE
        WHEN state IN ('staging', 'running') THEN 'preflight_interrupted'
        ELSE error_code
    END,
    finished_at = CASE
        WHEN state IN ('staging', 'running') THEN strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        ELSE finished_at
    END;

CREATE UNIQUE INDEX uq_autodl_preflight_remote_task
ON autodl_preflight_attempt(remote_task_id) WHERE remote_task_id IS NOT NULL;

CREATE TRIGGER autodl_preflight_remote_task_required_insert
BEFORE INSERT ON autodl_preflight_attempt
WHEN NEW.remote_task_id IS NULL
BEGIN SELECT RAISE(ABORT, 'autodl_preflight_remote_task_required'); END;

CREATE TRIGGER autodl_preflight_remote_task_immutable
BEFORE UPDATE OF remote_task_id ON autodl_preflight_attempt
WHEN NEW.remote_task_id IS NULL OR NEW.remote_task_id != OLD.remote_task_id
BEGIN SELECT RAISE(ABORT, 'autodl_preflight_remote_task_immutable'); END;
