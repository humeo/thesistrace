CREATE TABLE dataset_refreshes (
    idempotency_key TEXT PRIMARY KEY NOT NULL,
    as_of TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    retry_of TEXT REFERENCES dataset_refreshes(idempotency_key),
    status TEXT NOT NULL DEFAULT 'accepted'
        CHECK (status IN ('accepted','running','succeeded','failed','cancelled')),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    base_ref TEXT REFERENCES data_versions(data_ref),
    published_ref TEXT REFERENCES data_versions(data_ref),
    outcome TEXT CHECK (outcome IN ('published','no_change')),
    failure_code TEXT,
    phase TEXT,
    stages_json TEXT NOT NULL DEFAULT '{}',
    release_sha256 TEXT,
    verified_pages INTEGER NOT NULL DEFAULT 0 CHECK (verified_pages >= 0),
    lease_id TEXT,
    lease_node TEXT REFERENCES compute_nodes(node_id),
    lease_expires INTEGER,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX data_refresh_history ON dataset_refreshes(created_at DESC,idempotency_key DESC);
CREATE INDEX data_refresh_queue ON dataset_refreshes(status,created_at,idempotency_key);
CREATE INDEX data_version_history ON data_versions(published_at DESC,data_ref DESC);
