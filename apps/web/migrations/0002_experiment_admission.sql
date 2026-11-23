ALTER TABLE researchers ADD COLUMN plan_tier TEXT NOT NULL DEFAULT 'free' CHECK (plan_tier IN ('free','pro','max'));

CREATE TABLE data_versions (
    data_ref TEXT PRIMARY KEY NOT NULL,
    catalog_ref TEXT NOT NULL,
    manifest_key TEXT UNIQUE NOT NULL,
    published_at TEXT NOT NULL
);

CREATE TABLE experiments (
    experiment_id TEXT PRIMARY KEY NOT NULL,
    researcher_id TEXT NOT NULL REFERENCES researchers(id),
    request_id TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    data_ref TEXT NOT NULL REFERENCES data_versions(data_ref),
    folder_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('factor_evaluation', 'strategy_backtest')),
    name TEXT NOT NULL,
    hypothesis TEXT,
    origin_json TEXT,
    plan_ref TEXT NOT NULL,
    frozen_json TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','running','cancelling','cancelled','failed','succeeded')),
    result_ref TEXT REFERENCES published_results(result_ref),
    metrics_json TEXT NOT NULL DEFAULT '[]',
    error_json TEXT,
    completed_sessions INTEGER NOT NULL DEFAULT 0 CHECK (completed_sessions >= 0),
    total_sessions INTEGER NOT NULL CHECK (total_sessions >= completed_sessions),
    quota_state TEXT NOT NULL DEFAULT 'reserved' CHECK (quota_state IN ('reserved','consumed','released')),
    quota_day TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (researcher_id, request_id),
    FOREIGN KEY (researcher_id, folder_id) REFERENCES research_folders(researcher_id, id),
    CHECK ((state='succeeded') = (result_ref IS NOT NULL))
);

CREATE INDEX experiments_by_owner_created ON experiments(researcher_id, created_at DESC, experiment_id);
CREATE INDEX experiments_by_owner_quota ON experiments(researcher_id, quota_day, quota_state);
CREATE INDEX queued_experiments ON experiments(created_at, experiment_id) WHERE state='queued';
