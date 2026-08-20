CREATE TABLE mf0_selection_chunk_lifecycle_event (
    id TEXT PRIMARY KEY,
    selection_generation_id TEXT NOT NULL,
    selection_root_sha256 TEXT NOT NULL CHECK(length(selection_root_sha256) = 64),
    chunk_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK(revision >= 1),
    action TEXT NOT NULL CHECK(action IN ('deleted', 'restored')),
    authority_kind TEXT NOT NULL CHECK(authority_kind = 'human_local'),
    local_reviewer_ref TEXT NOT NULL CHECK(length(trim(local_reviewer_ref)) > 0),
    reason TEXT NOT NULL CHECK(length(trim(reason)) > 0 AND length(reason) <= 1000),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(selection_generation_id, chunk_id, revision)
);

CREATE INDEX idx_mf0_selection_chunk_lifecycle_current
ON mf0_selection_chunk_lifecycle_event(selection_generation_id, chunk_id, revision DESC);

CREATE TRIGGER mf0_selection_chunk_lifecycle_sequence
BEFORE INSERT ON mf0_selection_chunk_lifecycle_event
BEGIN
    SELECT CASE
        WHEN NEW.revision != COALESCE((
            SELECT MAX(revision)
            FROM mf0_selection_chunk_lifecycle_event
            WHERE selection_generation_id = NEW.selection_generation_id
              AND chunk_id = NEW.chunk_id
        ), 0) + 1
        THEN RAISE(ABORT, 'mf0_selection_chunk_lifecycle_revision')
    END;
    SELECT CASE
        WHEN NEW.revision = 1 AND NEW.action != 'deleted'
        THEN RAISE(ABORT, 'mf0_selection_chunk_lifecycle_first_action')
    END;
    SELECT CASE
        WHEN NEW.revision > 1 AND NEW.action = (
            SELECT action
            FROM mf0_selection_chunk_lifecycle_event
            WHERE selection_generation_id = NEW.selection_generation_id
              AND chunk_id = NEW.chunk_id
            ORDER BY revision DESC
            LIMIT 1
        )
        THEN RAISE(ABORT, 'mf0_selection_chunk_lifecycle_action')
    END;
    SELECT CASE
        WHEN EXISTS (
            SELECT 1
            FROM mf0_selection_chunk_lifecycle_event
            WHERE selection_generation_id = NEW.selection_generation_id
              AND selection_root_sha256 != NEW.selection_root_sha256
        )
        THEN RAISE(ABORT, 'mf0_selection_chunk_lifecycle_root')
    END;
END;

CREATE TRIGGER mf0_selection_chunk_delete_locked
BEFORE INSERT ON mf0_selection_chunk_lifecycle_event
WHEN NEW.action = 'deleted'
BEGIN
    SELECT CASE
        WHEN EXISTS (
            SELECT 1 FROM mf0_selection_gold_generation
            WHERE selection_generation_id = NEW.selection_generation_id
        ) OR EXISTS (
            SELECT 1 FROM mf0_base_inference_pair
            WHERE selection_generation_id = NEW.selection_generation_id
        )
        THEN RAISE(ABORT, 'mf0_selection_chunk_lifecycle_locked')
    END;
END;

CREATE TRIGGER mf0_selection_gold_generation_no_deleted_chunks
BEFORE INSERT ON mf0_selection_gold_generation
BEGIN
    SELECT CASE
        WHEN EXISTS (
            SELECT 1
            FROM mf0_selection_chunk_lifecycle_event AS event
            WHERE event.selection_generation_id = NEW.selection_generation_id
              AND event.revision = (
                  SELECT MAX(latest.revision)
                  FROM mf0_selection_chunk_lifecycle_event AS latest
                  WHERE latest.selection_generation_id = event.selection_generation_id
                    AND latest.chunk_id = event.chunk_id
              )
              AND event.action = 'deleted'
        )
        THEN RAISE(ABORT, 'mf0_selection_gold_has_deleted_chunks')
    END;
END;

CREATE TRIGGER mf0_base_inference_pair_no_deleted_chunks
BEFORE INSERT ON mf0_base_inference_pair
BEGIN
    SELECT CASE
        WHEN EXISTS (
            SELECT 1
            FROM mf0_selection_chunk_lifecycle_event AS event
            WHERE event.selection_generation_id = NEW.selection_generation_id
              AND event.revision = (
                  SELECT MAX(latest.revision)
                  FROM mf0_selection_chunk_lifecycle_event AS latest
                  WHERE latest.selection_generation_id = event.selection_generation_id
                    AND latest.chunk_id = event.chunk_id
              )
              AND event.action = 'deleted'
        )
        THEN RAISE(ABORT, 'mf0_base_inference_has_deleted_chunks')
    END;
END;

CREATE TRIGGER mf0_selection_chunk_lifecycle_immutable
BEFORE UPDATE ON mf0_selection_chunk_lifecycle_event
BEGIN
    SELECT RAISE(ABORT, 'mf0_selection_chunk_lifecycle_immutable');
END;

CREATE TRIGGER mf0_selection_chunk_lifecycle_no_delete
BEFORE DELETE ON mf0_selection_chunk_lifecycle_event
BEGIN
    SELECT RAISE(ABORT, 'mf0_selection_chunk_lifecycle_immutable');
END;
