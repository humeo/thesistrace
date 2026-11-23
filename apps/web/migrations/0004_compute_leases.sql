CREATE TABLE compute_nodes (
    node_id TEXT PRIMARY KEY NOT NULL,
    token_sha256 TEXT NOT NULL UNIQUE CHECK (length(token_sha256)=64)
);
ALTER TABLE experiments ADD COLUMN lease_id TEXT;
ALTER TABLE experiments ADD COLUMN lease_node TEXT;
ALTER TABLE experiments ADD COLUMN lease_expires INTEGER;
CREATE INDEX expired_compute_leases ON experiments(lease_expires) WHERE state='running';
