DROP INDEX uq_autodl_remote_task_profile_active;
DROP TRIGGER autodl_remote_task_terminal_immutable;

ALTER TABLE autodl_remote_task RENAME TO autodl_remote_task_v0003;

CREATE TABLE autodl_remote_task (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES remote_instance_profile(id),
    phase TEXT NOT NULL CHECK(phase IN ('bootstrap_toolchain', 'mf0_base_inference')),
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

INSERT INTO autodl_remote_task(
    id, profile_id, phase, attempt_no, request_id, run_id, input_fingerprint,
    state, runner_sha256, toolchain_lock_sha256, remote_relpath,
    submission_receipt_relpath, submission_receipt_sha256,
    phase_receipt_relpath, phase_receipt_sha256, error_code,
    created_at, started_at, finished_at
)
SELECT
    id, profile_id, phase, attempt_no, request_id, run_id, input_fingerprint,
    state, runner_sha256, toolchain_lock_sha256, remote_relpath,
    submission_receipt_relpath, submission_receipt_sha256,
    phase_receipt_relpath, phase_receipt_sha256, error_code,
    created_at, started_at, finished_at
FROM autodl_remote_task_v0003;

DROP TABLE autodl_remote_task_v0003;

CREATE INDEX idx_autodl_remote_task_profile_created
ON autodl_remote_task(profile_id, created_at DESC);

CREATE UNIQUE INDEX uq_autodl_remote_task_profile_active
ON autodl_remote_task(profile_id)
WHERE state IN ('queued', 'submitting', 'running', 'remote_unknown');

CREATE TRIGGER autodl_remote_task_terminal_immutable
BEFORE UPDATE ON autodl_remote_task
WHEN OLD.state IN ('succeeded', 'failed')
BEGIN
    SELECT RAISE(ABORT, 'autodl_remote_task_terminal');
END;

CREATE TABLE mf0_base_inference_pair (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES remote_instance_profile(id),
    selection_generation_id TEXT NOT NULL,
    selection_manifest_sha256 TEXT NOT NULL CHECK(length(selection_manifest_sha256) = 64),
    selection_root_sha256 TEXT NOT NULL CHECK(length(selection_root_sha256) = 64),
    gold_generation_id TEXT NOT NULL REFERENCES mf0_selection_gold_generation(id),
    gold_manifest_sha256 TEXT NOT NULL CHECK(length(gold_manifest_sha256) = 64),
    gold_root_sha256 TEXT NOT NULL CHECK(length(gold_root_sha256) = 64),
    model_lock_sha256 TEXT NOT NULL CHECK(length(model_lock_sha256) = 64),
    selection_gate_sha256 TEXT NOT NULL CHECK(length(selection_gate_sha256) = 64),
    response_schema_sha256 TEXT NOT NULL CHECK(length(response_schema_sha256) = 64),
    prompt_sha256 TEXT NOT NULL CHECK(length(prompt_sha256) = 64),
    toolchain_lock_sha256 TEXT NOT NULL CHECK(length(toolchain_lock_sha256) = 64),
    bootstrap_task_id TEXT NOT NULL REFERENCES autodl_remote_task(id),
    runtime_manifest_relpath TEXT NOT NULL UNIQUE,
    runtime_manifest_sha256 TEXT NOT NULL CHECK(length(runtime_manifest_sha256) = 64),
    chunk_count INTEGER NOT NULL CHECK(chunk_count BETWEEN 150 AND 300),
    confirmation TEXT NOT NULL CHECK(confirmation = 'run-real-base-model-selection'),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(id, profile_id),
    UNIQUE(selection_generation_id, gold_generation_id)
);

CREATE INDEX idx_mf0_base_inference_pair_created
ON mf0_base_inference_pair(created_at DESC, id DESC);

CREATE TABLE mf0_base_inference_run (
    id TEXT PRIMARY KEY,
    pair_id TEXT NOT NULL REFERENCES mf0_base_inference_pair(id),
    candidate_id TEXT NOT NULL CHECK(candidate_id IN (
        'qwen25-7b-instruct', 'qwen3-8b-nonthinking'
    )),
    repository TEXT NOT NULL,
    revision TEXT NOT NULL CHECK(length(revision) = 40),
    thinking TEXT NOT NULL CHECK(thinking IN ('not_applicable', 'disabled')),
    chat_template_kwargs_json TEXT NOT NULL,
    bundle_relpath TEXT NOT NULL,
    bundle_sha256 TEXT NOT NULL CHECK(length(bundle_sha256) = 64),
    bundle_root_sha256 TEXT NOT NULL CHECK(length(bundle_root_sha256) = 64),
    output_bundle_relpath TEXT,
    output_bundle_sha256 TEXT,
    output_manifest_relpath TEXT,
    output_manifest_sha256 TEXT,
    output_root_sha256 TEXT,
    completed_chunks INTEGER NOT NULL DEFAULT 0 CHECK(completed_chunks >= 0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(pair_id, candidate_id),
    CHECK(
        (output_bundle_relpath IS NULL AND output_bundle_sha256 IS NULL
         AND output_manifest_relpath IS NULL AND output_manifest_sha256 IS NULL
         AND output_root_sha256 IS NULL)
        OR
        (output_bundle_relpath IS NOT NULL AND output_bundle_sha256 IS NOT NULL
         AND output_manifest_relpath IS NOT NULL AND output_manifest_sha256 IS NOT NULL
         AND output_root_sha256 IS NOT NULL)
    )
);

CREATE TABLE mf0_base_inference_attempt (
    run_id TEXT NOT NULL REFERENCES mf0_base_inference_run(id),
    remote_task_id TEXT NOT NULL UNIQUE REFERENCES autodl_remote_task(id),
    attempt_no INTEGER NOT NULL CHECK(attempt_no >= 1),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY(run_id, attempt_no)
);

CREATE TRIGGER mf0_base_inference_run_output_immutable
BEFORE UPDATE OF output_bundle_relpath, output_bundle_sha256,
                 output_manifest_relpath, output_manifest_sha256, output_root_sha256
ON mf0_base_inference_run
WHEN OLD.output_manifest_sha256 IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'mf0_base_inference_output_immutable');
END;
