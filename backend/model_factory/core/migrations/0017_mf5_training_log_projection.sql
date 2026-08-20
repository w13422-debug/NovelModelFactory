CREATE TABLE mf0_training_log_cursor (
    phase_attempt_id TEXT PRIMARY KEY REFERENCES mf0_training_phase_attempt(id),
    remote_task_id TEXT NOT NULL UNIQUE REFERENCES autodl_remote_task(id),
    remote_relpath TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1 CHECK(generation >= 1),
    offset INTEGER NOT NULL DEFAULT 0 CHECK(offset >= 0),
    observed_size INTEGER NOT NULL DEFAULT 0 CHECK(observed_size >= 0),
    last_sequence INTEGER NOT NULL DEFAULT 0 CHECK(last_sequence >= 0),
    prefix_size INTEGER NOT NULL DEFAULT 0 CHECK(prefix_size BETWEEN 0 AND 4096),
    prefix_sha256 TEXT CHECK(prefix_sha256 IS NULL OR length(prefix_sha256) = 64),
    last_chunk_sha256 TEXT CHECK(last_chunk_sha256 IS NULL OR length(last_chunk_sha256) = 64),
    latest_step INTEGER CHECK(latest_step IS NULL OR latest_step >= 0),
    latest_loss REAL,
    peak_vram_bytes INTEGER CHECK(peak_vram_bytes IS NULL OR peak_vram_bytes >= 0),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK((prefix_size = 0 AND prefix_sha256 IS NULL)
          OR (prefix_size > 0 AND prefix_sha256 IS NOT NULL))
);

CREATE TRIGGER mf5_training_log_cursor_identity_frozen
BEFORE UPDATE ON mf0_training_log_cursor
WHEN NEW.phase_attempt_id IS NOT OLD.phase_attempt_id
  OR NEW.remote_task_id IS NOT OLD.remote_task_id
  OR NEW.remote_relpath IS NOT OLD.remote_relpath
BEGIN
    SELECT RAISE(ABORT, 'mf5_training_log_cursor_identity_frozen');
END;

CREATE TRIGGER mf5_training_log_cursor_no_delete
BEFORE DELETE ON mf0_training_log_cursor
BEGIN
    SELECT RAISE(ABORT, 'mf5_training_log_cursor_no_delete');
END;
