CREATE TABLE mf0_local_gguf_smoke (
    id TEXT PRIMARY KEY,
    experiment_id TEXT NOT NULL REFERENCES mf0_training_experiment(id),
    artifact_id TEXT NOT NULL REFERENCES mf0_training_artifact(id),
    attempt_no INTEGER NOT NULL CHECK(attempt_no >= 1),
    state TEXT NOT NULL CHECK(state IN ('succeeded', 'failed')),
    llama_cli_path TEXT NOT NULL,
    llama_cli_sha256 TEXT NOT NULL CHECK(length(llama_cli_sha256) = 64),
    llama_cpp_revision TEXT NOT NULL CHECK(length(llama_cpp_revision) = 40),
    prompt TEXT NOT NULL,
    prompt_sha256 TEXT NOT NULL CHECK(length(prompt_sha256) = 64),
    seed INTEGER NOT NULL,
    token_count INTEGER NOT NULL CHECK(token_count BETWEEN 1 AND 256),
    command_json TEXT NOT NULL,
    exit_code INTEGER NOT NULL,
    stdout_relpath TEXT NOT NULL UNIQUE,
    stdout_sha256 TEXT NOT NULL CHECK(length(stdout_sha256) = 64),
    stderr_relpath TEXT NOT NULL UNIQUE,
    stderr_sha256 TEXT NOT NULL CHECK(length(stderr_sha256) = 64),
    model_sha256 TEXT NOT NULL CHECK(length(model_sha256) = 64),
    receipt_relpath TEXT NOT NULL UNIQUE,
    receipt_sha256 TEXT NOT NULL UNIQUE CHECK(length(receipt_sha256) = 64),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(experiment_id, attempt_no),
    CHECK((state = 'succeeded' AND exit_code = 0) OR (state = 'failed' AND exit_code <> 0))
);

CREATE INDEX idx_mf0_local_gguf_smoke_experiment
ON mf0_local_gguf_smoke(experiment_id, attempt_no DESC);

CREATE TRIGGER mf0_local_gguf_smoke_immutable
BEFORE UPDATE ON mf0_local_gguf_smoke
BEGIN
    SELECT RAISE(ABORT, 'mf0_local_gguf_smoke_immutable');
END;

CREATE TRIGGER mf0_local_gguf_smoke_no_delete
BEFORE DELETE ON mf0_local_gguf_smoke
BEGIN
    SELECT RAISE(ABORT, 'mf0_local_gguf_smoke_immutable');
END;

CREATE TRIGGER mf0_local_gguf_smoke_artifact_contract
BEFORE INSERT ON mf0_local_gguf_smoke
WHEN NOT EXISTS (
    SELECT 1
    FROM mf0_training_artifact AS artifact
    WHERE artifact.id = NEW.artifact_id
      AND artifact.experiment_id = NEW.experiment_id
      AND artifact.state = 'local_verified'
      AND artifact.kind = 'gguf_q4_k_m'
      AND artifact.format = 'gguf'
      AND artifact.quantization = 'Q4_K_M'
      AND artifact.role = 'merged'
      AND artifact.artifact_sha256 = NEW.model_sha256
)
BEGIN
    SELECT RAISE(ABORT, 'mf0_local_gguf_smoke_artifact_contract');
END;
