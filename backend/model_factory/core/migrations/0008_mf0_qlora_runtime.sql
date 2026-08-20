DROP INDEX uq_autodl_remote_task_profile_active;
DROP TRIGGER autodl_remote_task_terminal_immutable;
DROP INDEX idx_mf0_base_inference_pair_created;
DROP TRIGGER mf0_base_inference_run_output_immutable;
DROP INDEX uq_mf0_model_selection_primary_chunk;
DROP INDEX idx_mf0_model_selection_study_created;
DROP INDEX idx_mf0_model_selection_blind_item_study;
DROP INDEX idx_mf0_model_selection_blind_decision_item;
DROP TRIGGER mf0_model_selection_blind_item_immutable;
DROP TRIGGER mf0_model_selection_blind_item_no_delete;
DROP TRIGGER mf0_model_selection_blind_item_reviewing_only;
DROP TRIGGER mf0_model_selection_blind_decision_immutable;
DROP TRIGGER mf0_model_selection_blind_decision_no_delete;
DROP TRIGGER mf0_model_selection_blind_decision_reviewing_only;
DROP TRIGGER mf0_model_selection_blind_decision_item_same_study;
DROP TRIGGER mf0_model_selection_study_state_transition;
DROP TRIGGER mf0_model_selection_finalized_immutable;
DROP TRIGGER mf0_model_selection_finalized_no_delete;

PRAGMA defer_foreign_keys = ON;

ALTER TABLE mf0_model_selection_blind_decision RENAME TO mf0_model_selection_blind_decision_v0007;
ALTER TABLE mf0_model_selection_blind_item RENAME TO mf0_model_selection_blind_item_v0007;
ALTER TABLE mf0_model_selection_study RENAME TO mf0_model_selection_study_v0007;
ALTER TABLE mf0_base_inference_attempt RENAME TO mf0_base_inference_attempt_v0006;
ALTER TABLE mf0_base_inference_run RENAME TO mf0_base_inference_run_v0006;
ALTER TABLE mf0_base_inference_pair RENAME TO mf0_base_inference_pair_v0006;
ALTER TABLE autodl_remote_task RENAME TO autodl_remote_task_v0006;

CREATE TABLE autodl_remote_task (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES remote_instance_profile(id),
    phase TEXT NOT NULL CHECK(phase IN (
        'bootstrap_toolchain', 'mf0_base_inference',
        'acquire_base_model', 'prepare_base_gguf',
        'train_qlora', 'merge_lora', 'convert_gguf',
        'quantize_gguf', 'gguf_smoke'
    )),
    attempt_no INTEGER NOT NULL DEFAULT 1 CHECK(attempt_no >= 1),
    request_id TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL UNIQUE,
    input_fingerprint TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN (
        'queued', 'submitting', 'running', 'succeeded', 'failed', 'remote_unknown',
        'resume_available', 'interrupted', 'remote_lost', 'cancelling', 'cancelled'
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
        (state IN ('succeeded', 'failed', 'resume_available', 'interrupted', 'remote_lost', 'cancelled')
         AND finished_at IS NOT NULL)
        OR state NOT IN ('succeeded', 'failed', 'resume_available', 'interrupted', 'remote_lost', 'cancelled')
    )
);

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

CREATE TABLE mf0_model_selection_study (
    id TEXT PRIMARY KEY,
    challenge_slot INTEGER NOT NULL DEFAULT 1 UNIQUE CHECK(challenge_slot = 1),
    pair_id TEXT NOT NULL UNIQUE REFERENCES mf0_base_inference_pair(id),
    state TEXT NOT NULL CHECK(state IN ('reviewing', 'finalizing', 'finalized')),
    gate_policy_sha256 TEXT NOT NULL CHECK(length(gate_policy_sha256) = 64),
    randomization_seed INTEGER NOT NULL,
    primary_count INTEGER NOT NULL CHECK(primary_count >= 100),
    control_count INTEGER NOT NULL CHECK(control_count >= 1),
    score_receipt_relpath TEXT NOT NULL UNIQUE,
    score_receipt_sha256 TEXT NOT NULL CHECK(length(score_receipt_sha256) = 64),
    score_root_sha256 TEXT NOT NULL CHECK(length(score_root_sha256) = 64),
    reviewer_ref TEXT,
    freeze_started_at TEXT,
    blind_receipt_relpath TEXT,
    blind_receipt_sha256 TEXT,
    report_relpath TEXT,
    report_sha256 TEXT,
    report_root_sha256 TEXT,
    selected_candidate_id TEXT CHECK(selected_candidate_id IN (
        'qwen25-7b-instruct', 'qwen3-8b-nonthinking'
    )),
    qwen3_replaces_baseline INTEGER CHECK(qwen3_replaces_baseline IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    finalized_at TEXT,
    CHECK(
        (state = 'reviewing' AND reviewer_ref IS NULL AND freeze_started_at IS NULL
         AND blind_receipt_relpath IS NULL AND blind_receipt_sha256 IS NULL
         AND report_relpath IS NULL AND report_sha256 IS NULL AND report_root_sha256 IS NULL
         AND selected_candidate_id IS NULL AND qwen3_replaces_baseline IS NULL
         AND finalized_at IS NULL)
        OR
        (state = 'finalizing' AND reviewer_ref IS NOT NULL AND freeze_started_at IS NOT NULL
         AND finalized_at IS NULL AND selected_candidate_id IS NULL
         AND qwen3_replaces_baseline IS NULL)
        OR
        (state = 'finalized' AND reviewer_ref IS NOT NULL AND freeze_started_at IS NOT NULL
         AND blind_receipt_relpath IS NOT NULL AND blind_receipt_sha256 IS NOT NULL
         AND report_relpath IS NOT NULL AND report_sha256 IS NOT NULL
         AND report_root_sha256 IS NOT NULL AND selected_candidate_id IS NOT NULL
         AND qwen3_replaces_baseline IS NOT NULL AND finalized_at IS NOT NULL)
    ),
    CHECK(
        (selected_candidate_id IS NULL AND qwen3_replaces_baseline IS NULL)
        OR (selected_candidate_id = 'qwen25-7b-instruct' AND qwen3_replaces_baseline = 0)
        OR (selected_candidate_id = 'qwen3-8b-nonthinking' AND qwen3_replaces_baseline = 1)
    )
);

CREATE TABLE mf0_model_selection_blind_item (
    id TEXT PRIMARY KEY,
    study_id TEXT NOT NULL REFERENCES mf0_model_selection_study(id),
    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
    work_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    is_control INTEGER NOT NULL CHECK(is_control IN (0, 1)),
    control_of_item_id TEXT REFERENCES mf0_model_selection_blind_item(id),
    a_candidate_id TEXT NOT NULL CHECK(a_candidate_id IN (
        'qwen25-7b-instruct', 'qwen3-8b-nonthinking'
    )),
    b_candidate_id TEXT NOT NULL CHECK(b_candidate_id IN (
        'qwen25-7b-instruct', 'qwen3-8b-nonthinking'
    )),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(study_id, ordinal),
    UNIQUE(study_id, id),
    CHECK(a_candidate_id <> b_candidate_id),
    CHECK(
        (is_control = 0 AND control_of_item_id IS NULL)
        OR (is_control = 1 AND control_of_item_id IS NOT NULL)
    )
);

CREATE TABLE mf0_model_selection_blind_decision (
    id TEXT PRIMARY KEY,
    study_id TEXT NOT NULL REFERENCES mf0_model_selection_study(id),
    blind_item_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK(revision >= 1),
    choices_json TEXT NOT NULL,
    reviewer_ref TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(blind_item_id, revision),
    FOREIGN KEY(study_id, blind_item_id)
        REFERENCES mf0_model_selection_blind_item(study_id, id)
);

INSERT INTO autodl_remote_task SELECT * FROM autodl_remote_task_v0006;
INSERT INTO mf0_base_inference_pair SELECT * FROM mf0_base_inference_pair_v0006;
INSERT INTO mf0_base_inference_run SELECT * FROM mf0_base_inference_run_v0006;
INSERT INTO mf0_base_inference_attempt SELECT * FROM mf0_base_inference_attempt_v0006;
INSERT INTO mf0_model_selection_study SELECT * FROM mf0_model_selection_study_v0007;
INSERT INTO mf0_model_selection_blind_item
SELECT * FROM mf0_model_selection_blind_item_v0007 ORDER BY study_id, ordinal;
INSERT INTO mf0_model_selection_blind_decision
SELECT * FROM mf0_model_selection_blind_decision_v0007 ORDER BY study_id, blind_item_id, revision;

DROP TABLE mf0_model_selection_blind_decision_v0007;
DROP TABLE mf0_model_selection_blind_item_v0007;
DROP TABLE mf0_model_selection_study_v0007;
DROP TABLE mf0_base_inference_attempt_v0006;
DROP TABLE mf0_base_inference_run_v0006;
DROP TABLE mf0_base_inference_pair_v0006;
DROP TABLE autodl_remote_task_v0006;

CREATE INDEX idx_autodl_remote_task_profile_created
ON autodl_remote_task(profile_id, created_at DESC);
CREATE UNIQUE INDEX uq_autodl_remote_task_profile_active
ON autodl_remote_task(profile_id)
WHERE state IN ('queued', 'submitting', 'running', 'remote_unknown', 'cancelling');
CREATE TRIGGER autodl_remote_task_terminal_immutable
BEFORE UPDATE ON autodl_remote_task
WHEN OLD.state IN ('succeeded', 'failed', 'resume_available', 'interrupted', 'remote_lost', 'cancelled')
BEGIN
    SELECT RAISE(ABORT, 'autodl_remote_task_terminal');
END;
CREATE TRIGGER autodl_remote_task_terminal_no_delete
BEFORE DELETE ON autodl_remote_task
WHEN OLD.state IN ('succeeded', 'failed', 'resume_available', 'interrupted', 'remote_lost', 'cancelled')
BEGIN
    SELECT RAISE(ABORT, 'autodl_remote_task_terminal');
END;

CREATE INDEX idx_mf0_base_inference_pair_created
ON mf0_base_inference_pair(created_at DESC, id DESC);

CREATE TRIGGER mf0_base_inference_run_output_immutable
BEFORE UPDATE OF output_bundle_relpath, output_bundle_sha256,
                 output_manifest_relpath, output_manifest_sha256, output_root_sha256
ON mf0_base_inference_run
WHEN OLD.output_manifest_sha256 IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'mf0_base_inference_output_immutable');
END;

CREATE UNIQUE INDEX uq_mf0_model_selection_primary_chunk
ON mf0_model_selection_blind_item(study_id, chunk_id)
WHERE is_control = 0;

CREATE INDEX idx_mf0_model_selection_study_created
ON mf0_model_selection_study(created_at DESC, id DESC);

CREATE INDEX idx_mf0_model_selection_blind_item_study
ON mf0_model_selection_blind_item(study_id, ordinal);

CREATE INDEX idx_mf0_model_selection_blind_decision_item
ON mf0_model_selection_blind_decision(blind_item_id, revision DESC);

CREATE TRIGGER mf0_model_selection_blind_item_immutable
BEFORE UPDATE ON mf0_model_selection_blind_item
BEGIN
    SELECT RAISE(ABORT, 'mf0_model_selection_blind_item_immutable');
END;

CREATE TRIGGER mf0_model_selection_blind_item_no_delete
BEFORE DELETE ON mf0_model_selection_blind_item
BEGIN
    SELECT RAISE(ABORT, 'mf0_model_selection_blind_item_immutable');
END;

CREATE TRIGGER mf0_model_selection_blind_item_reviewing_only
BEFORE INSERT ON mf0_model_selection_blind_item
WHEN NOT EXISTS (
    SELECT 1 FROM mf0_model_selection_study
    WHERE id = NEW.study_id AND state = 'reviewing'
)
BEGIN
    SELECT RAISE(ABORT, 'mf0_model_selection_blind_item_frozen');
END;

CREATE TRIGGER mf0_model_selection_blind_decision_immutable
BEFORE UPDATE ON mf0_model_selection_blind_decision
BEGIN
    SELECT RAISE(ABORT, 'mf0_model_selection_blind_decision_immutable');
END;

CREATE TRIGGER mf0_model_selection_blind_decision_no_delete
BEFORE DELETE ON mf0_model_selection_blind_decision
BEGIN
    SELECT RAISE(ABORT, 'mf0_model_selection_blind_decision_immutable');
END;

CREATE TRIGGER mf0_model_selection_blind_decision_reviewing_only
BEFORE INSERT ON mf0_model_selection_blind_decision
WHEN NOT EXISTS (
    SELECT 1 FROM mf0_model_selection_study
    WHERE id = NEW.study_id AND state = 'reviewing'
)
BEGIN
    SELECT RAISE(ABORT, 'mf0_model_selection_blind_decision_frozen');
END;

CREATE TRIGGER mf0_model_selection_blind_decision_item_same_study
BEFORE INSERT ON mf0_model_selection_blind_decision
WHEN NOT EXISTS (
    SELECT 1 FROM mf0_model_selection_blind_item
    WHERE id = NEW.blind_item_id AND study_id = NEW.study_id
)
BEGIN
    SELECT RAISE(ABORT, 'mf0_model_selection_blind_decision_item_mismatch');
END;

CREATE TRIGGER mf0_model_selection_study_state_transition
BEFORE UPDATE OF state ON mf0_model_selection_study
WHEN NOT (
    (OLD.state = 'reviewing' AND NEW.state = 'finalizing')
    OR (OLD.state = 'finalizing' AND NEW.state = 'finalized')
)
BEGIN
    SELECT RAISE(ABORT, 'mf0_model_selection_study_state_transition');
END;

CREATE TRIGGER mf0_model_selection_finalized_immutable
BEFORE UPDATE ON mf0_model_selection_study
WHEN OLD.state = 'finalized'
BEGIN
    SELECT RAISE(ABORT, 'mf0_model_selection_study_finalized');
END;

CREATE TRIGGER mf0_model_selection_finalized_no_delete
BEFORE DELETE ON mf0_model_selection_study
BEGIN
    SELECT RAISE(ABORT, 'mf0_model_selection_study_immutable');
END;

CREATE TABLE mf0_training_dataset (
    id TEXT PRIMARY KEY,
    manifest_relpath TEXT NOT NULL UNIQUE,
    manifest_sha256 TEXT NOT NULL UNIQUE CHECK(length(manifest_sha256) = 64),
    root_sha256 TEXT NOT NULL UNIQUE CHECK(length(root_sha256) = 64),
    split_root_sha256 TEXT NOT NULL CHECK(length(split_root_sha256) = 64),
    snapshot_relpath TEXT NOT NULL UNIQUE,
    snapshot_sha256 TEXT NOT NULL CHECK(length(snapshot_sha256) = 64),
    engine_jsonl_relpath TEXT NOT NULL UNIQUE,
    engine_jsonl_sha256 TEXT NOT NULL CHECK(length(engine_jsonl_sha256) = 64),
    dataset_info_relpath TEXT NOT NULL UNIQUE,
    dataset_info_sha256 TEXT NOT NULL CHECK(length(dataset_info_sha256) = 64),
    member_count INTEGER NOT NULL CHECK(member_count > 0),
    state TEXT NOT NULL CHECK(state = 'frozen'),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE mf0_training_dataset_member (
    dataset_id TEXT NOT NULL REFERENCES mf0_training_dataset(id),
    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
    sample_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    split TEXT NOT NULL CHECK(split IN ('train', 'validation')),
    source_relpath TEXT NOT NULL,
    asset_relpath TEXT NOT NULL,
    record_sha256 TEXT NOT NULL CHECK(length(record_sha256) = 64),
    PRIMARY KEY(dataset_id, ordinal),
    UNIQUE(dataset_id, sample_id)
);

CREATE INDEX idx_mf0_training_dataset_created
ON mf0_training_dataset(created_at DESC, id DESC);

CREATE TABLE mf0_training_spec (
    id TEXT PRIMARY KEY,
    spec_sha256 TEXT NOT NULL UNIQUE CHECK(length(spec_sha256) = 64),
    normalized_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state = 'frozen'),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE mf0_training_experiment (
    id TEXT PRIMARY KEY,
    dataset_id TEXT NOT NULL REFERENCES mf0_training_dataset(id),
    profile_id TEXT NOT NULL REFERENCES remote_instance_profile(id),
    spec_id TEXT NOT NULL REFERENCES mf0_training_spec(id),
    selected_candidate_id TEXT NOT NULL,
    base_repository TEXT NOT NULL,
    base_revision TEXT NOT NULL CHECK(length(base_revision) = 40),
    selection_study_id TEXT NOT NULL,
    selection_pair_id TEXT NOT NULL,
    selection_report_sha256 TEXT NOT NULL CHECK(length(selection_report_sha256) = 64),
    selection_report_root_sha256 TEXT NOT NULL CHECK(length(selection_report_root_sha256) = 64),
    toolchain_lock_sha256 TEXT NOT NULL CHECK(length(toolchain_lock_sha256) = 64),
    preflight_attempt_id TEXT NOT NULL REFERENCES autodl_preflight_attempt(id),
    bootstrap_task_id TEXT NOT NULL REFERENCES autodl_remote_task(id),
    state TEXT NOT NULL CHECK(state IN (
        'draft', 'frozen', 'waiting_for_instance', 'running_phase', 'awaiting_user',
        'pipeline_failed', 'pipeline_cancelled', 'remote_succeeded', 'downloading',
        'download_failed', 'local_verified', 'delivered'
    )),
    confirmation TEXT,
    normalized_spec_relpath TEXT,
    normalized_spec_sha256 TEXT CHECK(normalized_spec_sha256 IS NULL OR length(normalized_spec_sha256) = 64),
    llamafactory_yaml_relpath TEXT,
    llamafactory_yaml_sha256 TEXT CHECK(llamafactory_yaml_sha256 IS NULL OR length(llamafactory_yaml_sha256) = 64),
    command_relpath TEXT,
    command_sha256 TEXT CHECK(command_sha256 IS NULL OR length(command_sha256) = 64),
    manifest_relpath TEXT,
    manifest_sha256 TEXT CHECK(manifest_sha256 IS NULL OR length(manifest_sha256) = 64),
    manifest_root_sha256 TEXT CHECK(manifest_root_sha256 IS NULL OR length(manifest_root_sha256) = 64),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    frozen_at TEXT,
    UNIQUE(dataset_id, profile_id, spec_id),
    CHECK(
        (state = 'draft' AND confirmation IS NULL
         AND normalized_spec_relpath IS NULL AND normalized_spec_sha256 IS NULL
         AND llamafactory_yaml_relpath IS NULL AND llamafactory_yaml_sha256 IS NULL
         AND command_relpath IS NULL AND command_sha256 IS NULL
         AND manifest_relpath IS NULL AND manifest_sha256 IS NULL AND manifest_root_sha256 IS NULL
         AND frozen_at IS NULL)
        OR
        (state <> 'draft' AND confirmation = 'freeze-training-experiment'
         AND normalized_spec_relpath IS NOT NULL AND normalized_spec_sha256 IS NOT NULL
         AND llamafactory_yaml_relpath IS NOT NULL AND llamafactory_yaml_sha256 IS NOT NULL
         AND command_relpath IS NOT NULL AND command_sha256 IS NOT NULL
         AND manifest_relpath IS NOT NULL AND manifest_sha256 IS NOT NULL AND manifest_root_sha256 IS NOT NULL
         AND frozen_at IS NOT NULL)
    )
);

CREATE INDEX idx_mf0_training_experiment_created
ON mf0_training_experiment(created_at DESC, id DESC);

CREATE TABLE mf0_training_phase_attempt (
    id TEXT PRIMARY KEY,
    experiment_id TEXT NOT NULL REFERENCES mf0_training_experiment(id),
    remote_task_id TEXT NOT NULL UNIQUE REFERENCES autodl_remote_task(id),
    phase TEXT NOT NULL CHECK(phase IN (
        'acquire_base_model', 'prepare_base_gguf',
        'train_qlora', 'merge_lora', 'convert_gguf',
        'quantize_gguf', 'gguf_smoke'
    )),
    attempt_no INTEGER NOT NULL CHECK(attempt_no >= 1),
    resume_of_attempt_id TEXT REFERENCES mf0_training_phase_attempt(id),
    input_fingerprint TEXT NOT NULL CHECK(length(input_fingerprint) = 64),
    execution_mode TEXT NOT NULL CHECK(execution_mode IN ('stepwise', 'automatic')),
    plan_relpath TEXT NOT NULL UNIQUE,
    plan_sha256 TEXT NOT NULL CHECK(length(plan_sha256) = 64),
    plan_root_sha256 TEXT NOT NULL CHECK(length(plan_root_sha256) = 64),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(experiment_id, phase, attempt_no),
    CHECK((attempt_no = 1 AND resume_of_attempt_id IS NULL)
          OR (attempt_no > 1 AND resume_of_attempt_id IS NOT NULL))
);

CREATE TABLE mf0_training_checkpoint (
    id TEXT PRIMARY KEY,
    phase_attempt_id TEXT NOT NULL REFERENCES mf0_training_phase_attempt(id),
    step INTEGER NOT NULL CHECK(step >= 0),
    checkpoint_relpath TEXT NOT NULL UNIQUE,
    checkpoint_sha256 TEXT NOT NULL CHECK(length(checkpoint_sha256) = 64),
    resume_fingerprint_sha256 TEXT NOT NULL CHECK(length(resume_fingerprint_sha256) = 64),
    state TEXT NOT NULL CHECK(state IN ('complete', 'incomplete')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(phase_attempt_id, step)
);

CREATE TABLE mf0_training_artifact (
    id TEXT PRIMARY KEY,
    experiment_id TEXT NOT NULL REFERENCES mf0_training_experiment(id),
    phase_attempt_id TEXT REFERENCES mf0_training_phase_attempt(id),
    kind TEXT NOT NULL CHECK(kind IN ('adapter', 'merged_model', 'gguf_f16', 'gguf_q4_k_m', 'report')),
    format TEXT NOT NULL,
    quantization TEXT,
    role TEXT NOT NULL CHECK(role IN ('base', 'merged')),
    remote_relpath TEXT NOT NULL UNIQUE,
    local_relpath TEXT UNIQUE,
    artifact_sha256 TEXT NOT NULL CHECK(length(artifact_sha256) = 64),
    size INTEGER NOT NULL CHECK(size > 0),
    generation_no INTEGER NOT NULL CHECK(generation_no >= 1),
    state TEXT NOT NULL CHECK(state IN ('remote_frozen', 'local_verified')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(experiment_id, kind, generation_no, artifact_sha256),
    CHECK((state = 'remote_frozen' AND local_relpath IS NULL)
          OR (state = 'local_verified' AND local_relpath IS NOT NULL))
);

CREATE TABLE mf0_artifact_transfer (
    id TEXT PRIMARY KEY,
    artifact_id TEXT NOT NULL REFERENCES mf0_training_artifact(id),
    direction TEXT NOT NULL CHECK(direction = 'download'),
    attempt_no INTEGER NOT NULL CHECK(attempt_no >= 1),
    partial_relpath TEXT NOT NULL,
    offset INTEGER NOT NULL DEFAULT 0 CHECK(offset >= 0),
    expected_sha256 TEXT NOT NULL CHECK(length(expected_sha256) = 64),
    state TEXT NOT NULL CHECK(state IN ('pending', 'running', 'failed', 'succeeded')),
    error_code TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    started_at TEXT,
    finished_at TEXT,
    UNIQUE(artifact_id, direction, attempt_no),
    CHECK((state = 'pending' AND started_at IS NULL AND finished_at IS NULL)
          OR (state = 'running' AND started_at IS NOT NULL AND finished_at IS NULL)
          OR (state IN ('failed', 'succeeded') AND started_at IS NOT NULL AND finished_at IS NOT NULL))
);


CREATE TRIGGER mf0_training_phase_attempt_contract
BEFORE INSERT ON mf0_training_phase_attempt
WHEN NOT EXISTS (
    SELECT 1 FROM mf0_training_experiment AS experiment
    JOIN autodl_remote_task AS task ON task.id = NEW.remote_task_id
    WHERE experiment.id = NEW.experiment_id
      AND experiment.state IN ('frozen', 'awaiting_user', 'pipeline_failed')
      AND task.profile_id = experiment.profile_id
      AND task.phase = NEW.phase
      AND task.input_fingerprint = NEW.input_fingerprint
      AND task.toolchain_lock_sha256 = experiment.toolchain_lock_sha256
)
BEGIN
    SELECT RAISE(ABORT, 'mf0_training_phase_attempt_contract');
END;

CREATE TRIGGER mf0_training_phase_attempt_resume_contract
BEFORE INSERT ON mf0_training_phase_attempt
WHEN NEW.attempt_no > 1 AND NOT EXISTS (
    SELECT 1
    FROM mf0_training_phase_attempt AS prior
    JOIN autodl_remote_task AS prior_task ON prior_task.id = prior.remote_task_id
    WHERE prior.id = NEW.resume_of_attempt_id
      AND prior.experiment_id = NEW.experiment_id
      AND prior.phase = NEW.phase
      AND prior.attempt_no = NEW.attempt_no - 1
      AND prior.input_fingerprint = NEW.input_fingerprint
      AND prior_task.state = 'resume_available'
)
BEGIN
    SELECT RAISE(ABORT, 'mf0_training_phase_attempt_resume_contract');
END;

CREATE TRIGGER mf0_training_dataset_immutable
BEFORE UPDATE ON mf0_training_dataset
BEGIN
    SELECT RAISE(ABORT, 'mf0_training_dataset_immutable');
END;
CREATE TRIGGER mf0_training_dataset_no_delete
BEFORE DELETE ON mf0_training_dataset
BEGIN
    SELECT RAISE(ABORT, 'mf0_training_dataset_immutable');
END;
CREATE TRIGGER mf0_training_dataset_member_immutable
BEFORE UPDATE ON mf0_training_dataset_member
BEGIN
    SELECT RAISE(ABORT, 'mf0_training_dataset_member_immutable');
END;
CREATE TRIGGER mf0_training_dataset_member_no_delete
BEFORE DELETE ON mf0_training_dataset_member
BEGIN
    SELECT RAISE(ABORT, 'mf0_training_dataset_member_immutable');
END;
CREATE TRIGGER mf0_training_spec_immutable
BEFORE UPDATE ON mf0_training_spec
BEGIN
    SELECT RAISE(ABORT, 'mf0_training_spec_immutable');
END;
CREATE TRIGGER mf0_training_spec_no_delete
BEFORE DELETE ON mf0_training_spec
BEGIN
    SELECT RAISE(ABORT, 'mf0_training_spec_immutable');
END;
CREATE TRIGGER mf0_training_experiment_state_transition
BEFORE UPDATE OF state ON mf0_training_experiment
WHEN NOT (
    (OLD.state = 'draft' AND NEW.state = 'frozen')
    OR (OLD.state = 'frozen' AND NEW.state IN ('waiting_for_instance', 'running_phase'))
    OR (OLD.state = 'waiting_for_instance' AND NEW.state IN ('running_phase', 'pipeline_cancelled'))
    OR (OLD.state = 'running_phase' AND NEW.state IN (
        'awaiting_user', 'pipeline_failed', 'pipeline_cancelled', 'remote_succeeded'
    ))
    OR (OLD.state = 'awaiting_user' AND NEW.state IN ('running_phase', 'pipeline_cancelled'))
    OR (OLD.state = 'pipeline_failed' AND NEW.state = 'running_phase')
    OR (OLD.state = 'remote_succeeded' AND NEW.state = 'downloading')
    OR (OLD.state = 'downloading' AND NEW.state IN ('download_failed', 'local_verified'))
    OR (OLD.state = 'download_failed' AND NEW.state = 'downloading')
    OR (OLD.state = 'local_verified' AND NEW.state = 'delivered')
)
BEGIN
    SELECT RAISE(ABORT, 'mf0_training_experiment_state_transition');
END;
CREATE TRIGGER mf0_training_experiment_frozen_immutable
BEFORE UPDATE ON mf0_training_experiment
WHEN OLD.state <> 'draft' AND (
    NEW.id IS NOT OLD.id
    OR NEW.dataset_id IS NOT OLD.dataset_id
    OR NEW.profile_id IS NOT OLD.profile_id
    OR NEW.spec_id IS NOT OLD.spec_id
    OR NEW.selected_candidate_id IS NOT OLD.selected_candidate_id
    OR NEW.base_repository IS NOT OLD.base_repository
    OR NEW.base_revision IS NOT OLD.base_revision
    OR NEW.selection_study_id IS NOT OLD.selection_study_id
    OR NEW.selection_pair_id IS NOT OLD.selection_pair_id
    OR NEW.selection_report_sha256 IS NOT OLD.selection_report_sha256
    OR NEW.selection_report_root_sha256 IS NOT OLD.selection_report_root_sha256
    OR NEW.toolchain_lock_sha256 IS NOT OLD.toolchain_lock_sha256
    OR NEW.preflight_attempt_id IS NOT OLD.preflight_attempt_id
    OR NEW.bootstrap_task_id IS NOT OLD.bootstrap_task_id
    OR NEW.confirmation IS NOT OLD.confirmation
    OR NEW.normalized_spec_relpath IS NOT OLD.normalized_spec_relpath
    OR NEW.normalized_spec_sha256 IS NOT OLD.normalized_spec_sha256
    OR NEW.llamafactory_yaml_relpath IS NOT OLD.llamafactory_yaml_relpath
    OR NEW.llamafactory_yaml_sha256 IS NOT OLD.llamafactory_yaml_sha256
    OR NEW.command_relpath IS NOT OLD.command_relpath
    OR NEW.command_sha256 IS NOT OLD.command_sha256
    OR NEW.manifest_relpath IS NOT OLD.manifest_relpath
    OR NEW.manifest_sha256 IS NOT OLD.manifest_sha256
    OR NEW.manifest_root_sha256 IS NOT OLD.manifest_root_sha256
    OR NEW.created_at IS NOT OLD.created_at
    OR NEW.frozen_at IS NOT OLD.frozen_at
)
BEGIN
    SELECT RAISE(ABORT, 'mf0_training_experiment_frozen');
END;
CREATE TRIGGER mf0_training_experiment_no_delete
BEFORE DELETE ON mf0_training_experiment
BEGIN
    SELECT RAISE(ABORT, 'mf0_training_experiment_immutable');
END;
CREATE TRIGGER mf0_training_phase_attempt_immutable
BEFORE UPDATE ON mf0_training_phase_attempt
BEGIN
    SELECT RAISE(ABORT, 'mf0_training_phase_attempt_immutable');
END;
CREATE TRIGGER mf0_training_phase_attempt_no_delete
BEFORE DELETE ON mf0_training_phase_attempt
BEGIN
    SELECT RAISE(ABORT, 'mf0_training_phase_attempt_immutable');
END;
CREATE TRIGGER mf0_training_checkpoint_immutable
BEFORE UPDATE ON mf0_training_checkpoint
BEGIN
    SELECT RAISE(ABORT, 'mf0_training_checkpoint_immutable');
END;
CREATE TRIGGER mf0_training_checkpoint_no_delete
BEFORE DELETE ON mf0_training_checkpoint
BEGIN
    SELECT RAISE(ABORT, 'mf0_training_checkpoint_immutable');
END;
CREATE TRIGGER mf0_training_artifact_immutable
BEFORE UPDATE ON mf0_training_artifact
WHEN NOT (
    OLD.state = 'remote_frozen' AND NEW.state = 'local_verified'
    AND OLD.local_relpath IS NULL AND NEW.local_relpath IS NOT NULL
    AND NEW.id IS OLD.id
    AND NEW.experiment_id IS OLD.experiment_id
    AND NEW.phase_attempt_id IS OLD.phase_attempt_id
    AND NEW.kind IS OLD.kind
    AND NEW.format IS OLD.format
    AND NEW.quantization IS OLD.quantization
    AND NEW.role IS OLD.role
    AND NEW.remote_relpath IS OLD.remote_relpath
    AND NEW.artifact_sha256 IS OLD.artifact_sha256
    AND NEW.size IS OLD.size
    AND NEW.generation_no IS OLD.generation_no
    AND NEW.created_at IS OLD.created_at
)
BEGIN
    SELECT RAISE(ABORT, 'mf0_training_artifact_immutable');
END;
CREATE TRIGGER mf0_artifact_transfer_state_transition
BEFORE UPDATE OF state ON mf0_artifact_transfer
WHEN NOT (
    (OLD.state = 'pending' AND NEW.state = 'running')
    OR (OLD.state = 'running' AND NEW.state IN ('failed', 'succeeded'))
)
BEGIN
    SELECT RAISE(ABORT, 'mf0_artifact_transfer_state_transition');
END;
CREATE TRIGGER mf0_artifact_transfer_identity_immutable
BEFORE UPDATE ON mf0_artifact_transfer
WHEN NEW.id IS NOT OLD.id
    OR NEW.artifact_id IS NOT OLD.artifact_id
    OR NEW.direction IS NOT OLD.direction
    OR NEW.attempt_no IS NOT OLD.attempt_no
    OR NEW.partial_relpath IS NOT OLD.partial_relpath
    OR NEW.expected_sha256 IS NOT OLD.expected_sha256
    OR NEW.created_at IS NOT OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'mf0_artifact_transfer_identity_immutable');
END;
CREATE TRIGGER mf0_artifact_transfer_no_delete
BEFORE DELETE ON mf0_artifact_transfer
BEGIN
    SELECT RAISE(ABORT, 'mf0_artifact_transfer_immutable');
END;
CREATE TRIGGER mf0_training_artifact_no_delete
BEFORE DELETE ON mf0_training_artifact
BEGIN
    SELECT RAISE(ABORT, 'mf0_training_artifact_immutable');
END;
