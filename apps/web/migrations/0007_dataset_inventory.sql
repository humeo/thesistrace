CREATE TABLE dataset_inventories (
    data_ref TEXT PRIMARY KEY NOT NULL REFERENCES data_versions(data_ref),
    lease_id TEXT NOT NULL UNIQUE,
    release_sha256 TEXT NOT NULL
);
INSERT INTO dataset_inventories(data_ref,lease_id,release_sha256)
    SELECT published_ref,lease_id,release_sha256 FROM dataset_refreshes WHERE status='succeeded' AND outcome='published';
CREATE TRIGGER retain_dataset_inventory AFTER UPDATE OF status ON dataset_refreshes
WHEN NEW.status='succeeded' AND NEW.outcome='published'
BEGIN
    INSERT INTO dataset_inventories(data_ref,lease_id,release_sha256)
        VALUES(NEW.published_ref,NEW.lease_id,NEW.release_sha256);
END;

-- Temporary membership proof for a single publication attempt.
CREATE TABLE dataset_inventory_members (
    lease_id TEXT NOT NULL,
    object_key TEXT NOT NULL,
    present INTEGER NOT NULL CHECK (present IN (0,1)),
    PRIMARY KEY (lease_id, object_key)
) WITHOUT ROWID;
CREATE TRIGGER discard_dataset_inventory AFTER UPDATE OF status,lease_id ON dataset_refreshes
WHEN OLD.lease_id IS NOT NULL AND (OLD.lease_id IS NOT NEW.lease_id OR NEW.status<>'running')
BEGIN
    DELETE FROM dataset_inventory_members WHERE lease_id=OLD.lease_id;
END;

CREATE INDEX data_versions_by_catalog ON data_versions(catalog_ref,published_at DESC,data_ref DESC);
CREATE TABLE dataset_search_bounds (
    data_ref TEXT PRIMARY KEY NOT NULL REFERENCES data_versions(data_ref),
    first_session TEXT NOT NULL,
    last_session TEXT NOT NULL,
    fields_json TEXT NOT NULL CHECK (json_valid(fields_json)),
    coverage_json TEXT NOT NULL CHECK (json_valid(coverage_json))
);
