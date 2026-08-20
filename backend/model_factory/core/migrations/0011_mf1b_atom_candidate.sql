CREATE TABLE mf_atom_attempt (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES mf_project(id),
    document_id TEXT NOT NULL REFERENCES mf_source_document(id),
    chunk_id TEXT NOT NULL REFERENCES mf_source_chunk(id),
    origin TEXT NOT NULL CHECK(origin IN ('manual', 'single_teacher_stub')),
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
    requires_human_selection INTEGER NOT NULL
        CHECK(requires_human_selection IN (0, 1)),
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

-- All candidate ownership is fixed at creation.  These checks protect the
-- source/evidence graph without turning the local application into a general
-- security subsystem.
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
OR (
    NEW.parent_revision_id IS NULL AND NEW.revision_no != 1
)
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
