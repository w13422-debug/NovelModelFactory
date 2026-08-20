CREATE TABLE mf_project (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL CHECK(length(trim(name)) > 0),
    root_relpath TEXT NOT NULL UNIQUE,
    mode TEXT NOT NULL CHECK(mode = 'book_atom_extraction'),
    language TEXT NOT NULL CHECK(language = 'zh-CN'),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE mf_source_work (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES mf_project(id),
    title TEXT NOT NULL CHECK(length(trim(title)) > 0),
    author TEXT NOT NULL DEFAULT '',
    identity_key TEXT NOT NULL CHECK(
        length(identity_key) = 64
        AND identity_key NOT GLOB '*[^0-9a-f]*'
    ),
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'superseded')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(project_id, identity_key)
);

CREATE INDEX idx_mf_source_work_project
ON mf_source_work(project_id, created_at, id);

-- Every work appearing in an MF-0 model-selection generation is permanently
-- reserved.  Superseding a selection generation never makes the work trainable.
CREATE TABLE mf_mf0_reserved_work (
    fingerprint_kind TEXT NOT NULL DEFAULT 'body' CHECK(fingerprint_kind IN ('body', 'metadata')),
    leakage_fingerprint TEXT NOT NULL CHECK(
        length(leakage_fingerprint) = 64
        AND leakage_fingerprint NOT GLOB '*[^0-9a-f]*'
    ),
    mf0_work_id TEXT NOT NULL,
    selection_generation_id TEXT NOT NULL,
    selection_root_sha256 TEXT NOT NULL CHECK(length(selection_root_sha256) = 64),
    registered_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY(fingerprint_kind, leakage_fingerprint, selection_generation_id),
    UNIQUE(fingerprint_kind, mf0_work_id, selection_generation_id)
);

CREATE INDEX idx_mf_mf0_reserved_work_id
ON mf_mf0_reserved_work(mf0_work_id);

CREATE INDEX idx_mf_mf0_reserved_work_fingerprint
ON mf_mf0_reserved_work(fingerprint_kind, leakage_fingerprint);

CREATE TRIGGER mf_mf0_reserved_work_immutable_update
BEFORE UPDATE ON mf_mf0_reserved_work
BEGIN
    SELECT RAISE(ABORT, 'mf_mf0_reserved_work_immutable');
END;

CREATE TRIGGER mf_mf0_reserved_work_immutable_delete
BEFORE DELETE ON mf_mf0_reserved_work
BEGIN
    SELECT RAISE(ABORT, 'mf_mf0_reserved_work_immutable');
END;

CREATE TABLE mf_work_partition_plan (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES mf_project(id),
    generation_no INTEGER NOT NULL CHECK(generation_no >= 1),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    state TEXT NOT NULL DEFAULT 'draft' CHECK(state IN ('draft', 'frozen')),
    manifest_relpath TEXT,
    manifest_sha256 TEXT UNIQUE,
    root_sha256 TEXT UNIQUE,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    frozen_at TEXT,
    UNIQUE(project_id, generation_no),
    CHECK(
        (state = 'draft' AND manifest_relpath IS NULL AND manifest_sha256 IS NULL
         AND root_sha256 IS NULL AND frozen_at IS NULL)
        OR
        (state = 'frozen' AND length(manifest_relpath) > 0
         AND length(manifest_sha256) = 64 AND length(root_sha256) = 64
         AND frozen_at IS NOT NULL)
    )
);

CREATE INDEX idx_mf_work_partition_plan_project
ON mf_work_partition_plan(project_id, generation_no DESC);

CREATE TABLE mf_work_partition_assignment (
    plan_id TEXT NOT NULL REFERENCES mf_work_partition_plan(id) ON DELETE CASCADE,
    work_id TEXT NOT NULL REFERENCES mf_source_work(id),
    partition TEXT NOT NULL CHECK(partition IN ('model_selection', 'train', 'validation', 'test')),
    reason TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(plan_id, work_id)
);

-- Frozen plan reads use this materialized snapshot rather than the mutable
-- source-work row.  It is captured in the same SQLite transaction as state.
CREATE TABLE mf_work_partition_assignment_snapshot (
    plan_id TEXT NOT NULL REFERENCES mf_work_partition_plan(id) ON DELETE CASCADE,
    work_id TEXT NOT NULL REFERENCES mf_source_work(id),
    partition TEXT NOT NULL CHECK(partition IN ('model_selection', 'train', 'validation', 'test')),
    reason TEXT NOT NULL,
    title TEXT NOT NULL,
    author TEXT NOT NULL,
    identity_key TEXT NOT NULL CHECK(length(identity_key) = 64),
    PRIMARY KEY(plan_id, work_id)
);

CREATE TRIGGER mf_work_partition_assignment_snapshot_immutable_update
BEFORE UPDATE ON mf_work_partition_assignment_snapshot
BEGIN
    SELECT RAISE(ABORT, 'mf_work_partition_assignment_snapshot_immutable');
END;

CREATE TRIGGER mf_work_partition_assignment_snapshot_insert_guard
BEFORE INSERT ON mf_work_partition_assignment_snapshot
WHEN (SELECT state FROM mf_work_partition_plan WHERE id = NEW.plan_id) != 'draft'
BEGIN
    SELECT RAISE(ABORT, 'mf_work_partition_assignment_snapshot_immutable');
END;

CREATE TRIGGER mf_work_partition_assignment_snapshot_immutable_delete
BEFORE DELETE ON mf_work_partition_assignment_snapshot
WHEN (SELECT state FROM mf_work_partition_plan WHERE id = OLD.plan_id) = 'frozen'
BEGIN
    SELECT RAISE(ABORT, 'mf_work_partition_assignment_snapshot_immutable');
END;

CREATE INDEX idx_mf_work_partition_assignment_work
ON mf_work_partition_assignment(work_id, partition);

CREATE TRIGGER mf_work_partition_plan_update_guard
BEFORE UPDATE ON mf_work_partition_plan
WHEN
    OLD.state = 'frozen'
    OR NEW.id != OLD.id
    OR NEW.project_id != OLD.project_id
    OR NEW.generation_no != OLD.generation_no
    OR NEW.created_at != OLD.created_at
    OR NOT (
        (OLD.state = 'draft' AND NEW.state = 'draft'
         AND NEW.manifest_relpath IS NULL AND NEW.manifest_sha256 IS NULL
         AND NEW.root_sha256 IS NULL AND NEW.frozen_at IS NULL)
        OR
        (OLD.state = 'draft' AND NEW.state = 'frozen'
         AND length(NEW.manifest_relpath) > 0
         AND length(NEW.manifest_sha256) = 64
         AND length(NEW.root_sha256) = 64
         AND NEW.frozen_at IS NOT NULL)
    )
BEGIN
    SELECT RAISE(ABORT, 'mf_work_partition_plan_immutable');
END;

CREATE TRIGGER mf_work_partition_plan_no_delete
BEFORE DELETE ON mf_work_partition_plan
WHEN OLD.state = 'frozen'
BEGIN
    SELECT RAISE(ABORT, 'mf_work_partition_plan_immutable');
END;

CREATE TRIGGER mf_work_partition_plan_freeze_snapshot_guard
BEFORE UPDATE OF state ON mf_work_partition_plan
WHEN OLD.state = 'draft' AND NEW.state = 'frozen' AND (
    (SELECT count(*) FROM mf_work_partition_assignment WHERE plan_id = OLD.id)
    != (SELECT count(*) FROM mf_work_partition_assignment_snapshot WHERE plan_id = OLD.id)
    OR EXISTS (
        SELECT 1
        FROM mf_work_partition_assignment a
        WHERE a.plan_id = OLD.id
          AND NOT EXISTS (
              SELECT 1 FROM mf_work_partition_assignment_snapshot s
              WHERE s.plan_id = a.plan_id AND s.work_id = a.work_id
                AND s.partition = a.partition AND s.reason = a.reason
          )
    )
)
BEGIN
    SELECT RAISE(ABORT, 'mf_work_partition_plan_snapshot_missing');
END;

CREATE TRIGGER mf_work_partition_assignment_insert_guard
BEFORE INSERT ON mf_work_partition_assignment
WHEN (SELECT state FROM mf_work_partition_plan WHERE id = NEW.plan_id) != 'draft'
BEGIN
    SELECT RAISE(ABORT, 'mf_work_partition_assignment_immutable');
END;

CREATE TRIGGER mf_work_partition_assignment_update_guard
BEFORE UPDATE ON mf_work_partition_assignment
WHEN
    (SELECT state FROM mf_work_partition_plan WHERE id = OLD.plan_id) != 'draft'
    OR (SELECT state FROM mf_work_partition_plan WHERE id = NEW.plan_id) != 'draft'
BEGIN
    SELECT RAISE(ABORT, 'mf_work_partition_assignment_immutable');
END;

CREATE TRIGGER mf_work_partition_assignment_delete_guard
BEFORE DELETE ON mf_work_partition_assignment
WHEN (SELECT state FROM mf_work_partition_plan WHERE id = OLD.plan_id) != 'draft'
BEGIN
    SELECT RAISE(ABORT, 'mf_work_partition_assignment_immutable');
END;

CREATE TRIGGER mf_work_partition_assignment_project_guard
BEFORE INSERT ON mf_work_partition_assignment
WHEN NOT EXISTS (
    SELECT 1
    FROM mf_work_partition_plan p
    JOIN mf_source_work w ON w.id = NEW.work_id
    WHERE p.id = NEW.plan_id AND p.project_id = w.project_id
)
BEGIN
    SELECT RAISE(ABORT, 'mf_work_partition_assignment_project_mismatch');
END;

CREATE TRIGGER mf_work_partition_assignment_project_update_guard
BEFORE UPDATE ON mf_work_partition_assignment
WHEN NOT EXISTS (
    SELECT 1
    FROM mf_work_partition_plan p
    JOIN mf_source_work w ON w.id = NEW.work_id
    WHERE p.id = NEW.plan_id AND p.project_id = w.project_id
)
BEGIN
    SELECT RAISE(ABORT, 'mf_work_partition_assignment_project_mismatch');
END;

-- MF-1A source-import persistence.  Raw and canonical bodies are content
-- addressed assets below the Model Factory data home; SQLite records only
-- relative paths, hashes and code-point ranges.
CREATE TABLE mf_source_alias (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES mf_project(id),
    work_id TEXT NOT NULL REFERENCES mf_source_work(id),
    display_name TEXT NOT NULL,
    raw_asset_relpath TEXT NOT NULL CHECK(raw_asset_relpath NOT LIKE '/%' AND raw_asset_relpath NOT LIKE '%:%'),
    raw_sha256 TEXT NOT NULL CHECK(length(raw_sha256) = 64 AND raw_sha256 NOT GLOB '*[^0-9a-f]*'),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(project_id, raw_sha256)
);

CREATE TABLE mf_source_document (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES mf_project(id),
    work_id TEXT NOT NULL REFERENCES mf_source_work(id),
    alias_id TEXT NOT NULL UNIQUE REFERENCES mf_source_alias(id),
    title TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    source_format TEXT NOT NULL CHECK(source_format IN ('txt', 'epub')),
    raw_asset_relpath TEXT NOT NULL CHECK(raw_asset_relpath NOT LIKE '/%' AND raw_asset_relpath NOT LIKE '%:%'),
    raw_sha256 TEXT NOT NULL CHECK(length(raw_sha256) = 64 AND raw_sha256 NOT GLOB '*[^0-9a-f]*'),
    canonical_asset_relpath TEXT NOT NULL CHECK(canonical_asset_relpath NOT LIKE '/%' AND canonical_asset_relpath NOT LIKE '%:%'),
    canonical_sha256 TEXT NOT NULL CHECK(length(canonical_sha256) = 64 AND canonical_sha256 NOT GLOB '*[^0-9a-f]*'),
    leakage_fingerprint TEXT NOT NULL CHECK(length(leakage_fingerprint) = 64 AND leakage_fingerprint NOT GLOB '*[^0-9a-f]*'),
    canonical_codepoints INTEGER NOT NULL CHECK(canonical_codepoints >= 0),
    encoding TEXT NOT NULL,
    parser_name TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    -- A work deliberately owns many document revisions/volumes.  The canonical
    -- body is still unique inside a project, so exact re-imports deduplicate
    -- instead of creating a second authoritative document.
    UNIQUE(project_id, canonical_sha256)
);

CREATE INDEX idx_mf_source_document_project ON mf_source_document(project_id, created_at, id);
CREATE INDEX idx_mf_source_document_work ON mf_source_document(work_id, created_at, id);
CREATE INDEX idx_mf_source_document_leakage ON mf_source_document(leakage_fingerprint);

-- Exact normalized substring witnesses protect an MF-0 whole book even when a
-- later MF-1 import splits it into renamed volumes.  The witness is generated
-- only from a validated frozen MF-0 decoded asset and is permanently immutable.
CREATE TABLE mf_source_document_mf0_match (
    document_id TEXT NOT NULL REFERENCES mf_source_document(id) ON DELETE CASCADE,
    mf0_work_id TEXT NOT NULL,
    selection_generation_id TEXT NOT NULL,
    selection_root_sha256 TEXT NOT NULL CHECK(length(selection_root_sha256) = 64),
    match_kind TEXT NOT NULL CHECK(match_kind IN ('exact_body', 'exact_fragment')),
    matched_codepoints INTEGER NOT NULL CHECK(matched_codepoints >= 1024),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY(document_id, selection_generation_id, mf0_work_id)
);

CREATE INDEX idx_mf_source_document_mf0_match_document
ON mf_source_document_mf0_match(document_id);

CREATE TRIGGER mf_source_document_mf0_match_immutable_update
BEFORE UPDATE ON mf_source_document_mf0_match
BEGIN SELECT RAISE(ABORT, 'mf_source_document_mf0_match_immutable'); END;

CREATE TRIGGER mf_source_document_mf0_match_immutable_delete
BEFORE DELETE ON mf_source_document_mf0_match
BEGIN SELECT RAISE(ABORT, 'mf_source_document_mf0_match_immutable'); END;

CREATE TABLE mf_source_node (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES mf_source_document(id) ON DELETE CASCADE,
    parent_id TEXT REFERENCES mf_source_node(id),
    kind TEXT NOT NULL CHECK(kind IN ('volume', 'chapter')),
    ordinal INTEGER NOT NULL CHECK(ordinal >= 1),
    title TEXT NOT NULL,
    char_start INTEGER NOT NULL CHECK(char_start >= 0),
    char_end INTEGER NOT NULL CHECK(char_end >= char_start),
    body_start INTEGER NOT NULL CHECK(body_start >= char_start),
    body_end INTEGER NOT NULL CHECK(body_end >= body_start AND body_end <= char_end),
    confidence TEXT NOT NULL CHECK(confidence IN ('confirmed', 'uncertain')),
    source_slice_sha256 TEXT NOT NULL CHECK(length(source_slice_sha256) = 64 AND source_slice_sha256 NOT GLOB '*[^0-9a-f]*'),
    locator_json TEXT NOT NULL,
    UNIQUE(document_id, ordinal)
);

CREATE TABLE mf_source_paragraph (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES mf_source_document(id) ON DELETE CASCADE,
    node_id TEXT NOT NULL REFERENCES mf_source_node(id),
    ordinal INTEGER NOT NULL CHECK(ordinal >= 1),
    char_start INTEGER NOT NULL CHECK(char_start >= 0),
    char_end INTEGER NOT NULL CHECK(char_end >= char_start),
    content_sha256 TEXT NOT NULL CHECK(length(content_sha256) = 64 AND content_sha256 NOT GLOB '*[^0-9a-f]*'),
    locator_json TEXT NOT NULL,
    UNIQUE(node_id, ordinal)
);

CREATE INDEX idx_mf_source_paragraph_document_range
ON mf_source_paragraph(document_id, char_start, char_end, id);

CREATE TABLE mf_source_chunk_plan (
    id TEXT PRIMARY KEY,
    algorithm TEXT NOT NULL,
    min_chars INTEGER NOT NULL CHECK(min_chars >= 1),
    max_chars INTEGER NOT NULL CHECK(max_chars >= min_chars)
);

CREATE TABLE mf_source_chunk (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES mf_source_document(id) ON DELETE CASCADE,
    node_id TEXT NOT NULL REFERENCES mf_source_node(id),
    chunk_plan_id TEXT NOT NULL REFERENCES mf_source_chunk_plan(id),
    ordinal INTEGER NOT NULL CHECK(ordinal >= 1),
    char_start INTEGER NOT NULL CHECK(char_start >= 0),
    char_end INTEGER NOT NULL CHECK(char_end >= char_start),
    content_sha256 TEXT NOT NULL CHECK(length(content_sha256) = 64 AND content_sha256 NOT GLOB '*[^0-9a-f]*'),
    source_slice_sha256 TEXT NOT NULL CHECK(length(source_slice_sha256) = 64 AND source_slice_sha256 NOT GLOB '*[^0-9a-f]*'),
    token_count INTEGER CHECK(token_count IS NULL OR token_count >= 0),
    UNIQUE(document_id, node_id, ordinal)
);

CREATE TABLE mf_source_chunk_member (
    chunk_id TEXT NOT NULL REFERENCES mf_source_chunk(id) ON DELETE CASCADE,
    paragraph_id TEXT NOT NULL REFERENCES mf_source_paragraph(id),
    ordinal INTEGER NOT NULL CHECK(ordinal >= 1),
    PRIMARY KEY(chunk_id, paragraph_id),
    UNIQUE(chunk_id, ordinal)
);

CREATE TABLE mf_import_session (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES mf_project(id),
    request_key TEXT NOT NULL UNIQUE,
    input_sha256 TEXT NOT NULL CHECK(length(input_sha256) = 64 AND input_sha256 NOT GLOB '*[^0-9a-f]*'),
    state TEXT NOT NULL CHECK(state IN ('preflight', 'committed', 'discarded')),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    file_name TEXT NOT NULL,
    source_format TEXT NOT NULL CHECK(source_format IN ('txt', 'epub')),
    title TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    raw_asset_relpath TEXT NOT NULL CHECK(raw_asset_relpath NOT LIKE '/%' AND raw_asset_relpath NOT LIKE '%:%'),
    raw_sha256 TEXT NOT NULL CHECK(length(raw_sha256) = 64 AND raw_sha256 NOT GLOB '*[^0-9a-f]*'),
    raw_byte_count INTEGER NOT NULL CHECK(raw_byte_count >= 0),
    canonical_asset_relpath TEXT NOT NULL CHECK(canonical_asset_relpath NOT LIKE '/%' AND canonical_asset_relpath NOT LIKE '%:%'),
    canonical_sha256 TEXT NOT NULL CHECK(length(canonical_sha256) = 64 AND canonical_sha256 NOT GLOB '*[^0-9a-f]*'),
    canonical_byte_count INTEGER NOT NULL CHECK(canonical_byte_count >= 0),
    document_id TEXT NOT NULL,
    encoding TEXT NOT NULL,
    parser_name TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    parser_options_json TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    committed_work_id TEXT REFERENCES mf_source_work(id),
    committed_document_id TEXT REFERENCES mf_source_document(id),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK((state = 'committed') = (committed_document_id IS NOT NULL))
);

CREATE INDEX idx_mf_import_session_project ON mf_import_session(project_id, created_at, id);

CREATE TABLE mf_import_node (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES mf_import_session(id) ON DELETE CASCADE,
    parent_id TEXT,
    kind TEXT NOT NULL CHECK(kind IN ('volume', 'chapter')),
    ordinal INTEGER NOT NULL CHECK(ordinal >= 1),
    title TEXT NOT NULL,
    char_start INTEGER NOT NULL CHECK(char_start >= 0),
    char_end INTEGER NOT NULL CHECK(char_end >= char_start),
    body_start INTEGER NOT NULL CHECK(body_start >= char_start),
    body_end INTEGER NOT NULL CHECK(body_end >= body_start AND body_end <= char_end),
    confidence TEXT NOT NULL CHECK(confidence IN ('confirmed', 'uncertain')),
    locator_json TEXT NOT NULL,
    UNIQUE(session_id, ordinal)
);

CREATE TABLE mf_import_issue (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES mf_import_session(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL CHECK(ordinal >= 1),
    code TEXT NOT NULL,
    severity TEXT NOT NULL CHECK(severity IN ('block', 'warn', 'info')),
    message TEXT NOT NULL,
    char_start INTEGER CHECK(char_start IS NULL OR char_start >= 0),
    char_end INTEGER CHECK(char_end IS NULL OR char_end >= char_start),
    decision TEXT NOT NULL DEFAULT 'open' CHECK(decision IN ('open', 'accepted', 'dismissed')),
    decision_note TEXT NOT NULL DEFAULT '',
    UNIQUE(session_id, ordinal)
);

-- SQLite-level ownership constraints.  The application always supplies
-- matching IDs, but these guards also reject direct SQL and future callers.
CREATE TRIGGER mf_source_alias_owner_insert
BEFORE INSERT ON mf_source_alias
WHEN NOT EXISTS (
    SELECT 1 FROM mf_source_work w WHERE w.id = NEW.work_id AND w.project_id = NEW.project_id
)
BEGIN SELECT RAISE(ABORT, 'mf_source_alias_project_mismatch'); END;

CREATE TRIGGER mf_source_alias_owner_update
BEFORE UPDATE OF project_id, work_id ON mf_source_alias
WHEN NEW.project_id != OLD.project_id OR NEW.work_id != OLD.work_id
BEGIN SELECT RAISE(ABORT, 'mf_source_alias_owner_immutable'); END;

CREATE TRIGGER mf_source_document_owner_insert
BEFORE INSERT ON mf_source_document
WHEN NOT EXISTS (
    SELECT 1
    FROM mf_source_work w JOIN mf_source_alias a ON a.id = NEW.alias_id
    WHERE w.id = NEW.work_id AND w.project_id = NEW.project_id
      AND a.work_id = NEW.work_id AND a.project_id = NEW.project_id
)
BEGIN SELECT RAISE(ABORT, 'mf_source_document_owner_mismatch'); END;

CREATE TRIGGER mf_source_document_owner_update
BEFORE UPDATE OF project_id, work_id, alias_id ON mf_source_document
WHEN NEW.project_id != OLD.project_id
  OR NEW.work_id != OLD.work_id
  OR NEW.alias_id != OLD.alias_id
BEGIN SELECT RAISE(ABORT, 'mf_source_document_owner_immutable'); END;

CREATE TRIGGER mf_source_work_project_immutable
BEFORE UPDATE OF project_id ON mf_source_work
WHEN NEW.project_id != OLD.project_id
BEGIN SELECT RAISE(ABORT, 'mf_source_work_project_immutable'); END;

CREATE TRIGGER mf_import_session_committed_owner_insert
BEFORE INSERT ON mf_import_session
WHEN (NEW.committed_work_id IS NOT NULL OR NEW.committed_document_id IS NOT NULL)
  AND NOT EXISTS (
      SELECT 1
      FROM mf_source_document d
      JOIN mf_source_work w ON w.id = d.work_id
      WHERE d.id = NEW.committed_document_id
        AND d.work_id = NEW.committed_work_id
        AND d.project_id = NEW.project_id
        AND w.project_id = NEW.project_id
  )
BEGIN SELECT RAISE(ABORT, 'mf_import_session_committed_owner_mismatch'); END;

CREATE TRIGGER mf_import_session_committed_owner_update
BEFORE UPDATE OF project_id, state, committed_work_id, committed_document_id ON mf_import_session
WHEN NEW.project_id != OLD.project_id
  OR (
      (NEW.committed_work_id IS NOT OLD.committed_work_id
       OR NEW.committed_document_id IS NOT OLD.committed_document_id)
      AND NOT (
          OLD.state = 'preflight'
          AND NEW.state = 'committed'
          AND OLD.committed_work_id IS NULL
          AND OLD.committed_document_id IS NULL
          AND NEW.committed_work_id IS NOT NULL
          AND NEW.committed_document_id IS NOT NULL
      )
  )
BEGIN SELECT RAISE(ABORT, 'mf_import_session_committed_owner_mismatch'); END;

CREATE TRIGGER mf_import_session_committed_owner_validate
BEFORE UPDATE OF state, committed_work_id, committed_document_id ON mf_import_session
WHEN NEW.state = 'committed'
  AND NOT EXISTS (
      SELECT 1
      FROM mf_source_document d
      JOIN mf_source_work w ON w.id = d.work_id
      WHERE d.id = NEW.committed_document_id
        AND d.work_id = NEW.committed_work_id
        AND d.project_id = NEW.project_id
        AND w.project_id = NEW.project_id
  )
BEGIN SELECT RAISE(ABORT, 'mf_import_session_committed_owner_mismatch'); END;

CREATE TRIGGER mf_import_node_owner_kind_immutable
BEFORE UPDATE OF session_id, kind ON mf_import_node
WHEN NEW.session_id != OLD.session_id OR NEW.kind != OLD.kind
BEGIN SELECT RAISE(ABORT, 'mf_import_node_owner_kind_immutable'); END;

CREATE TRIGGER mf_import_issue_owner_immutable
BEFORE UPDATE OF session_id ON mf_import_issue
WHEN NEW.session_id != OLD.session_id
BEGIN SELECT RAISE(ABORT, 'mf_import_issue_owner_immutable'); END;

CREATE TRIGGER mf_source_node_document_immutable
BEFORE UPDATE OF document_id ON mf_source_node
WHEN NEW.document_id != OLD.document_id
BEGIN SELECT RAISE(ABORT, 'mf_source_node_document_immutable'); END;

CREATE TRIGGER mf_source_node_kind_immutable
BEFORE UPDATE OF kind ON mf_source_node
WHEN NEW.kind != OLD.kind
BEGIN SELECT RAISE(ABORT, 'mf_source_node_kind_immutable'); END;

CREATE TRIGGER mf_source_node_parent_insert
BEFORE INSERT ON mf_source_node
WHEN NEW.parent_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM mf_source_node p WHERE p.id = NEW.parent_id AND p.document_id = NEW.document_id
)
BEGIN SELECT RAISE(ABORT, 'mf_source_node_parent_document_mismatch'); END;

CREATE TRIGGER mf_source_node_parent_update
BEFORE UPDATE OF document_id, parent_id ON mf_source_node
WHEN NEW.parent_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM mf_source_node p WHERE p.id = NEW.parent_id AND p.document_id = NEW.document_id
)
BEGIN SELECT RAISE(ABORT, 'mf_source_node_parent_document_mismatch'); END;

CREATE TRIGGER mf_source_paragraph_owner_insert
BEFORE INSERT ON mf_source_paragraph
WHEN NOT EXISTS (
    SELECT 1 FROM mf_source_node n WHERE n.id = NEW.node_id AND n.document_id = NEW.document_id
)
BEGIN SELECT RAISE(ABORT, 'mf_source_paragraph_document_mismatch'); END;

CREATE TRIGGER mf_source_paragraph_owner_update
BEFORE UPDATE OF document_id, node_id ON mf_source_paragraph
WHEN NEW.document_id != OLD.document_id OR NEW.node_id != OLD.node_id
BEGIN SELECT RAISE(ABORT, 'mf_source_paragraph_owner_immutable'); END;

CREATE TRIGGER mf_source_chunk_owner_insert
BEFORE INSERT ON mf_source_chunk
WHEN NOT EXISTS (
    SELECT 1 FROM mf_source_node n WHERE n.id = NEW.node_id AND n.document_id = NEW.document_id
)
BEGIN SELECT RAISE(ABORT, 'mf_source_chunk_document_mismatch'); END;

CREATE TRIGGER mf_source_chunk_owner_update
BEFORE UPDATE OF document_id, node_id ON mf_source_chunk
WHEN NEW.document_id != OLD.document_id OR NEW.node_id != OLD.node_id
BEGIN SELECT RAISE(ABORT, 'mf_source_chunk_owner_immutable'); END;

CREATE TRIGGER mf_source_chunk_member_owner_insert
BEFORE INSERT ON mf_source_chunk_member
WHEN NOT EXISTS (
    SELECT 1
    FROM mf_source_chunk c JOIN mf_source_paragraph p ON p.id = NEW.paragraph_id
    WHERE c.id = NEW.chunk_id AND c.document_id = p.document_id
)
BEGIN SELECT RAISE(ABORT, 'mf_source_chunk_member_document_mismatch'); END;

CREATE TRIGGER mf_source_chunk_member_owner_update
BEFORE UPDATE OF chunk_id, paragraph_id ON mf_source_chunk_member
WHEN NEW.chunk_id != OLD.chunk_id OR NEW.paragraph_id != OLD.paragraph_id
BEGIN SELECT RAISE(ABORT, 'mf_source_chunk_member_owner_immutable'); END;
