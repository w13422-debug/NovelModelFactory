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

CREATE UNIQUE INDEX uq_mf0_model_selection_primary_chunk
ON mf0_model_selection_blind_item(study_id, chunk_id)
WHERE is_control = 0;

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
