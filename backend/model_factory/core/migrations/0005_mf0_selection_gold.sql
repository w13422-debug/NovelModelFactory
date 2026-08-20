CREATE TABLE mf0_selection_gold_record (
    id TEXT PRIMARY KEY,
    selection_generation_id TEXT NOT NULL,
    selection_root_sha256 TEXT NOT NULL CHECK(length(selection_root_sha256) = 64),
    chunk_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK(revision >= 1),
    parent_record_id TEXT REFERENCES mf0_selection_gold_record(id),
    target_asset_relpath TEXT NOT NULL,
    target_sha256 TEXT NOT NULL CHECK(length(target_sha256) = 64),
    target_items_count INTEGER NOT NULL CHECK(target_items_count >= 0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(selection_generation_id, chunk_id, revision),
    CHECK(
        (revision = 1 AND parent_record_id IS NULL)
        OR (revision > 1 AND parent_record_id IS NOT NULL)
    )
);

CREATE INDEX idx_mf0_selection_gold_record_current
ON mf0_selection_gold_record(selection_generation_id, chunk_id, revision DESC);

CREATE TABLE mf0_selection_gold_item (
    record_id TEXT NOT NULL REFERENCES mf0_selection_gold_record(id),
    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
    atom_kind TEXT NOT NULL,
    paragraph_id TEXT NOT NULL,
    start_cp INTEGER NOT NULL CHECK(start_cp >= 0),
    end_cp INTEGER NOT NULL CHECK(end_cp > start_cp),
    quote_sha256 TEXT NOT NULL CHECK(length(quote_sha256) = 64),
    importance TEXT NOT NULL CHECK(importance IN ('critical', 'normal')),
    importance_reason TEXT,
    PRIMARY KEY(record_id, ordinal)
);

CREATE TABLE mf0_selection_gold_record_decision (
    id TEXT PRIMARY KEY,
    record_id TEXT NOT NULL REFERENCES mf0_selection_gold_record(id),
    decision TEXT NOT NULL CHECK(decision = 'approved'),
    authority_kind TEXT NOT NULL CHECK(authority_kind = 'human_local'),
    local_reviewer_ref TEXT NOT NULL CHECK(length(trim(local_reviewer_ref)) > 0),
    policy_sha256 TEXT NOT NULL CHECK(length(policy_sha256) = 64),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(record_id, decision)
);

CREATE TABLE mf0_selection_gold_item_decision (
    id TEXT PRIMARY KEY,
    record_id TEXT NOT NULL,
    item_ordinal INTEGER NOT NULL,
    decision TEXT NOT NULL CHECK(decision = 'approved'),
    authority_kind TEXT NOT NULL CHECK(authority_kind = 'human_local'),
    local_reviewer_ref TEXT NOT NULL CHECK(length(trim(local_reviewer_ref)) > 0),
    policy_sha256 TEXT NOT NULL CHECK(length(policy_sha256) = 64),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    FOREIGN KEY(record_id, item_ordinal)
        REFERENCES mf0_selection_gold_item(record_id, ordinal),
    UNIQUE(record_id, item_ordinal, decision)
);

CREATE TABLE mf0_selection_gold_generation (
    id TEXT PRIMARY KEY,
    selection_generation_id TEXT NOT NULL,
    selection_root_sha256 TEXT NOT NULL CHECK(length(selection_root_sha256) = 64),
    manifest_relpath TEXT NOT NULL UNIQUE,
    manifest_sha256 TEXT NOT NULL UNIQUE CHECK(length(manifest_sha256) = 64),
    root_sha256 TEXT NOT NULL UNIQUE CHECK(length(root_sha256) = 64),
    record_count INTEGER NOT NULL CHECK(record_count > 0),
    item_count INTEGER NOT NULL CHECK(item_count >= 0),
    state TEXT NOT NULL CHECK(state = 'frozen'),
    authority_kind TEXT NOT NULL CHECK(authority_kind = 'human_local'),
    local_reviewer_ref TEXT NOT NULL CHECK(length(trim(local_reviewer_ref)) > 0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX idx_mf0_selection_gold_generation_selection
ON mf0_selection_gold_generation(selection_generation_id, created_at DESC);

CREATE TABLE mf0_selection_gold_generation_member (
    gold_generation_id TEXT NOT NULL REFERENCES mf0_selection_gold_generation(id),
    record_id TEXT NOT NULL REFERENCES mf0_selection_gold_record(id),
    chunk_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
    PRIMARY KEY(gold_generation_id, ordinal),
    UNIQUE(gold_generation_id, chunk_id),
    UNIQUE(gold_generation_id, record_id)
);

CREATE TRIGGER mf0_selection_gold_record_immutable
BEFORE UPDATE ON mf0_selection_gold_record
BEGIN
    SELECT RAISE(ABORT, 'mf0_selection_gold_record_immutable');
END;

CREATE TRIGGER mf0_selection_gold_item_immutable
BEFORE UPDATE ON mf0_selection_gold_item
BEGIN
    SELECT RAISE(ABORT, 'mf0_selection_gold_item_immutable');
END;

CREATE TRIGGER mf0_selection_gold_decision_immutable
BEFORE UPDATE ON mf0_selection_gold_record_decision
BEGIN
    SELECT RAISE(ABORT, 'mf0_selection_gold_decision_immutable');
END;

CREATE TRIGGER mf0_selection_gold_item_decision_immutable
BEFORE UPDATE ON mf0_selection_gold_item_decision
BEGIN
    SELECT RAISE(ABORT, 'mf0_selection_gold_item_decision_immutable');
END;

CREATE TRIGGER mf0_selection_gold_generation_immutable
BEFORE UPDATE ON mf0_selection_gold_generation
BEGIN
    SELECT RAISE(ABORT, 'mf0_selection_gold_generation_immutable');
END;

CREATE TRIGGER mf0_selection_gold_generation_member_immutable
BEFORE UPDATE ON mf0_selection_gold_generation_member
BEGIN
    SELECT RAISE(ABORT, 'mf0_selection_gold_generation_member_immutable');
END;

CREATE TRIGGER mf0_selection_gold_record_no_delete
BEFORE DELETE ON mf0_selection_gold_record
BEGIN
    SELECT RAISE(ABORT, 'mf0_selection_gold_record_immutable');
END;

CREATE TRIGGER mf0_selection_gold_item_no_delete
BEFORE DELETE ON mf0_selection_gold_item
BEGIN
    SELECT RAISE(ABORT, 'mf0_selection_gold_item_immutable');
END;

CREATE TRIGGER mf0_selection_gold_record_decision_no_delete
BEFORE DELETE ON mf0_selection_gold_record_decision
BEGIN
    SELECT RAISE(ABORT, 'mf0_selection_gold_decision_immutable');
END;

CREATE TRIGGER mf0_selection_gold_item_decision_no_delete
BEFORE DELETE ON mf0_selection_gold_item_decision
BEGIN
    SELECT RAISE(ABORT, 'mf0_selection_gold_item_decision_immutable');
END;

CREATE TRIGGER mf0_selection_gold_generation_no_delete
BEFORE DELETE ON mf0_selection_gold_generation
BEGIN
    SELECT RAISE(ABORT, 'mf0_selection_gold_generation_immutable');
END;

CREATE TRIGGER mf0_selection_gold_generation_member_no_delete
BEFORE DELETE ON mf0_selection_gold_generation_member
BEGIN
    SELECT RAISE(ABORT, 'mf0_selection_gold_generation_member_immutable');
END;
