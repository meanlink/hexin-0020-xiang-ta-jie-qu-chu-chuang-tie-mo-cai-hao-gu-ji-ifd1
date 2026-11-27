CREATE TABLE IF NOT EXISTS scrap_model_versions (
    code text PRIMARY KEY,
    state text NOT NULL CHECK (state IN ('candidate', 'active', 'retired')),
    artifact bytea NOT NULL,
    hyperparams jsonb NOT NULL,
    feature_bounds jsonb NOT NULL,
    training_digest text NOT NULL,
    training_rows integer NOT NULL CHECK (training_rows >= 45),
    holdout_rows integer NOT NULL CHECK (holdout_rows >= 0),
    metrics jsonb NOT NULL,
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    activated_at timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS unique_active_scrap_model
    ON scrap_model_versions (state) WHERE state = 'active';

CREATE TABLE IF NOT EXISTS trial_batches (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    note text,
    sealed boolean NOT NULL DEFAULT false,
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS trial_cut_samples (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    batch_id bigint NOT NULL REFERENCES trial_batches(id),
    feed_mm integer NOT NULL CHECK (feed_mm > 0),
    usable_width_mm integer NOT NULL CHECK (usable_width_mm > 0),
    cross_web_mm integer NOT NULL CHECK (cross_web_mm > 0),
    bevel_mm integer NOT NULL CHECK (bevel_mm >= 0),
    thickness_um integer NOT NULL CHECK (thickness_um > 0),
    panels integer NOT NULL CHECK (panels IN (1, 2)),
    loss_mm integer NOT NULL CHECK (loss_mm >= 0),
    CHECK (cross_web_mm <= usable_width_mm),
    UNIQUE (batch_id, feed_mm, usable_width_mm, cross_web_mm, bevel_mm, thickness_um, panels, loss_mm)
);

CREATE TABLE IF NOT EXISTS model_reviews (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    candidate_version text NOT NULL REFERENCES scrap_model_versions(code),
    baseline_version text NOT NULL REFERENCES scrap_model_versions(code),
    trial_batch_id bigint NOT NULL REFERENCES trial_batches(id),
    state text NOT NULL CHECK (state IN ('running', 'passed', 'failed', 'returned')),
    sealed_digest text NOT NULL,
    metrics jsonb,
    failure_reason text,
    created_by text NOT NULL,
    decided_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    CHECK (candidate_version <> baseline_version),
    CHECK (state = 'running' OR completed_at IS NOT NULL),
    CHECK (state IN ('running', 'passed') OR failure_reason IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_running_review_per_candidate
    ON model_reviews (candidate_version) WHERE state = 'running';

CREATE TABLE IF NOT EXISTS model_review_samples (
    review_id bigint NOT NULL REFERENCES model_reviews(id) ON DELETE CASCADE,
    sample_no integer NOT NULL CHECK (sample_no >= 1),
    feed_mm integer NOT NULL CHECK (feed_mm > 0),
    usable_width_mm integer NOT NULL CHECK (usable_width_mm > 0),
    cross_web_mm integer NOT NULL CHECK (cross_web_mm > 0),
    bevel_mm integer NOT NULL CHECK (bevel_mm >= 0),
    thickness_um integer NOT NULL CHECK (thickness_um > 0),
    panels integer NOT NULL CHECK (panels IN (1, 2)),
    loss_mm integer NOT NULL CHECK (loss_mm >= 0),
    baseline_pred_mm integer CHECK (baseline_pred_mm >= 0),
    candidate_pred_mm integer CHECK (candidate_pred_mm >= 0),
    PRIMARY KEY (review_id, sample_no)
);

ALTER TABLE cut_sheets
    ADD COLUMN IF NOT EXISTS model_version_code text REFERENCES scrap_model_versions(code);
