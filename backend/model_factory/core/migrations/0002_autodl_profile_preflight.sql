CREATE TABLE remote_instance_profile (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    host TEXT NOT NULL,
    port INTEGER NOT NULL CHECK(port BETWEEN 1 AND 65535),
    username TEXT NOT NULL,
    auth_kind TEXT NOT NULL CHECK(auth_kind IN ('password', 'private_key')),
    credential_ref TEXT,
    identity_file TEXT,
    known_hosts_relpath TEXT NOT NULL UNIQUE,
    hostkey_algorithm TEXT,
    hostkey_sha256 TEXT,
    hostkey_confirmed_at TEXT,
    instance_marker TEXT,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
    revision INTEGER NOT NULL DEFAULT 0 CHECK(revision >= 0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK(
        (auth_kind = 'password' AND credential_ref IS NOT NULL AND identity_file IS NULL)
        OR
        (auth_kind = 'private_key' AND identity_file IS NOT NULL)
    ),
    CHECK(
        (hostkey_algorithm IS NULL AND hostkey_sha256 IS NULL AND hostkey_confirmed_at IS NULL)
        OR
        (hostkey_algorithm IS NOT NULL AND hostkey_sha256 IS NOT NULL AND hostkey_confirmed_at IS NOT NULL)
    )
);

CREATE TABLE autodl_preflight_attempt (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES remote_instance_profile(id),
    phase TEXT NOT NULL CHECK(phase IN ('host', 'training')),
    attempt_no INTEGER NOT NULL DEFAULT 1 CHECK(attempt_no >= 1),
    request_id TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL UNIQUE,
    input_fingerprint TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN (
        'queued', 'staging', 'running', 'succeeded', 'failed', 'remote_unknown'
    )),
    runner_sha256 TEXT NOT NULL,
    toolchain_lock_sha256 TEXT NOT NULL,
    remote_relpath TEXT NOT NULL,
    receipt_relpath TEXT,
    receipt_sha256 TEXT,
    exit_code INTEGER,
    error_code TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    started_at TEXT,
    finished_at TEXT,
    CHECK(
        (receipt_relpath IS NULL AND receipt_sha256 IS NULL)
        OR
        (receipt_relpath IS NOT NULL AND receipt_sha256 IS NOT NULL)
    )
);

CREATE INDEX idx_autodl_preflight_profile_created
ON autodl_preflight_attempt(profile_id, created_at DESC);
