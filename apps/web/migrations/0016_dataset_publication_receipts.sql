-- Stop old data workers before changing the internal publication protocol.
CREATE TABLE dataset_publication_upgrade_guard (
    no_active_legacy_leases INTEGER NOT NULL CHECK(no_active_legacy_leases=1)
);
INSERT INTO dataset_publication_upgrade_guard VALUES(NOT EXISTS (
    SELECT 1 FROM dataset_refreshes WHERE status='running' AND lease_expires>unixepoch()
));
DROP TABLE dataset_publication_upgrade_guard;

DROP TRIGGER discard_dataset_inventory;
DROP TABLE dataset_inventory_members;
ALTER TABLE dataset_refreshes DROP COLUMN verified_pages;
CREATE INDEX dataset_refresh_lease ON dataset_refreshes(lease_id,lease_node);
