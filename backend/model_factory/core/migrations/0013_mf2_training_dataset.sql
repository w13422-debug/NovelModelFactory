-- MF-2 aggregate human Gold records and immutable training Dataset authority.

CREATE TABLE mf_sample_record (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES mf_project(id),
    document_id TEXT NOT NULL REFERENCES mf_source_document(id),
    chunk_id TEXT NOT NULL REFERENCES mf_source_chunk(id),
    root_id TEXT NOT NULL,
    parent_revision_id TEXT REFERENCES mf_sample_record(id),
    revision_no INTEGER NOT NULL CHECK(revision_no >= 1),
    target_asset_relpath TEXT NOT NULL
        CHECK(target_asset_relpath NOT LIKE '/%' AND target_asset_relpath NOT LIKE '%:%'),
    target_asset_sha256 TEXT NOT NULL
        CHECK(length(target_asset_sha256) = 64 AND target_asset_sha256 NOT GLOB '*[^0-9a-f]*'),
    target_asset_byte_count INTEGER NOT NULL CHECK(target_asset_byte_count > 0),
    target_items_count INTEGER NOT NULL CHECK(target_items_count >= 0),
    review_state TEXT NOT NULL DEFAULT 'pending'
        CHECK(review_state IN ('pending', 'accepted', 'rejected')),
    review_revision INTEGER NOT NULL DEFAULT 1 CHECK(review_revision >= 1),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(root_id, revision_no)
);

CREATE INDEX idx_mf_sample_record_project_current
ON mf_sample_record(project_id, chunk_id, root_id, revision_no DESC);

-- One chunk owns one aggregate target lineage.  Alternate targets are
-- revisions of that root, never competing current roots.
CREATE TRIGGER mf_sample_record_single_root_insert
BEFORE INSERT ON mf_sample_record
WHEN NEW.parent_revision_id IS NULL AND EXISTS (
    SELECT 1 FROM mf_sample_record r
    WHERE r.project_id = NEW.project_id AND r.chunk_id = NEW.chunk_id
)
BEGIN SELECT RAISE(ABORT, 'mf_sample_record_chunk_already_has_root'); END;

CREATE TABLE mf_sample_record_candidate (
    record_id TEXT NOT NULL REFERENCES mf_sample_record(id),
    candidate_id TEXT NOT NULL REFERENCES mf_atom_candidate(id),
    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
    PRIMARY KEY(record_id, candidate_id),
    UNIQUE(record_id, ordinal)
);

CREATE TABLE mf_sample_record_decision (
    id TEXT PRIMARY KEY,
    record_id TEXT NOT NULL REFERENCES mf_sample_record(id),
    decision TEXT NOT NULL CHECK(decision IN ('accepted', 'rejected', 'revoked')),
    reason TEXT NOT NULL DEFAULT '',
    authority_kind TEXT NOT NULL CHECK(authority_kind = 'human_local'),
    local_reviewer_ref TEXT NOT NULL CHECK(length(trim(local_reviewer_ref)) > 0),
    expected_review_revision INTEGER NOT NULL CHECK(expected_review_revision >= 1),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(record_id, expected_review_revision)
);

CREATE INDEX idx_mf_sample_record_decision_record
ON mf_sample_record_decision(record_id, created_at, id);

CREATE TRIGGER mf_sample_record_owner_insert
BEFORE INSERT ON mf_sample_record
WHEN NEW.review_state != 'pending' OR NEW.review_revision != 1 OR NOT EXISTS (
    SELECT 1 FROM mf_source_document d
    JOIN mf_source_chunk c ON c.document_id = d.id
    WHERE d.id = NEW.document_id AND d.project_id = NEW.project_id
      AND c.id = NEW.chunk_id AND c.document_id = NEW.document_id
)
OR (NEW.parent_revision_id IS NULL AND NEW.revision_no != 1)
OR (NEW.parent_revision_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM mf_sample_record p
    WHERE p.id = NEW.parent_revision_id AND p.root_id = NEW.root_id
      AND p.project_id = NEW.project_id AND p.document_id = NEW.document_id
      AND p.chunk_id = NEW.chunk_id AND p.revision_no + 1 = NEW.revision_no
))
BEGIN SELECT RAISE(ABORT, 'mf_sample_record_owner_or_lineage_mismatch'); END;

CREATE TRIGGER mf_sample_record_identity_immutable
BEFORE UPDATE ON mf_sample_record
WHEN NEW.id != OLD.id OR NEW.project_id != OLD.project_id
  OR NEW.document_id != OLD.document_id OR NEW.chunk_id != OLD.chunk_id
  OR NEW.root_id != OLD.root_id OR NEW.parent_revision_id IS NOT OLD.parent_revision_id
  OR NEW.revision_no != OLD.revision_no
  OR NEW.target_asset_relpath != OLD.target_asset_relpath
  OR NEW.target_asset_sha256 != OLD.target_asset_sha256
  OR NEW.target_asset_byte_count != OLD.target_asset_byte_count
  OR NEW.target_items_count != OLD.target_items_count OR NEW.created_at != OLD.created_at
BEGIN SELECT RAISE(ABORT, 'mf_sample_record_identity_immutable'); END;

CREATE TRIGGER mf_sample_record_review_transition
BEFORE UPDATE OF review_state, review_revision ON mf_sample_record
WHEN NEW.review_revision != OLD.review_revision + 1
  OR NOT (
      (OLD.review_state = 'pending' AND NEW.review_state IN ('accepted', 'rejected'))
      OR (OLD.review_state IN ('accepted', 'rejected') AND NEW.review_state = 'pending')
  )
  OR NOT EXISTS (
      SELECT 1 FROM mf_sample_record_decision d
      WHERE d.record_id = OLD.id AND d.expected_review_revision = OLD.review_revision
        AND ((NEW.review_state = 'accepted' AND d.decision = 'accepted')
          OR (NEW.review_state = 'rejected' AND d.decision = 'rejected')
          OR (NEW.review_state = 'pending' AND d.decision = 'revoked'))
  )
BEGIN SELECT RAISE(ABORT, 'mf_sample_record_review_transition_invalid'); END;

CREATE TRIGGER mf_sample_record_no_delete BEFORE DELETE ON mf_sample_record
BEGIN SELECT RAISE(ABORT, 'mf_sample_record_immutable'); END;

CREATE TRIGGER mf_sample_record_candidate_owner_insert
BEFORE INSERT ON mf_sample_record_candidate
WHEN NOT EXISTS (
    SELECT 1 FROM mf_sample_record r
    JOIN mf_atom_candidate c ON c.id = NEW.candidate_id
    WHERE r.id = NEW.record_id AND c.project_id = r.project_id
      AND c.document_id = r.document_id AND c.chunk_id = r.chunk_id
      AND c.review_state = 'accepted'
      AND c.binding_status IN ('exact_unique', 'manual')
      AND c.revision_no = (
          SELECT max(current.revision_no) FROM mf_atom_candidate current
          WHERE current.root_id = c.root_id
      )
      AND EXISTS (
          SELECT 1 FROM mf_atom_decision d WHERE d.candidate_id = c.id
            AND d.authority_kind = 'human_local' AND d.decision = 'accepted'
            AND d.expected_review_revision = c.review_revision - 1
      )
)
BEGIN SELECT RAISE(ABORT, 'mf_sample_record_candidate_ineligible'); END;

CREATE TRIGGER mf_sample_record_candidate_immutable_update
BEFORE UPDATE ON mf_sample_record_candidate
BEGIN SELECT RAISE(ABORT, 'mf_sample_record_candidate_immutable'); END;
CREATE TRIGGER mf_sample_record_candidate_immutable_delete
BEFORE DELETE ON mf_sample_record_candidate
BEGIN SELECT RAISE(ABORT, 'mf_sample_record_candidate_immutable'); END;
CREATE TRIGGER mf_sample_record_decision_immutable_update
BEFORE UPDATE ON mf_sample_record_decision
BEGIN SELECT RAISE(ABORT, 'mf_sample_record_decision_immutable'); END;
CREATE TRIGGER mf_sample_record_decision_immutable_delete
BEFORE DELETE ON mf_sample_record_decision
BEGIN SELECT RAISE(ABORT, 'mf_sample_record_decision_immutable'); END;

-- Aggregate approval is a second, independent human decision.  Empty records
-- are valid only through this same gate; non-empty records must still contain
-- every declared target item and every constituent must remain eligible.
CREATE TRIGGER mf_sample_record_approval_guard
BEFORE UPDATE OF review_state ON mf_sample_record
WHEN NEW.review_state = 'accepted' AND (
    (SELECT count(*) FROM mf_sample_record_candidate m WHERE m.record_id = OLD.id)
        != OLD.target_items_count
    OR EXISTS (
        SELECT 1 FROM mf_sample_record_candidate m
        JOIN mf_atom_candidate c ON c.id = m.candidate_id
        WHERE m.record_id = OLD.id AND (
            c.chunk_id != OLD.chunk_id OR c.review_state != 'accepted'
            OR c.binding_status NOT IN ('exact_unique', 'manual')
            OR c.revision_no != (SELECT max(x.revision_no) FROM mf_atom_candidate x
                                 WHERE x.root_id = c.root_id)
            OR NOT EXISTS (
                SELECT 1 FROM mf_atom_decision d WHERE d.candidate_id = c.id
                  AND d.authority_kind = 'human_local' AND d.decision = 'accepted'
                  AND d.expected_review_revision = c.review_revision - 1
            )
        )
    )
)
BEGIN SELECT RAISE(ABORT, 'mf_sample_record_approval_ineligible'); END;

CREATE TABLE mf_training_dataset (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES mf_project(id),
    partition_plan_id TEXT NOT NULL REFERENCES mf_work_partition_plan(id),
    generation_no INTEGER NOT NULL CHECK(generation_no >= 1),
    purpose TEXT NOT NULL CHECK(purpose = 'training'),
    state TEXT NOT NULL CHECK(state IN ('publishing', 'frozen')),
    manifest_relpath TEXT NOT NULL UNIQUE,
    manifest_sha256 TEXT NOT NULL UNIQUE CHECK(length(manifest_sha256) = 64),
    root_sha256 TEXT NOT NULL UNIQUE CHECK(length(root_sha256) = 64),
    validation_report_relpath TEXT NOT NULL UNIQUE,
    validation_report_sha256 TEXT NOT NULL CHECK(length(validation_report_sha256) = 64),
    member_count INTEGER NOT NULL CHECK(member_count > 0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    frozen_at TEXT,
    UNIQUE(project_id, generation_no),
    UNIQUE(project_id, partition_plan_id),
    CHECK((state = 'publishing' AND frozen_at IS NULL)
       OR (state = 'frozen' AND frozen_at IS NOT NULL))
);

CREATE TABLE mf_training_dataset_split (
    dataset_id TEXT NOT NULL REFERENCES mf_training_dataset(id),
    work_id TEXT NOT NULL REFERENCES mf_source_work(id),
    split TEXT NOT NULL CHECK(split IN ('train', 'validation')),
    assignment_reason TEXT NOT NULL,
    PRIMARY KEY(dataset_id, work_id)
);

CREATE TABLE mf_training_dataset_member (
    dataset_id TEXT NOT NULL REFERENCES mf_training_dataset(id),
    sample_id TEXT NOT NULL,
    sample_record_id TEXT NOT NULL REFERENCES mf_sample_record(id),
    work_id TEXT NOT NULL REFERENCES mf_source_work(id),
    chunk_id TEXT NOT NULL REFERENCES mf_source_chunk(id),
    split TEXT NOT NULL CHECK(split IN ('train', 'validation')),
    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
    record_sha256 TEXT NOT NULL CHECK(length(record_sha256) = 64),
    PRIMARY KEY(dataset_id, sample_id),
    UNIQUE(dataset_id, sample_record_id),
    UNIQUE(dataset_id, ordinal)
);

CREATE TABLE mf_training_dataset_validation (
    id TEXT PRIMARY KEY,
    dataset_id TEXT NOT NULL REFERENCES mf_training_dataset(id),
    validator TEXT NOT NULL,
    version TEXT NOT NULL,
    result TEXT NOT NULL CHECK(result IN ('passed', 'failed')),
    report_asset_relpath TEXT NOT NULL,
    report_sha256 TEXT NOT NULL CHECK(length(report_sha256) = 64),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(dataset_id, validator, version, report_sha256)
);

CREATE TRIGGER mf_training_dataset_owner_insert
BEFORE INSERT ON mf_training_dataset
WHEN NOT EXISTS (
    SELECT 1 FROM mf_work_partition_plan p
    WHERE p.id = NEW.partition_plan_id AND p.project_id = NEW.project_id
      AND p.state = 'frozen'
)
BEGIN SELECT RAISE(ABORT, 'mf_training_dataset_partition_mismatch'); END;

CREATE TRIGGER mf_training_dataset_transition
BEFORE UPDATE ON mf_training_dataset
WHEN OLD.state = 'frozen' OR NEW.state != 'frozen' OR OLD.state != 'publishing'
  OR NEW.id != OLD.id OR NEW.project_id != OLD.project_id
  OR NEW.partition_plan_id != OLD.partition_plan_id
  OR NEW.generation_no != OLD.generation_no OR NEW.purpose != OLD.purpose
  OR NEW.manifest_relpath != OLD.manifest_relpath
  OR NEW.manifest_sha256 != OLD.manifest_sha256 OR NEW.root_sha256 != OLD.root_sha256
  OR NEW.validation_report_relpath != OLD.validation_report_relpath
  OR NEW.validation_report_sha256 != OLD.validation_report_sha256
  OR NEW.member_count != OLD.member_count OR NEW.created_at != OLD.created_at
  OR NEW.frozen_at IS NULL
BEGIN SELECT RAISE(ABORT, 'mf_training_dataset_immutable'); END;
CREATE TRIGGER mf_training_dataset_no_delete BEFORE DELETE ON mf_training_dataset
BEGIN SELECT RAISE(ABORT, 'mf_training_dataset_immutable'); END;

CREATE TRIGGER mf_training_dataset_split_owner_insert
BEFORE INSERT ON mf_training_dataset_split
WHEN NOT EXISTS (
    SELECT 1 FROM mf_training_dataset d
    JOIN mf_work_partition_assignment_snapshot a
      ON a.plan_id = d.partition_plan_id AND a.work_id = NEW.work_id
    WHERE d.id = NEW.dataset_id AND d.state = 'publishing'
      AND a.partition = NEW.split
)
BEGIN SELECT RAISE(ABORT, 'mf_training_dataset_split_mismatch'); END;

CREATE TRIGGER mf_training_dataset_member_owner_insert
BEFORE INSERT ON mf_training_dataset_member
WHEN NOT EXISTS (
    SELECT 1 FROM mf_training_dataset d
    JOIN mf_training_dataset_split s
      ON s.dataset_id = d.id AND s.work_id = NEW.work_id AND s.split = NEW.split
    JOIN mf_sample_record r ON r.id = NEW.sample_record_id
    JOIN mf_source_chunk c ON c.id = NEW.chunk_id AND c.document_id = r.document_id
    JOIN mf_source_document doc ON doc.id = c.document_id AND doc.work_id = NEW.work_id
    WHERE d.id = NEW.dataset_id AND d.state = 'publishing'
      AND r.chunk_id = NEW.chunk_id AND r.project_id = d.project_id
      AND r.review_state = 'accepted'
      AND r.revision_no = (SELECT max(x.revision_no) FROM mf_sample_record x
                           WHERE x.root_id = r.root_id)
      AND EXISTS (
          SELECT 1 FROM mf_sample_record_decision rd WHERE rd.record_id = r.id
            AND rd.authority_kind = 'human_local' AND rd.decision = 'accepted'
            AND rd.expected_review_revision = r.review_revision - 1
      )
)
BEGIN SELECT RAISE(ABORT, 'mf_training_dataset_member_ineligible'); END;

CREATE TRIGGER mf_training_dataset_freeze_complete
BEFORE UPDATE OF state ON mf_training_dataset
WHEN NEW.state = 'frozen' AND (
    (SELECT count(*) FROM mf_training_dataset_member m WHERE m.dataset_id = OLD.id)
        != OLD.member_count
    OR NOT EXISTS (SELECT 1 FROM mf_training_dataset_split s
                   WHERE s.dataset_id = OLD.id AND s.split = 'train')
    OR NOT EXISTS (SELECT 1 FROM mf_training_dataset_split s
                   WHERE s.dataset_id = OLD.id AND s.split = 'validation')
)
BEGIN SELECT RAISE(ABORT, 'mf_training_dataset_incomplete'); END;

CREATE TRIGGER mf_training_dataset_split_immutable_update
BEFORE UPDATE ON mf_training_dataset_split
BEGIN SELECT RAISE(ABORT, 'mf_training_dataset_split_immutable'); END;
CREATE TRIGGER mf_training_dataset_split_immutable_delete
BEFORE DELETE ON mf_training_dataset_split
BEGIN SELECT RAISE(ABORT, 'mf_training_dataset_split_immutable'); END;
CREATE TRIGGER mf_training_dataset_member_immutable_update
BEFORE UPDATE ON mf_training_dataset_member
BEGIN SELECT RAISE(ABORT, 'mf_training_dataset_member_immutable'); END;
CREATE TRIGGER mf_training_dataset_member_immutable_delete
BEFORE DELETE ON mf_training_dataset_member
BEGIN SELECT RAISE(ABORT, 'mf_training_dataset_member_immutable'); END;
CREATE TRIGGER mf_training_dataset_validation_immutable_update
BEFORE UPDATE ON mf_training_dataset_validation
BEGIN SELECT RAISE(ABORT, 'mf_training_dataset_validation_immutable'); END;
CREATE TRIGGER mf_training_dataset_validation_immutable_delete
BEFORE DELETE ON mf_training_dataset_validation
BEGIN SELECT RAISE(ABORT, 'mf_training_dataset_validation_immutable'); END;
