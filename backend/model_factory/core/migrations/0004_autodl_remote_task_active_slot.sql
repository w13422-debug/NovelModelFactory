CREATE UNIQUE INDEX uq_autodl_remote_task_profile_active
ON autodl_remote_task(profile_id)
WHERE state IN ('queued', 'submitting', 'running', 'remote_unknown');
