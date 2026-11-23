-- Prepare one verified receipt for every retained 0009 data version before cutover.
CREATE TABLE IF NOT EXISTS settlement_upgrade_0009 (
    data_ref TEXT PRIMARY KEY NOT NULL,
    manifest_key TEXT NOT NULL,
    index_sha256 TEXT NOT NULL CHECK(length(index_sha256)=64)
);
CREATE TABLE settlement_upgrade_guard (all_settlements_certified INTEGER CHECK(all_settlements_certified=1));
INSERT INTO settlement_upgrade_guard VALUES(NOT EXISTS (
    SELECT 1 FROM data_versions v LEFT JOIN settlement_upgrade_0009 u USING(data_ref)
    WHERE u.data_ref IS NULL OR u.manifest_key<>v.manifest_key OR length(u.index_sha256)<>64
));
DROP TABLE settlement_upgrade_guard;
