ALTER TABLE mf0_training_experiment ADD COLUMN template_id TEXT;
ALTER TABLE mf0_training_experiment ADD COLUMN template_catalog_sha256 TEXT
    CHECK(template_catalog_sha256 IS NULL OR length(template_catalog_sha256) = 64);
ALTER TABLE mf0_training_experiment ADD COLUMN estimate_json TEXT;
ALTER TABLE mf0_training_experiment ADD COLUMN estimate_sha256 TEXT
    CHECK(estimate_sha256 IS NULL OR length(estimate_sha256) = 64);

CREATE TRIGGER mf5_training_experiment_template_estimate_frozen
BEFORE UPDATE ON mf0_training_experiment
WHEN NOT (
    OLD.template_id IS NULL
    AND OLD.template_catalog_sha256 IS NULL
    AND OLD.estimate_json IS NULL
    AND OLD.estimate_sha256 IS NULL
    AND NEW.template_id IS NULL
    AND NEW.template_catalog_sha256 IS NOT NULL
    AND NEW.estimate_json IS NOT NULL
    AND NEW.estimate_sha256 IS NOT NULL
) AND (
    NEW.template_id IS NOT OLD.template_id
    OR NEW.template_catalog_sha256 IS NOT OLD.template_catalog_sha256
    OR NEW.estimate_json IS NOT OLD.estimate_json
    OR NEW.estimate_sha256 IS NOT OLD.estimate_sha256
)
BEGIN
    SELECT RAISE(ABORT, 'mf5_training_experiment_template_estimate_frozen');
END;
