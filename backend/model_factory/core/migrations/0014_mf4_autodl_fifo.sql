DROP INDEX uq_autodl_remote_task_profile_active;
DROP TRIGGER autodl_remote_task_terminal_immutable;

ALTER TABLE autodl_remote_task ADD COLUMN queue_seq INTEGER;

UPDATE autodl_remote_task AS task
SET queue_seq = (
    SELECT COUNT(*)
    FROM autodl_remote_task AS preceding
    WHERE preceding.profile_id = task.profile_id
      AND (
          preceding.created_at < task.created_at
          OR (preceding.created_at = task.created_at AND preceding.id <= task.id)
      )
);

CREATE UNIQUE INDEX uq_autodl_remote_task_profile_queue_seq
ON autodl_remote_task(profile_id, queue_seq);

CREATE INDEX idx_autodl_remote_task_profile_queue
ON autodl_remote_task(profile_id, state, queue_seq);

CREATE UNIQUE INDEX uq_autodl_remote_task_profile_active
ON autodl_remote_task(profile_id)
WHERE state IN ('submitting', 'running', 'remote_unknown', 'cancelling');

CREATE TRIGGER autodl_remote_task_queue_seq_required_insert
BEFORE INSERT ON autodl_remote_task
WHEN NEW.queue_seq IS NULL OR NEW.queue_seq < 1
BEGIN SELECT RAISE(ABORT, 'autodl_remote_task_queue_seq_required'); END;

CREATE TRIGGER autodl_remote_task_queue_seq_immutable
BEFORE UPDATE OF queue_seq ON autodl_remote_task
WHEN NEW.queue_seq IS NULL OR NEW.queue_seq != OLD.queue_seq
BEGIN SELECT RAISE(ABORT, 'autodl_remote_task_queue_seq_immutable'); END;

CREATE TRIGGER autodl_remote_task_queue_head_required
BEFORE UPDATE OF state ON autodl_remote_task
WHEN OLD.state = 'queued' AND NEW.state = 'submitting' AND (
    EXISTS (
        SELECT 1 FROM autodl_remote_task AS active
        WHERE active.profile_id = OLD.profile_id
          AND active.id != OLD.id
          AND active.state IN ('submitting', 'running', 'remote_unknown', 'cancelling')
    )
    OR EXISTS (
        SELECT 1 FROM autodl_remote_task AS earlier
        WHERE earlier.profile_id = OLD.profile_id
          AND earlier.state = 'queued'
          AND earlier.queue_seq < OLD.queue_seq
    )
)
BEGIN SELECT RAISE(ABORT, 'autodl_remote_task_queue_head_required'); END;

CREATE TRIGGER autodl_remote_task_terminal_immutable
BEFORE UPDATE ON autodl_remote_task
WHEN OLD.state IN ('succeeded', 'failed', 'resume_available', 'interrupted', 'remote_lost', 'cancelled')
BEGIN SELECT RAISE(ABORT, 'autodl_remote_task_terminal'); END;

\n