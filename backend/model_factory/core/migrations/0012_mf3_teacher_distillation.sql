-- MF-3 teacher distillation authority.  The existing mf_atom_* tables remain
-- the only candidate/evidence/human-review authority; this migration adds the
-- orchestration receipts around them.

-- SQLite cannot widen a CHECK constraint in place.  Rebuild the complete
-- mf_atom_* foreign-key family so the only semantic change is the additional
-- formal teacher_batch origin.  Existing rows and IDs are preserved.
DROP TRIGGER mf_atom_attempt_owner_insert;
DROP TRIGGER mf_atom_attempt_identity_immutable;
DROP TRIGGER mf_atom_attempt_no_delete;
DROP TRIGGER mf_atom_candidate_owner_insert;
DROP TRIGGER mf_atom_candidate_identity_immutable;
DROP TRIGGER mf_atom_candidate_review_transition;
DROP TRIGGER mf_atom_candidate_no_delete;
DROP TRIGGER mf_atom_binding_owner_insert;
DROP TRIGGER mf_atom_binding_immutable_update;
DROP TRIGGER mf_atom_binding_immutable_delete;
DROP TRIGGER mf_atom_decision_immutable_update;
DROP TRIGGER mf_atom_decision_immutable_delete;

ALTER TABLE mf_atom_decision RENAME TO mf_atom_decision_0011;
ALTER TABLE mf_atom_binding RENAME TO mf_atom_binding_0011;
ALTER TABLE mf_atom_candidate RENAME TO mf_atom_candidate_0011;
ALTER TABLE mf_atom_attempt RENAME TO mf_atom_attempt_0011;

DROP INDEX idx_mf_atom_decision_candidate;
DROP INDEX idx_mf_atom_binding_candidate;
DROP INDEX idx_mf_atom_candidate_attempt;
DROP INDEX idx_mf_atom_candidate_project_current;
DROP INDEX idx_mf_atom_attempt_chunk;
DROP INDEX idx_mf_atom_attempt_project;

CREATE TABLE mf_atom_attempt (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES mf_project(id),
    document_id TEXT NOT NULL REFERENCES mf_source_document(id),
    chunk_id TEXT NOT NULL REFERENCES mf_source_chunk(id),
    origin TEXT NOT NULL CHECK(origin IN ('manual', 'single_teacher_stub', 'teacher_batch')),
    model_ref TEXT NOT NULL DEFAULT '',
    raw_asset_relpath TEXT NOT NULL
        CHECK(raw_asset_relpath NOT LIKE '/%' AND raw_asset_relpath NOT LIKE '%:%'),
    raw_sha256 TEXT NOT NULL
        CHECK(length(raw_sha256) = 64 AND raw_sha256 NOT GLOB '*[^0-9a-f]*'),
    raw_byte_count INTEGER NOT NULL CHECK(raw_byte_count >= 0),
    parsed_asset_relpath TEXT
        CHECK(parsed_asset_relpath IS NULL OR
              (parsed_asset_relpath NOT LIKE '/%' AND parsed_asset_relpath NOT LIKE '%:%')),
    parsed_sha256 TEXT
        CHECK(parsed_sha256 IS NULL OR
              (length(parsed_sha256) = 64 AND parsed_sha256 NOT GLOB '*[^0-9a-f]*')),
    parsed_byte_count INTEGER CHECK(parsed_byte_count IS NULL OR parsed_byte_count >= 0),
    state TEXT NOT NULL CHECK(state IN ('raw', 'parse_failed', 'parsed', 'bound')),
    parse_error_code TEXT,
    parse_error_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK(
        (state = 'parse_failed' AND parse_error_code IS NOT NULL
         AND parsed_asset_relpath IS NULL AND parsed_sha256 IS NULL
         AND parsed_byte_count IS NULL)
        OR
        (state = 'raw' AND parse_error_code IS NULL
         AND parsed_asset_relpath IS NULL AND parsed_sha256 IS NULL
         AND parsed_byte_count IS NULL)
        OR
        (state IN ('parsed', 'bound') AND parse_error_code IS NULL
         AND parsed_asset_relpath IS NOT NULL AND parsed_sha256 IS NOT NULL
         AND parsed_byte_count IS NOT NULL)
    )
);

CREATE INDEX idx_mf_atom_attempt_project
ON mf_atom_attempt(project_id, created_at, id);
CREATE INDEX idx_mf_atom_attempt_chunk
ON mf_atom_attempt(chunk_id, created_at, id);

CREATE TABLE mf_atom_candidate (
    id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL REFERENCES mf_atom_attempt(id),
    project_id TEXT NOT NULL REFERENCES mf_project(id),
    document_id TEXT NOT NULL REFERENCES mf_source_document(id),
    chunk_id TEXT NOT NULL REFERENCES mf_source_chunk(id),
    root_id TEXT NOT NULL,
    parent_revision_id TEXT REFERENCES mf_atom_candidate(id),
    revision_no INTEGER NOT NULL CHECK(revision_no >= 1),
    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
    payload_asset_relpath TEXT NOT NULL
        CHECK(payload_asset_relpath NOT LIKE '/%' AND payload_asset_relpath NOT LIKE '%:%'),
    payload_sha256 TEXT NOT NULL
        CHECK(length(payload_sha256) = 64 AND payload_sha256 NOT GLOB '*[^0-9a-f]*'),
    payload_byte_count INTEGER NOT NULL CHECK(payload_byte_count > 0),
    binding_status TEXT NOT NULL
        CHECK(binding_status IN ('exact_unique', 'exact_ambiguous', 'not_found', 'manual')),
    review_state TEXT NOT NULL DEFAULT 'pending'
        CHECK(review_state IN ('pending', 'accepted', 'rejected')),
    review_revision INTEGER NOT NULL DEFAULT 1 CHECK(review_revision >= 1),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(root_id, revision_no)
);

CREATE INDEX idx_mf_atom_candidate_project_current
ON mf_atom_candidate(project_id, created_at, id);
CREATE INDEX idx_mf_atom_candidate_attempt
ON mf_atom_candidate(attempt_id, ordinal, revision_no);

CREATE TABLE mf_atom_binding (
    id TEXT PRIMARY KEY,
    candidate_id TEXT NOT NULL REFERENCES mf_atom_candidate(id),
    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
    paragraph_id TEXT NOT NULL REFERENCES mf_source_paragraph(id),
    char_start INTEGER NOT NULL CHECK(char_start >= 0),
    char_end INTEGER NOT NULL CHECK(char_end > char_start),
    quote_sha256 TEXT NOT NULL
        CHECK(length(quote_sha256) = 64 AND quote_sha256 NOT GLOB '*[^0-9a-f]*'),
    model_quote_sha256 TEXT NOT NULL
        CHECK(length(model_quote_sha256) = 64 AND model_quote_sha256 NOT GLOB '*[^0-9a-f]*'),
    method TEXT NOT NULL CHECK(method IN ('exact', 'manual')),
    score REAL NOT NULL CHECK(score >= 0.0 AND score <= 1.0),
    requires_human_selection INTEGER NOT NULL CHECK(requires_human_selection IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(candidate_id, ordinal)
);

CREATE INDEX idx_mf_atom_binding_candidate
ON mf_atom_binding(candidate_id, ordinal);

CREATE TABLE mf_atom_decision (
    id TEXT PRIMARY KEY,
    candidate_id TEXT NOT NULL REFERENCES mf_atom_candidate(id),
    decision TEXT NOT NULL CHECK(decision IN ('accepted', 'rejected', 'revoked')),
    reason TEXT NOT NULL DEFAULT '',
    authority_kind TEXT NOT NULL CHECK(authority_kind = 'human_local'),
    local_reviewer_ref TEXT NOT NULL CHECK(length(trim(local_reviewer_ref)) > 0),
    expected_review_revision INTEGER NOT NULL CHECK(expected_review_revision >= 1),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(candidate_id, expected_review_revision)
);

CREATE INDEX idx_mf_atom_decision_candidate
ON mf_atom_decision(candidate_id, created_at, id);

INSERT INTO mf_atom_attempt SELECT * FROM mf_atom_attempt_0011;
INSERT INTO mf_atom_candidate SELECT * FROM mf_atom_candidate_0011;
INSERT INTO mf_atom_binding SELECT * FROM mf_atom_binding_0011;
INSERT INTO mf_atom_decision SELECT * FROM mf_atom_decision_0011;

DROP TABLE mf_atom_decision_0011;
DROP TABLE mf_atom_binding_0011;
DROP TABLE mf_atom_candidate_0011;
DROP TABLE mf_atom_attempt_0011;

CREATE TRIGGER mf_atom_attempt_owner_insert
BEFORE INSERT ON mf_atom_attempt
WHEN NOT EXISTS (
    SELECT 1
    FROM mf_source_document d JOIN mf_source_chunk c ON c.document_id = d.id
    WHERE d.id = NEW.document_id AND d.project_id = NEW.project_id
      AND c.id = NEW.chunk_id AND c.document_id = NEW.document_id
)
BEGIN SELECT RAISE(ABORT, 'mf_atom_attempt_owner_mismatch'); END;

CREATE TRIGGER mf_atom_attempt_identity_immutable
BEFORE UPDATE OF project_id, document_id, chunk_id, origin,
                 raw_asset_relpath, raw_sha256, raw_byte_count
ON mf_atom_attempt
WHEN NEW.project_id != OLD.project_id OR NEW.document_id != OLD.document_id
  OR NEW.chunk_id != OLD.chunk_id OR NEW.origin != OLD.origin
  OR NEW.raw_asset_relpath != OLD.raw_asset_relpath OR NEW.raw_sha256 != OLD.raw_sha256
  OR NEW.raw_byte_count != OLD.raw_byte_count
BEGIN SELECT RAISE(ABORT, 'mf_atom_attempt_identity_immutable'); END;

CREATE TRIGGER mf_atom_attempt_no_delete
BEFORE DELETE ON mf_atom_attempt
BEGIN SELECT RAISE(ABORT, 'mf_atom_attempt_no_delete'); END;

CREATE TRIGGER mf_atom_candidate_owner_insert
BEFORE INSERT ON mf_atom_candidate
WHEN NOT EXISTS (
    SELECT 1 FROM mf_atom_attempt a
    WHERE a.id = NEW.attempt_id AND a.project_id = NEW.project_id
      AND a.document_id = NEW.document_id AND a.chunk_id = NEW.chunk_id
)
OR (NEW.parent_revision_id IS NULL AND NEW.revision_no != 1)
OR (
    NEW.parent_revision_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM mf_atom_candidate p
        WHERE p.id = NEW.parent_revision_id AND p.root_id = NEW.root_id
          AND p.attempt_id = NEW.attempt_id AND p.project_id = NEW.project_id
          AND p.document_id = NEW.document_id AND p.chunk_id = NEW.chunk_id
          AND p.revision_no + 1 = NEW.revision_no
    )
)
BEGIN SELECT RAISE(ABORT, 'mf_atom_candidate_owner_or_lineage_mismatch'); END;

CREATE TRIGGER mf_atom_candidate_identity_immutable
BEFORE UPDATE OF attempt_id, project_id, document_id, chunk_id, root_id,
                 parent_revision_id, revision_no, ordinal, payload_asset_relpath,
                 payload_sha256, payload_byte_count, binding_status
ON mf_atom_candidate
WHEN NEW.attempt_id != OLD.attempt_id OR NEW.project_id != OLD.project_id
  OR NEW.document_id != OLD.document_id OR NEW.chunk_id != OLD.chunk_id
  OR NEW.root_id != OLD.root_id OR NEW.parent_revision_id IS NOT OLD.parent_revision_id
  OR NEW.revision_no != OLD.revision_no OR NEW.ordinal != OLD.ordinal
  OR NEW.payload_asset_relpath != OLD.payload_asset_relpath
  OR NEW.payload_sha256 != OLD.payload_sha256
  OR NEW.payload_byte_count != OLD.payload_byte_count
  OR NEW.binding_status != OLD.binding_status
BEGIN SELECT RAISE(ABORT, 'mf_atom_candidate_identity_immutable'); END;

CREATE TRIGGER mf_atom_candidate_review_transition
BEFORE UPDATE OF review_state, review_revision ON mf_atom_candidate
WHEN NEW.review_revision != OLD.review_revision + 1
  OR NOT (
      (OLD.review_state = 'pending' AND NEW.review_state IN ('accepted', 'rejected'))
      OR (OLD.review_state IN ('accepted', 'rejected') AND NEW.review_state = 'pending')
  )
  OR NOT EXISTS (
      SELECT 1 FROM mf_atom_decision d
      WHERE d.candidate_id = OLD.id
        AND d.expected_review_revision = OLD.review_revision
        AND (
            (NEW.review_state = 'accepted' AND d.decision = 'accepted')
            OR (NEW.review_state = 'rejected' AND d.decision = 'rejected')
            OR (NEW.review_state = 'pending' AND d.decision = 'revoked')
        )
  )
BEGIN SELECT RAISE(ABORT, 'mf_atom_candidate_review_transition_invalid'); END;

CREATE TRIGGER mf_atom_candidate_no_delete
BEFORE DELETE ON mf_atom_candidate
BEGIN SELECT RAISE(ABORT, 'mf_atom_candidate_no_delete'); END;

CREATE TRIGGER mf_atom_binding_owner_insert
BEFORE INSERT ON mf_atom_binding
WHEN NOT EXISTS (
    SELECT 1
    FROM mf_atom_candidate c JOIN mf_source_paragraph p ON p.id = NEW.paragraph_id
    WHERE c.id = NEW.candidate_id AND p.document_id = c.document_id
      AND NEW.char_start >= p.char_start AND NEW.char_end <= p.char_end
)
BEGIN SELECT RAISE(ABORT, 'mf_atom_binding_owner_or_range_mismatch'); END;

CREATE TRIGGER mf_atom_binding_immutable_update
BEFORE UPDATE ON mf_atom_binding
BEGIN SELECT RAISE(ABORT, 'mf_atom_binding_immutable'); END;
CREATE TRIGGER mf_atom_binding_immutable_delete
BEFORE DELETE ON mf_atom_binding
BEGIN SELECT RAISE(ABORT, 'mf_atom_binding_immutable'); END;
CREATE TRIGGER mf_atom_decision_immutable_update
BEFORE UPDATE ON mf_atom_decision
BEGIN SELECT RAISE(ABORT, 'mf_atom_decision_immutable'); END;
CREATE TRIGGER mf_atom_decision_immutable_delete
BEFORE DELETE ON mf_atom_decision
BEGIN SELECT RAISE(ABORT, 'mf_atom_decision_immutable'); END;

-- Provider and immutable model discovery snapshots.
CREATE TABLE mf_provider_profile (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL CHECK(length(trim(name)) > 0),
    kind TEXT NOT NULL CHECK(kind IN ('openai', 'deepseek', 'openai_compatible', 'ollama')),
    deployment TEXT NOT NULL CHECK(deployment IN ('local', 'remote', 'autodl')),
    base_url TEXT NOT NULL,
    credential_ref TEXT NOT NULL DEFAULT '',
    config_json TEXT NOT NULL DEFAULT '{}',
    config_sha256 TEXT NOT NULL CHECK(length(config_sha256) = 64 AND config_sha256 NOT GLOB '*[^0-9a-f]*'),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE mf_provider_model_snapshot (
    id TEXT PRIMARY KEY,
    provider_profile_id TEXT NOT NULL REFERENCES mf_provider_profile(id),
    provider_revision INTEGER NOT NULL CHECK(provider_revision >= 1),
    resolved_base_url TEXT NOT NULL CHECK(length(trim(resolved_base_url)) > 0),
    models_json TEXT NOT NULL CHECK(
        json_valid(models_json) AND json_type(models_json) = 'array'
        AND json_array_length(models_json) >= 1
    ),
    models_sha256 TEXT NOT NULL
        CHECK(length(models_sha256) = 64 AND models_sha256 NOT GLOB '*[^0-9a-f]*'),
    raw_asset_relpath TEXT NOT NULL CHECK(raw_asset_relpath NOT LIKE '/%' AND raw_asset_relpath NOT LIKE '%:%'),
    raw_sha256 TEXT NOT NULL CHECK(length(raw_sha256) = 64 AND raw_sha256 NOT GLOB '*[^0-9a-f]*'),
    raw_byte_count INTEGER NOT NULL CHECK(raw_byte_count > 0),
    discovered_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(provider_profile_id, raw_sha256)
);

CREATE TABLE mf_teacher_profile (
    id TEXT PRIMARY KEY,
    provider_profile_id TEXT NOT NULL REFERENCES mf_provider_profile(id),
    model_snapshot_id TEXT NOT NULL REFERENCES mf_provider_model_snapshot(id),
    requested_model TEXT NOT NULL CHECK(length(trim(requested_model)) > 0),
    resolved_model TEXT NOT NULL CHECK(length(trim(resolved_model)) > 0),
    model_revision TEXT NOT NULL CHECK(length(trim(model_revision)) > 0),
    model_family TEXT NOT NULL CHECK(length(trim(model_family)) > 0),
    params_json TEXT NOT NULL,
    params_sha256 TEXT NOT NULL CHECK(length(params_sha256) = 64 AND params_sha256 NOT GLOB '*[^0-9a-f]*'),
    probe_receipt_sha256 TEXT CHECK(probe_receipt_sha256 IS NULL OR length(probe_receipt_sha256) = 64),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TRIGGER mf_provider_model_snapshot_owner_insert
BEFORE INSERT ON mf_provider_model_snapshot
WHEN NOT EXISTS (
    SELECT 1 FROM mf_provider_profile p
    WHERE p.id = NEW.provider_profile_id AND p.revision = NEW.provider_revision
)
BEGIN SELECT RAISE(ABORT, 'mf_provider_model_snapshot_owner_mismatch'); END;
CREATE TRIGGER mf_teacher_profile_owner_insert
BEFORE INSERT ON mf_teacher_profile
WHEN NOT EXISTS (
    SELECT 1 FROM mf_provider_model_snapshot s
    WHERE s.id = NEW.model_snapshot_id AND s.provider_profile_id = NEW.provider_profile_id
      AND EXISTS (
          SELECT 1 FROM json_each(s.models_json) m
          WHERE m.type = 'text' AND m.value = NEW.resolved_model
      )
)
BEGIN SELECT RAISE(ABORT, 'mf_teacher_profile_owner_mismatch'); END;

CREATE TRIGGER mf_provider_profile_update_guard
BEFORE UPDATE ON mf_provider_profile
WHEN NEW.id != OLD.id OR NEW.created_at != OLD.created_at
  OR NEW.revision != OLD.revision + 1
  OR NEW.updated_at = OLD.updated_at
BEGIN SELECT RAISE(ABORT, 'mf_provider_profile_update_invalid'); END;
CREATE TRIGGER mf_provider_profile_no_delete BEFORE DELETE ON mf_provider_profile
BEGIN SELECT RAISE(ABORT, 'mf_provider_profile_no_delete'); END;
CREATE TRIGGER mf_provider_model_snapshot_immutable_update BEFORE UPDATE ON mf_provider_model_snapshot
BEGIN SELECT RAISE(ABORT, 'mf_provider_model_snapshot_immutable'); END;
CREATE TRIGGER mf_provider_model_snapshot_immutable_delete BEFORE DELETE ON mf_provider_model_snapshot
BEGIN SELECT RAISE(ABORT, 'mf_provider_model_snapshot_immutable'); END;
CREATE TRIGGER mf_teacher_profile_immutable_update BEFORE UPDATE ON mf_teacher_profile
BEGIN SELECT RAISE(ABORT, 'mf_teacher_profile_immutable'); END;
CREATE TRIGGER mf_teacher_profile_immutable_delete BEFORE DELETE ON mf_teacher_profile
BEGIN SELECT RAISE(ABORT, 'mf_teacher_profile_immutable'); END;

CREATE TABLE mf_distillation_batch (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES mf_project(id),
    partition_plan_id TEXT NOT NULL REFERENCES mf_work_partition_plan(id),
    purpose TEXT NOT NULL CHECK(purpose IN ('train_candidate', 'validation_candidate')),
    dataset_scope_sha256 TEXT NOT NULL CHECK(length(dataset_scope_sha256) = 64),
    prompt_bundle_sha256 TEXT NOT NULL CHECK(length(prompt_bundle_sha256) = 64),
    schema_sha256 TEXT NOT NULL CHECK(length(schema_sha256) = 64),
    policy_sha256 TEXT NOT NULL CHECK(length(policy_sha256) = 64),
    validator_bundle_sha256 TEXT NOT NULL CHECK(length(validator_bundle_sha256) = 64),
    max_calls INTEGER NOT NULL CHECK(max_calls >= 1),
    max_input_tokens INTEGER NOT NULL CHECK(max_input_tokens >= 1),
    max_output_tokens INTEGER NOT NULL CHECK(max_output_tokens >= 1),
    max_cost_micros INTEGER NOT NULL CHECK(max_cost_micros >= 0),
    budget_currency TEXT NOT NULL CHECK(length(budget_currency) = 3),
    pricing_json TEXT NOT NULL CHECK(json_valid(pricing_json) AND json_type(pricing_json) = 'object'),
    pricing_snapshot_sha256 TEXT NOT NULL CHECK(length(pricing_snapshot_sha256) = 64),
    max_attempts_per_cell INTEGER NOT NULL CHECK(max_attempts_per_cell >= 1),
    state TEXT NOT NULL DEFAULT 'draft' CHECK(state IN (
        'draft', 'frozen', 'running', 'paused', 'completed', 'completed_with_errors',
        'budget_exhausted', 'cancelled', 'failed'
    )),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    ,CHECK(json_type(pricing_json, '$.currency') = 'text')
    ,CHECK(json_type(pricing_json, '$.input_cost_micros_per_million') = 'integer')
    ,CHECK(json_extract(pricing_json, '$.input_cost_micros_per_million') >= 0)
    ,CHECK(json_type(pricing_json, '$.output_cost_micros_per_million') = 'integer')
    ,CHECK(json_extract(pricing_json, '$.output_cost_micros_per_million') >= 0)
);

CREATE TRIGGER mf_distillation_batch_owner_insert
BEFORE INSERT ON mf_distillation_batch
WHEN NOT EXISTS (
    SELECT 1 FROM mf_work_partition_plan p
    WHERE p.id = NEW.partition_plan_id AND p.project_id = NEW.project_id AND p.state = 'frozen'
)
OR NOT EXISTS (
    SELECT 1 FROM mf_work_partition_assignment_snapshot a
    WHERE a.plan_id = NEW.partition_plan_id
      AND a.partition = CASE NEW.purpose
          WHEN 'train_candidate' THEN 'train'
          WHEN 'validation_candidate' THEN 'validation'
      END
)
OR json_extract(NEW.pricing_json, '$.currency') != NEW.budget_currency
BEGIN SELECT RAISE(ABORT, 'mf_distillation_batch_partition_mismatch'); END;

CREATE TABLE mf_teacher_role_binding (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES mf_distillation_batch(id),
    teacher_profile_id TEXT NOT NULL REFERENCES mf_teacher_profile(id),
    role TEXT NOT NULL CHECK(role IN (
        'candidate_generator', 'quote_verifier', 'classification_reviewer',
        'difficult_sample_generator', 'final_judge'
    )),
    prompt_id TEXT NOT NULL CHECK(length(trim(prompt_id)) > 0),
    prompt_sha256 TEXT NOT NULL CHECK(length(prompt_sha256) = 64),
    ordinal INTEGER NOT NULL CHECK(ordinal >= 1),
    required INTEGER NOT NULL DEFAULT 1 CHECK(required IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(batch_id, role, ordinal)
);

CREATE TRIGGER mf_teacher_role_binding_insert_guard
BEFORE INSERT ON mf_teacher_role_binding
WHEN NOT EXISTS (
    SELECT 1 FROM mf_distillation_batch b JOIN mf_teacher_profile t ON t.id = NEW.teacher_profile_id
    WHERE b.id = NEW.batch_id AND b.state = 'draft' AND t.enabled = 1
)
BEGIN SELECT RAISE(ABORT, 'mf_teacher_role_binding_owner_or_state_invalid'); END;
CREATE TRIGGER mf_teacher_role_binding_immutable_update BEFORE UPDATE ON mf_teacher_role_binding
BEGIN SELECT RAISE(ABORT, 'mf_teacher_role_binding_immutable'); END;
CREATE TRIGGER mf_teacher_role_binding_immutable_delete BEFORE DELETE ON mf_teacher_role_binding
BEGIN SELECT RAISE(ABORT, 'mf_teacher_role_binding_immutable'); END;

CREATE TRIGGER mf_distillation_batch_transition
BEFORE UPDATE ON mf_distillation_batch
WHEN NEW.revision != OLD.revision + 1
  OR NEW.updated_at = OLD.updated_at
  OR NEW.id != OLD.id OR NEW.project_id != OLD.project_id
  OR NEW.partition_plan_id != OLD.partition_plan_id OR NEW.purpose != OLD.purpose
  OR NEW.dataset_scope_sha256 != OLD.dataset_scope_sha256
  OR NEW.prompt_bundle_sha256 != OLD.prompt_bundle_sha256
  OR NEW.schema_sha256 != OLD.schema_sha256 OR NEW.policy_sha256 != OLD.policy_sha256
  OR NEW.validator_bundle_sha256 != OLD.validator_bundle_sha256
  OR NEW.max_calls != OLD.max_calls OR NEW.max_input_tokens != OLD.max_input_tokens
  OR NEW.max_output_tokens != OLD.max_output_tokens OR NEW.max_cost_micros != OLD.max_cost_micros
  OR NEW.budget_currency != OLD.budget_currency
  OR NEW.pricing_json != OLD.pricing_json
  OR NEW.pricing_snapshot_sha256 != OLD.pricing_snapshot_sha256
  OR NEW.max_attempts_per_cell != OLD.max_attempts_per_cell
  OR NEW.created_at != OLD.created_at
  OR NOT (
      (OLD.state = 'draft' AND NEW.state IN ('frozen', 'cancelled'))
      OR (OLD.state = 'frozen' AND NEW.state IN ('running', 'cancelled'))
      OR (OLD.state = 'running' AND NEW.state IN (
          'paused', 'completed', 'completed_with_errors', 'budget_exhausted', 'cancelled', 'failed'
      ))
      OR (OLD.state = 'paused' AND NEW.state IN (
          'running', 'completed', 'completed_with_errors', 'cancelled', 'failed'
      ))
  )
BEGIN SELECT RAISE(ABORT, 'mf_distillation_batch_transition_invalid'); END;

CREATE TRIGGER mf_distillation_batch_freeze_roles
BEFORE UPDATE OF state ON mf_distillation_batch
WHEN OLD.state = 'draft' AND NEW.state = 'frozen' AND (
    NOT EXISTS (SELECT 1 FROM mf_teacher_role_binding r WHERE r.batch_id = OLD.id AND r.role = 'candidate_generator' AND r.required = 1)
    OR NOT EXISTS (SELECT 1 FROM mf_teacher_role_binding r WHERE r.batch_id = OLD.id AND r.role = 'quote_verifier' AND r.required = 1)
    OR NOT EXISTS (SELECT 1 FROM mf_teacher_role_binding r WHERE r.batch_id = OLD.id AND r.role = 'classification_reviewer' AND r.required = 1)
    OR NOT EXISTS (SELECT 1 FROM mf_teacher_role_binding r WHERE r.batch_id = OLD.id AND r.role = 'final_judge' AND r.required = 1)
    OR NOT EXISTS (
        SELECT 1
        FROM mf_teacher_role_binding g
        JOIN mf_teacher_profile gt ON gt.id = g.teacher_profile_id
        JOIN mf_teacher_role_binding r ON r.batch_id = g.batch_id AND r.role IN ('quote_verifier', 'classification_reviewer', 'final_judge')
        JOIN mf_teacher_profile rt ON rt.id = r.teacher_profile_id
        WHERE g.batch_id = OLD.id AND g.role = 'candidate_generator'
          AND gt.model_family != rt.model_family
    )
)
BEGIN SELECT RAISE(ABORT, 'mf_distillation_batch_role_matrix_incomplete'); END;

-- Immutable completion authority: one row is one required generator x chunk cell.
CREATE TABLE mf_distillation_batch_chunk (
    batch_id TEXT NOT NULL REFERENCES mf_distillation_batch(id),
    chunk_id TEXT NOT NULL REFERENCES mf_source_chunk(id),
    generator_role_binding_id TEXT NOT NULL REFERENCES mf_teacher_role_binding(id),
    ordinal INTEGER NOT NULL CHECK(ordinal >= 1),
    source_sha256 TEXT NOT NULL CHECK(length(source_sha256) = 64),
    chunk_plan_sha256 TEXT NOT NULL CHECK(length(chunk_plan_sha256) = 64),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY(batch_id, chunk_id, generator_role_binding_id),
    UNIQUE(batch_id, ordinal)
);
CREATE TRIGGER mf_distillation_batch_chunk_owner_insert
BEFORE INSERT ON mf_distillation_batch_chunk
WHEN NOT EXISTS (
    SELECT 1
    FROM mf_distillation_batch b
    JOIN mf_teacher_role_binding r ON r.id = NEW.generator_role_binding_id
    JOIN mf_source_chunk c ON c.id = NEW.chunk_id
    JOIN mf_source_document d ON d.id = c.document_id
    JOIN mf_work_partition_assignment_snapshot a
      ON a.plan_id = b.partition_plan_id AND a.work_id = d.work_id
    WHERE b.id = NEW.batch_id AND b.state IN ('draft', 'frozen')
      AND r.batch_id = b.id AND r.role IN ('candidate_generator', 'difficult_sample_generator')
      AND r.required = 1 AND d.project_id = b.project_id
      AND NEW.source_sha256 = d.canonical_sha256
      AND ((b.purpose = 'train_candidate' AND a.partition = 'train')
           OR (b.purpose = 'validation_candidate' AND a.partition = 'validation'))
)
BEGIN SELECT RAISE(ABORT, 'mf_distillation_batch_chunk_owner_mismatch'); END;
CREATE TRIGGER mf_distillation_batch_freeze_materialize_chunks
AFTER UPDATE OF state ON mf_distillation_batch
WHEN OLD.state = 'draft' AND NEW.state = 'frozen'
BEGIN
    INSERT INTO mf_distillation_batch_chunk(
        batch_id, chunk_id, generator_role_binding_id, ordinal,
        source_sha256, chunk_plan_sha256
    )
    SELECT NEW.id, c.id, r.id,
           row_number() OVER (ORDER BY d.id, c.ordinal, c.id, r.ordinal, r.id),
           d.canonical_sha256, c.source_slice_sha256
    FROM mf_source_chunk c
    JOIN mf_source_document d ON d.id = c.document_id
    JOIN mf_work_partition_assignment_snapshot a
      ON a.plan_id = NEW.partition_plan_id AND a.work_id = d.work_id
    JOIN mf_teacher_role_binding r ON r.batch_id = NEW.id
    WHERE d.project_id = NEW.project_id AND r.required = 1
      AND r.role IN ('candidate_generator', 'difficult_sample_generator')
      AND ((NEW.purpose = 'train_candidate' AND a.partition = 'train')
           OR (NEW.purpose = 'validation_candidate' AND a.partition = 'validation'));
END;
CREATE TRIGGER mf_distillation_batch_chunk_immutable_update BEFORE UPDATE ON mf_distillation_batch_chunk
BEGIN SELECT RAISE(ABORT, 'mf_distillation_batch_chunk_immutable'); END;
CREATE TRIGGER mf_distillation_batch_chunk_immutable_delete BEFORE DELETE ON mf_distillation_batch_chunk
BEGIN SELECT RAISE(ABORT, 'mf_distillation_batch_chunk_immutable'); END;

CREATE TRIGGER mf_distillation_batch_no_delete BEFORE DELETE ON mf_distillation_batch
BEGIN SELECT RAISE(ABORT, 'mf_distillation_batch_no_delete'); END;

CREATE TABLE mf_distillation_attempt (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES mf_distillation_batch(id),
    role_binding_id TEXT NOT NULL REFERENCES mf_teacher_role_binding(id),
    teacher_profile_id TEXT NOT NULL REFERENCES mf_teacher_profile(id),
    chunk_id TEXT NOT NULL REFERENCES mf_source_chunk(id),
    attempt_no INTEGER NOT NULL CHECK(attempt_no >= 1),
    retry_of_attempt_id TEXT REFERENCES mf_distillation_attempt(id),
    review_unit_id TEXT REFERENCES mf_cross_review_unit(id),
    request_id TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN (
        'queued', 'reserved', 'running', 'succeeded', 'failed', 'outcome_unknown', 'cancelled'
    )),
    parse_status TEXT NOT NULL DEFAULT 'not_run' CHECK(parse_status IN ('not_run', 'passed', 'failed')),
    validation_status TEXT NOT NULL DEFAULT 'not_run' CHECK(validation_status IN ('not_run', 'passed', 'failed')),
    failure_stage TEXT,
    error_code TEXT,
    provider_request_id TEXT,
    request_asset_relpath TEXT NOT NULL CHECK(request_asset_relpath NOT LIKE '/%' AND request_asset_relpath NOT LIKE '%:%'),
    request_sha256 TEXT NOT NULL CHECK(length(request_sha256) = 64),
    request_byte_count INTEGER NOT NULL CHECK(request_byte_count > 0),
    raw_asset_relpath TEXT CHECK(raw_asset_relpath IS NULL OR (raw_asset_relpath NOT LIKE '/%' AND raw_asset_relpath NOT LIKE '%:%')),
    raw_sha256 TEXT CHECK(raw_sha256 IS NULL OR length(raw_sha256) = 64),
    raw_byte_count INTEGER CHECK(raw_byte_count IS NULL OR raw_byte_count >= 0),
    parsed_asset_relpath TEXT CHECK(parsed_asset_relpath IS NULL OR (parsed_asset_relpath NOT LIKE '/%' AND parsed_asset_relpath NOT LIKE '%:%')),
    parsed_sha256 TEXT CHECK(parsed_sha256 IS NULL OR length(parsed_sha256) = 64),
    parsed_byte_count INTEGER CHECK(parsed_byte_count IS NULL OR parsed_byte_count >= 0),
    filtered_asset_relpath TEXT CHECK(filtered_asset_relpath IS NULL OR (filtered_asset_relpath NOT LIKE '/%' AND filtered_asset_relpath NOT LIKE '%:%')),
    filtered_sha256 TEXT CHECK(filtered_sha256 IS NULL OR length(filtered_sha256) = 64),
    filtered_byte_count INTEGER CHECK(filtered_byte_count IS NULL OR filtered_byte_count >= 0),
    resolved_model TEXT NOT NULL,
    model_revision TEXT NOT NULL,
    source_sha256 TEXT NOT NULL CHECK(length(source_sha256) = 64),
    chunk_plan_sha256 TEXT NOT NULL CHECK(length(chunk_plan_sha256) = 64),
    prompt_sha256 TEXT NOT NULL CHECK(length(prompt_sha256) = 64),
    schema_sha256 TEXT NOT NULL CHECK(length(schema_sha256) = 64),
    params_sha256 TEXT NOT NULL CHECK(length(params_sha256) = 64),
    input_tokens INTEGER CHECK(input_tokens IS NULL OR input_tokens >= 0),
    output_tokens INTEGER CHECK(output_tokens IS NULL OR output_tokens >= 0),
    cost_micros INTEGER CHECK(cost_micros IS NULL OR cost_micros >= 0),
    cost_currency TEXT CHECK(cost_currency IS NULL OR length(cost_currency) = 3),
    latency_ms INTEGER CHECK(latency_ms IS NULL OR latency_ms >= 0),
    error_asset_relpath TEXT CHECK(error_asset_relpath IS NULL OR (error_asset_relpath NOT LIKE '/%' AND error_asset_relpath NOT LIKE '%:%')),
    error_sha256 TEXT CHECK(error_sha256 IS NULL OR length(error_sha256) = 64),
    error_byte_count INTEGER CHECK(error_byte_count IS NULL OR error_byte_count > 0),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    started_at TEXT,
    finished_at TEXT,
    CHECK(
        (raw_asset_relpath IS NULL AND raw_sha256 IS NULL AND raw_byte_count IS NULL)
        OR (raw_asset_relpath IS NOT NULL AND raw_sha256 IS NOT NULL AND raw_byte_count IS NOT NULL)
    ),
    CHECK(
        (parsed_asset_relpath IS NULL AND parsed_sha256 IS NULL AND parsed_byte_count IS NULL)
        OR (parsed_asset_relpath IS NOT NULL AND parsed_sha256 IS NOT NULL AND parsed_byte_count IS NOT NULL)
    ),
    CHECK(
        (filtered_asset_relpath IS NULL AND filtered_sha256 IS NULL AND filtered_byte_count IS NULL)
        OR (filtered_asset_relpath IS NOT NULL AND filtered_sha256 IS NOT NULL AND filtered_byte_count IS NOT NULL)
    ),
    CHECK(
        (error_asset_relpath IS NULL AND error_sha256 IS NULL AND error_byte_count IS NULL)
        OR (error_asset_relpath IS NOT NULL AND error_sha256 IS NOT NULL AND error_byte_count IS NOT NULL)
    ),
    CHECK(
        (state = 'succeeded' AND raw_asset_relpath IS NOT NULL AND raw_sha256 IS NOT NULL
         AND raw_byte_count IS NOT NULL
         AND parsed_asset_relpath IS NOT NULL AND filtered_asset_relpath IS NOT NULL
         AND parse_status = 'passed' AND validation_status = 'passed'
         AND error_code IS NULL AND failure_stage IS NULL AND finished_at IS NOT NULL)
        OR state != 'succeeded'
    ),
    CHECK(
        (state IN ('failed', 'outcome_unknown', 'cancelled') AND finished_at IS NOT NULL)
        OR state NOT IN ('failed', 'outcome_unknown', 'cancelled')
    )
);

CREATE INDEX idx_mf_distillation_attempt_batch
ON mf_distillation_attempt(batch_id, state, chunk_id, id);
CREATE UNIQUE INDEX idx_mf_distillation_attempt_generator_cell
ON mf_distillation_attempt(batch_id, role_binding_id, chunk_id, attempt_no)
WHERE review_unit_id IS NULL;
CREATE UNIQUE INDEX idx_mf_distillation_attempt_reviewer_cell
ON mf_distillation_attempt(batch_id, role_binding_id, review_unit_id, attempt_no)
WHERE review_unit_id IS NOT NULL;

CREATE TRIGGER mf_distillation_attempt_owner_insert
BEFORE INSERT ON mf_distillation_attempt
WHEN NOT EXISTS (
    SELECT 1
    FROM mf_distillation_batch b
    JOIN mf_teacher_role_binding r ON r.id = NEW.role_binding_id
    JOIN mf_teacher_profile t ON t.id = r.teacher_profile_id
    JOIN mf_source_chunk c ON c.id = NEW.chunk_id
    JOIN mf_source_document d ON d.id = c.document_id
    JOIN mf_work_partition_assignment_snapshot a
      ON a.plan_id = b.partition_plan_id AND a.work_id = d.work_id
    WHERE b.id = NEW.batch_id AND b.state = 'running' AND r.batch_id = b.id
      AND r.teacher_profile_id = NEW.teacher_profile_id
      AND NEW.attempt_no <= b.max_attempts_per_cell
      AND d.project_id = b.project_id
      AND NEW.resolved_model = t.resolved_model
      AND NEW.model_revision = t.model_revision
      AND NEW.params_sha256 = t.params_sha256
      AND NEW.prompt_sha256 = r.prompt_sha256
      AND NEW.schema_sha256 = b.schema_sha256
      AND NEW.source_sha256 = d.canonical_sha256
      AND (
          (b.purpose = 'train_candidate' AND a.partition = 'train')
          OR (b.purpose = 'validation_candidate' AND a.partition = 'validation')
      )
      AND (
          (r.role IN ('candidate_generator', 'difficult_sample_generator')
           AND NEW.review_unit_id IS NULL
           AND EXISTS (
               SELECT 1 FROM mf_distillation_batch_chunk cell
               WHERE cell.batch_id = NEW.batch_id AND cell.chunk_id = NEW.chunk_id
                 AND cell.generator_role_binding_id = NEW.role_binding_id
           ))
          OR
          (r.role IN ('quote_verifier', 'classification_reviewer', 'final_judge')
           AND (NEW.review_unit_id IS NULL OR EXISTS (
               SELECT 1 FROM mf_cross_review_unit u
               JOIN mf_atom_candidate ac ON ac.id = u.target_candidate_id
               WHERE u.id = NEW.review_unit_id AND u.batch_id = NEW.batch_id
                 AND ac.chunk_id = NEW.chunk_id
           )))
      )
)
OR (
    NEW.retry_of_attempt_id IS NULL AND NEW.attempt_no != 1
)
OR (
    NEW.retry_of_attempt_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM mf_distillation_attempt p
        WHERE p.id = NEW.retry_of_attempt_id AND p.batch_id = NEW.batch_id
          AND p.role_binding_id = NEW.role_binding_id AND p.chunk_id = NEW.chunk_id
          AND p.review_unit_id IS NEW.review_unit_id
          AND p.attempt_no + 1 = NEW.attempt_no
          AND p.state IN ('failed', 'cancelled')
    )
)
BEGIN SELECT RAISE(ABORT, 'mf_distillation_attempt_owner_or_retry_invalid'); END;

CREATE TRIGGER mf_distillation_attempt_transition
BEFORE UPDATE ON mf_distillation_attempt
WHEN NEW.revision != OLD.revision + 1
  OR NEW.id != OLD.id OR NEW.batch_id != OLD.batch_id
  OR NEW.role_binding_id != OLD.role_binding_id OR NEW.teacher_profile_id != OLD.teacher_profile_id
  OR NEW.chunk_id != OLD.chunk_id OR NEW.attempt_no != OLD.attempt_no
  OR NEW.retry_of_attempt_id IS NOT OLD.retry_of_attempt_id
  OR NEW.review_unit_id IS NOT OLD.review_unit_id OR NEW.request_id != OLD.request_id
  OR NEW.request_asset_relpath != OLD.request_asset_relpath OR NEW.request_sha256 != OLD.request_sha256
  OR NEW.request_byte_count != OLD.request_byte_count OR NEW.resolved_model != OLD.resolved_model
  OR NEW.model_revision != OLD.model_revision OR NEW.source_sha256 != OLD.source_sha256
  OR NEW.chunk_plan_sha256 != OLD.chunk_plan_sha256 OR NEW.prompt_sha256 != OLD.prompt_sha256
  OR NEW.schema_sha256 != OLD.schema_sha256 OR NEW.params_sha256 != OLD.params_sha256
  OR (
      OLD.state = 'reserved' AND NEW.state = 'running'
      AND NOT EXISTS (
          SELECT 1 FROM mf_distillation_budget_event e
          WHERE e.attempt_id = OLD.id AND e.event = 'reserve'
      )
  )
  OR NOT (
      (OLD.state = 'queued' AND NEW.state IN ('reserved', 'cancelled'))
      OR (OLD.state = 'reserved' AND NEW.state IN ('running', 'failed', 'cancelled'))
      OR (OLD.state = 'running' AND NEW.state = 'running')
      OR (OLD.state = 'running' AND NEW.state IN ('succeeded', 'failed', 'outcome_unknown'))
      OR (OLD.state = 'outcome_unknown' AND NEW.state = 'succeeded')
      OR (OLD.state = 'outcome_unknown' AND NEW.state = 'failed'
          AND NEW.failure_stage = 'outcome_reconciliation'
          AND NEW.error_code = 'outcome_confirmed_failed')
  )
BEGIN SELECT RAISE(ABORT, 'mf_distillation_attempt_transition_invalid'); END;

CREATE TRIGGER mf_distillation_attempt_no_delete BEFORE DELETE ON mf_distillation_attempt
BEGIN SELECT RAISE(ABORT, 'mf_distillation_attempt_no_delete'); END;

CREATE TABLE mf_distillation_budget_event (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES mf_distillation_batch(id),
    attempt_id TEXT NOT NULL REFERENCES mf_distillation_attempt(id),
    event TEXT NOT NULL CHECK(event IN ('reserve', 'settle', 'release')),
    calls INTEGER NOT NULL CHECK(calls IN (0, 1)),
    input_tokens INTEGER NOT NULL CHECK(input_tokens >= 0),
    output_tokens INTEGER NOT NULL CHECK(output_tokens >= 0),
    cost_micros INTEGER NOT NULL CHECK(cost_micros >= 0),
    currency TEXT NOT NULL CHECK(length(currency) = 3),
    pricing_snapshot_sha256 TEXT NOT NULL CHECK(length(pricing_snapshot_sha256) = 64),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(attempt_id, event)
);

CREATE TRIGGER mf_distillation_budget_event_guard
BEFORE INSERT ON mf_distillation_budget_event
WHEN NOT EXISTS (
    SELECT 1 FROM mf_distillation_attempt a JOIN mf_distillation_batch b ON b.id = a.batch_id
    WHERE a.id = NEW.attempt_id AND a.batch_id = NEW.batch_id
      AND b.budget_currency = NEW.currency
      AND b.pricing_snapshot_sha256 = NEW.pricing_snapshot_sha256
      AND (
          (NEW.event = 'reserve' AND a.state IN ('reserved', 'running'))
          OR (NEW.event = 'settle' AND a.state IN ('succeeded', 'failed', 'outcome_unknown'))
          OR (NEW.event = 'release' AND (
              a.state = 'cancelled'
              OR (a.state = 'failed' AND a.failure_stage = 'outcome_reconciliation'
                  AND a.error_code = 'outcome_confirmed_failed')
          ))
      )
)
OR (NEW.event = 'reserve' AND EXISTS (
    SELECT 1 FROM mf_distillation_budget_event e WHERE e.attempt_id = NEW.attempt_id
))
OR (NEW.event = 'reserve' AND NEW.calls != 1)
OR (NEW.event = 'settle' AND NEW.calls != 1)
OR (NEW.event = 'release' AND NEW.calls NOT IN (0, 1))
OR (NEW.event IN ('settle', 'release') AND NOT EXISTS (
    SELECT 1 FROM mf_distillation_budget_event r
    WHERE r.attempt_id = NEW.attempt_id AND r.event = 'reserve'
))
OR (NEW.event IN ('settle', 'release') AND EXISTS (
    SELECT 1 FROM mf_distillation_budget_event terminal
    WHERE terminal.attempt_id = NEW.attempt_id AND terminal.event IN ('settle', 'release')
))
OR (NEW.event = 'settle' AND EXISTS (
    SELECT 1 FROM mf_distillation_budget_event r
    WHERE r.attempt_id = NEW.attempt_id AND r.event = 'reserve'
      AND (NEW.calls > r.calls OR NEW.input_tokens > r.input_tokens
           OR NEW.output_tokens > r.output_tokens OR NEW.cost_micros > r.cost_micros)
))
OR (NEW.event = 'reserve' AND EXISTS (
    SELECT 1 FROM mf_distillation_batch b WHERE b.id = NEW.batch_id AND (
        COALESCE((
            SELECT sum(CASE
                WHEN e.event = 'settle' THEN e.calls
                WHEN e.event = 'reserve' AND NOT EXISTS (
                    SELECT 1 FROM mf_distillation_budget_event t
                    WHERE t.attempt_id = e.attempt_id AND t.event IN ('settle', 'release')
                ) THEN e.calls ELSE 0 END)
            FROM mf_distillation_budget_event e WHERE e.batch_id = NEW.batch_id
        ), 0) + NEW.calls > b.max_calls
        OR COALESCE((
            SELECT sum(CASE
                WHEN e.event = 'settle' THEN e.input_tokens
                WHEN e.event = 'reserve' AND NOT EXISTS (
                    SELECT 1 FROM mf_distillation_budget_event t
                    WHERE t.attempt_id = e.attempt_id AND t.event IN ('settle', 'release')
                ) THEN e.input_tokens ELSE 0 END)
            FROM mf_distillation_budget_event e WHERE e.batch_id = NEW.batch_id
        ), 0) + NEW.input_tokens > b.max_input_tokens
        OR COALESCE((
            SELECT sum(CASE
                WHEN e.event = 'settle' THEN e.output_tokens
                WHEN e.event = 'reserve' AND NOT EXISTS (
                    SELECT 1 FROM mf_distillation_budget_event t
                    WHERE t.attempt_id = e.attempt_id AND t.event IN ('settle', 'release')
                ) THEN e.output_tokens ELSE 0 END)
            FROM mf_distillation_budget_event e WHERE e.batch_id = NEW.batch_id
        ), 0) + NEW.output_tokens > b.max_output_tokens
        OR COALESCE((
            SELECT sum(CASE
                WHEN e.event = 'settle' THEN e.cost_micros
                WHEN e.event = 'reserve' AND NOT EXISTS (
                    SELECT 1 FROM mf_distillation_budget_event t
                    WHERE t.attempt_id = e.attempt_id AND t.event IN ('settle', 'release')
                ) THEN e.cost_micros ELSE 0 END)
            FROM mf_distillation_budget_event e WHERE e.batch_id = NEW.batch_id
        ), 0) + NEW.cost_micros > b.max_cost_micros
    )
))
BEGIN SELECT RAISE(ABORT, 'mf_distillation_budget_event_owner_or_limit_invalid'); END;

CREATE TRIGGER mf_distillation_budget_event_immutable_update BEFORE UPDATE ON mf_distillation_budget_event
BEGIN SELECT RAISE(ABORT, 'mf_distillation_budget_event_immutable'); END;
CREATE TRIGGER mf_distillation_budget_event_immutable_delete BEFORE DELETE ON mf_distillation_budget_event
BEGIN SELECT RAISE(ABORT, 'mf_distillation_budget_event_immutable'); END;

CREATE TABLE mf_distillation_attempt_atom_attempt (
    distillation_attempt_id TEXT PRIMARY KEY REFERENCES mf_distillation_attempt(id),
    atom_attempt_id TEXT NOT NULL UNIQUE REFERENCES mf_atom_attempt(id),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TRIGGER mf_distillation_attempt_atom_owner_insert
BEFORE INSERT ON mf_distillation_attempt_atom_attempt
WHEN NOT EXISTS (
    SELECT 1
    FROM mf_distillation_attempt da
    JOIN mf_teacher_role_binding rb ON rb.id = da.role_binding_id
    JOIN mf_distillation_batch b ON b.id = da.batch_id
    JOIN mf_source_chunk c ON c.id = da.chunk_id
    JOIN mf_atom_attempt aa ON aa.id = NEW.atom_attempt_id
    WHERE da.id = NEW.distillation_attempt_id AND da.state = 'running'
      AND rb.role IN ('candidate_generator', 'difficult_sample_generator')
      AND aa.origin = 'teacher_batch' AND aa.project_id = b.project_id
      AND aa.chunk_id = da.chunk_id AND aa.document_id = c.document_id
      AND aa.raw_sha256 = da.filtered_sha256
      AND aa.parsed_sha256 = da.filtered_sha256
      AND aa.model_ref = da.resolved_model
)
BEGIN SELECT RAISE(ABORT, 'mf_distillation_attempt_atom_owner_mismatch'); END;
CREATE TRIGGER mf_distillation_attempt_atom_success_guard
BEFORE UPDATE OF state ON mf_distillation_attempt
WHEN NEW.state = 'succeeded'
AND EXISTS (
    SELECT 1 FROM mf_teacher_role_binding r
    WHERE r.id = OLD.role_binding_id
      AND r.role IN ('candidate_generator', 'difficult_sample_generator')
)
AND NOT EXISTS (
    SELECT 1 FROM mf_distillation_attempt_atom_attempt l
    WHERE l.distillation_attempt_id = OLD.id
)
BEGIN SELECT RAISE(ABORT, 'mf_distillation_attempt_success_without_atom_link'); END;
CREATE TRIGGER mf_distillation_attempt_atom_immutable_update BEFORE UPDATE ON mf_distillation_attempt_atom_attempt
BEGIN SELECT RAISE(ABORT, 'mf_distillation_attempt_atom_immutable'); END;
CREATE TRIGGER mf_distillation_attempt_atom_immutable_delete BEFORE DELETE ON mf_distillation_attempt_atom_attempt
BEGIN SELECT RAISE(ABORT, 'mf_distillation_attempt_atom_immutable'); END;

CREATE TABLE mf_distillation_validator_receipt (
    id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL REFERENCES mf_distillation_attempt(id),
    candidate_id TEXT REFERENCES mf_atom_candidate(id),
    validator TEXT NOT NULL CHECK(length(trim(validator)) > 0),
    version TEXT NOT NULL CHECK(length(trim(version)) > 0),
    input_sha256 TEXT NOT NULL CHECK(length(input_sha256) = 64),
    result TEXT NOT NULL CHECK(result IN ('passed', 'failed')),
    report_asset_relpath TEXT NOT NULL CHECK(report_asset_relpath NOT LIKE '/%' AND report_asset_relpath NOT LIKE '%:%'),
    report_sha256 TEXT NOT NULL CHECK(length(report_sha256) = 64),
    report_byte_count INTEGER NOT NULL CHECK(report_byte_count > 0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(attempt_id, candidate_id, validator, version, input_sha256)
);

CREATE TRIGGER mf_distillation_validator_receipt_owner_insert
BEFORE INSERT ON mf_distillation_validator_receipt
WHEN NOT EXISTS (
    SELECT 1 FROM mf_distillation_attempt a
    WHERE a.id = NEW.attempt_id AND a.state IN ('running', 'succeeded')
      AND NEW.input_sha256 IN (
          a.request_sha256, a.raw_sha256, a.parsed_sha256, a.filtered_sha256
      )
)
OR (NEW.candidate_id IS NOT NULL AND NOT EXISTS (
    SELECT 1
    FROM mf_atom_candidate c
    JOIN mf_distillation_attempt_atom_attempt l ON l.atom_attempt_id = c.attempt_id
    WHERE c.id = NEW.candidate_id AND l.distillation_attempt_id = NEW.attempt_id
))
BEGIN SELECT RAISE(ABORT, 'mf_distillation_validator_receipt_owner_mismatch'); END;
CREATE TRIGGER mf_distillation_validator_receipt_immutable_update BEFORE UPDATE ON mf_distillation_validator_receipt
BEGIN SELECT RAISE(ABORT, 'mf_distillation_validator_receipt_immutable'); END;
CREATE TRIGGER mf_distillation_validator_receipt_immutable_delete BEFORE DELETE ON mf_distillation_validator_receipt
BEGIN SELECT RAISE(ABORT, 'mf_distillation_validator_receipt_immutable'); END;

CREATE TABLE mf_cross_review_unit (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES mf_distillation_batch(id),
    target_candidate_id TEXT NOT NULL REFERENCES mf_atom_candidate(id),
    state TEXT NOT NULL DEFAULT 'awaiting_primary' CHECK(state IN (
        'awaiting_primary', 'deterministic_checked', 'awaiting_quote_review',
        'awaiting_classification_review', 'awaiting_judge', 'risk_scored',
        'ready_for_human', 'cancelled', 'failed'
    )),
    risk TEXT CHECK(risk IS NULL OR risk IN ('low', 'medium', 'high')),
    risk_reasons_json TEXT NOT NULL DEFAULT '[]',
    policy_sha256 TEXT NOT NULL CHECK(length(policy_sha256) = 64),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(batch_id, target_candidate_id),
    CHECK((state IN ('risk_scored', 'ready_for_human') AND risk IS NOT NULL) OR
          (state NOT IN ('risk_scored', 'ready_for_human') AND risk IS NULL))
);

CREATE TRIGGER mf_cross_review_unit_owner_insert
BEFORE INSERT ON mf_cross_review_unit
WHEN NOT EXISTS (
    SELECT 1
    FROM mf_atom_candidate c
    JOIN mf_distillation_attempt_atom_attempt l ON l.atom_attempt_id = c.attempt_id
    JOIN mf_distillation_attempt a ON a.id = l.distillation_attempt_id
    WHERE c.id = NEW.target_candidate_id AND a.batch_id = NEW.batch_id
)
BEGIN SELECT RAISE(ABORT, 'mf_cross_review_unit_owner_mismatch'); END;

CREATE TRIGGER mf_cross_review_unit_transition
BEFORE UPDATE ON mf_cross_review_unit
WHEN NEW.revision != OLD.revision + 1
  OR NEW.id != OLD.id OR NEW.batch_id != OLD.batch_id
  OR NEW.target_candidate_id != OLD.target_candidate_id OR NEW.policy_sha256 != OLD.policy_sha256
  OR NEW.created_at != OLD.created_at
  OR NOT (
      (OLD.state = 'awaiting_primary' AND NEW.state IN ('deterministic_checked', 'cancelled', 'failed'))
      OR (OLD.state = 'deterministic_checked' AND NEW.state IN ('awaiting_quote_review', 'cancelled', 'failed'))
      OR (OLD.state = 'awaiting_quote_review' AND NEW.state IN ('awaiting_classification_review', 'cancelled', 'failed'))
      OR (OLD.state = 'awaiting_classification_review' AND NEW.state IN ('awaiting_judge', 'risk_scored', 'cancelled', 'failed'))
      OR (OLD.state = 'awaiting_judge' AND NEW.state IN ('risk_scored', 'cancelled', 'failed'))
      OR (OLD.state = 'risk_scored' AND NEW.state = 'ready_for_human')
      OR (OLD.state = 'failed' AND NEW.state IN (
          'awaiting_quote_review', 'awaiting_classification_review', 'awaiting_judge'
      ))
  )
BEGIN SELECT RAISE(ABORT, 'mf_cross_review_unit_transition_invalid'); END;

CREATE TRIGGER mf_cross_review_unit_no_delete BEFORE DELETE ON mf_cross_review_unit
BEGIN SELECT RAISE(ABORT, 'mf_cross_review_unit_no_delete'); END;

CREATE TABLE mf_cross_review_receipt (
    id TEXT PRIMARY KEY,
    unit_id TEXT NOT NULL REFERENCES mf_cross_review_unit(id),
    reviewer_attempt_id TEXT NOT NULL REFERENCES mf_distillation_attempt(id),
    role TEXT NOT NULL CHECK(role IN ('quote_verifier', 'classification_reviewer', 'final_judge')),
    verdict TEXT NOT NULL CHECK(verdict IN (
        'agree', 'disagree', 'uncertain', 'support_primary', 'support_suggestion', 'needs_human'
    )),
    dimensions_json TEXT NOT NULL,
    rationale_asset_relpath TEXT NOT NULL CHECK(rationale_asset_relpath NOT LIKE '/%' AND rationale_asset_relpath NOT LIKE '%:%'),
    rationale_sha256 TEXT NOT NULL CHECK(length(rationale_sha256) = 64),
    rationale_byte_count INTEGER NOT NULL CHECK(rationale_byte_count > 0),
    suggested_candidate_id TEXT REFERENCES mf_atom_candidate(id),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(unit_id, reviewer_attempt_id, role),
    CHECK(
        (role = 'final_judge' AND verdict IN ('support_primary', 'support_suggestion', 'needs_human'))
        OR (role IN ('quote_verifier', 'classification_reviewer') AND verdict IN ('agree', 'disagree', 'uncertain'))
    )
);

CREATE TRIGGER mf_cross_review_receipt_owner_insert
BEFORE INSERT ON mf_cross_review_receipt
WHEN NOT EXISTS (
    SELECT 1
    FROM mf_cross_review_unit u
    JOIN mf_distillation_attempt a ON a.id = NEW.reviewer_attempt_id
    JOIN mf_teacher_role_binding r ON r.id = a.role_binding_id
    WHERE u.id = NEW.unit_id AND u.batch_id = a.batch_id
      AND a.state IN ('running', 'succeeded')
      AND a.parse_status = 'passed' AND a.validation_status = 'passed'
      AND a.raw_asset_relpath IS NOT NULL AND a.parsed_asset_relpath IS NOT NULL
      AND a.filtered_asset_relpath IS NOT NULL AND r.role = NEW.role
      AND a.chunk_id = (
          SELECT c.chunk_id FROM mf_atom_candidate c
          WHERE c.id = u.target_candidate_id
      )
      AND (
          (NEW.role = 'quote_verifier' AND u.state = 'awaiting_quote_review')
          OR (NEW.role = 'classification_reviewer'
              AND u.state = 'awaiting_classification_review')
          OR (NEW.role = 'final_judge' AND u.state = 'awaiting_judge')
      )
)
OR (
    NEW.suggested_candidate_id IS NOT NULL AND NOT EXISTS (
        SELECT 1
        FROM mf_atom_candidate c
        JOIN mf_distillation_attempt_atom_attempt l ON l.atom_attempt_id = c.attempt_id
        JOIN mf_distillation_attempt a ON a.id = l.distillation_attempt_id
        JOIN mf_cross_review_unit u ON u.id = NEW.unit_id
        WHERE c.id = NEW.suggested_candidate_id AND a.batch_id = u.batch_id
          AND c.chunk_id = (
              SELECT target.chunk_id FROM mf_atom_candidate target
              WHERE target.id = u.target_candidate_id
          )
    )
)
BEGIN SELECT RAISE(ABORT, 'mf_cross_review_receipt_owner_mismatch'); END;

CREATE TRIGGER mf_cross_review_receipt_immutable_update BEFORE UPDATE ON mf_cross_review_receipt
BEGIN SELECT RAISE(ABORT, 'mf_cross_review_receipt_immutable'); END;
CREATE TRIGGER mf_cross_review_receipt_immutable_delete BEFORE DELETE ON mf_cross_review_receipt
BEGIN SELECT RAISE(ABORT, 'mf_cross_review_receipt_immutable'); END;

CREATE TRIGGER mf_distillation_attempt_review_success_guard
BEFORE UPDATE OF state ON mf_distillation_attempt
WHEN NEW.state = 'succeeded'
AND EXISTS (
    SELECT 1 FROM mf_teacher_role_binding r
    WHERE r.id = OLD.role_binding_id
      AND r.role IN ('quote_verifier', 'classification_reviewer', 'final_judge')
)
AND NOT EXISTS (
    SELECT 1
    FROM mf_cross_review_receipt cr
    JOIN mf_teacher_role_binding r ON r.id = OLD.role_binding_id
    WHERE cr.reviewer_attempt_id = OLD.id AND cr.role = r.role
)
BEGIN SELECT RAISE(ABORT, 'mf_distillation_attempt_success_without_role_receipt'); END;
