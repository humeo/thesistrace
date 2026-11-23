CREATE TABLE report_evidence (
    evidence_ref TEXT PRIMARY KEY NOT NULL,
    result_ref TEXT NOT NULL REFERENCES published_results(result_ref) ON DELETE CASCADE,
    table_name TEXT NOT NULL,
    availability TEXT NOT NULL CHECK(availability IN ('available','not_recorded')),
    expires_at TEXT,
    object_key TEXT,
    purged_at TEXT,
    UNIQUE(result_ref,table_name),
    CHECK((object_key IS NOT NULL)=(availability='available')),
    CHECK(expires_at IS NULL OR availability='available')
);
CREATE INDEX report_evidence_expiry ON report_evidence(expires_at) WHERE expires_at IS NOT NULL AND purged_at IS NULL;

-- The offline certifier reads every original R2 manifest and adds byte-range indexes without
-- modifying the old objects. Staging is empty on a new installation.
CREATE TABLE IF NOT EXISTS report_upgrade_0008 (
    result_ref TEXT PRIMARY KEY, old_key TEXT NOT NULL, new_key TEXT NOT NULL,
    completed_at TEXT NOT NULL, evidence_json TEXT NOT NULL
);
CREATE TABLE report_upgrade_guard (all_versions_certified INTEGER CHECK(all_versions_certified=1));
INSERT INTO report_upgrade_guard VALUES(NOT EXISTS (
    SELECT 1 FROM published_results p LEFT JOIN report_upgrade_0008 u USING(result_ref)
    WHERE u.old_key IS NULL OR u.old_key<>p.manifest_key
));
UPDATE published_results AS p SET (manifest_key,published_at)=(
    SELECT new_key,completed_at FROM report_upgrade_0008 u WHERE u.result_ref=p.result_ref
);
-- A retained experiment can have several reports. The corrected completion times may
-- change which version appears on the current list. An open list keeps its old revision.
INSERT INTO research_list_revisions(researcher_id,resource,id,fields)
    SELECT current.researcher_id,'experiment',current.id,current.fields
    FROM current_experiment_list_fields current JOIN research_list_revisions previous
      ON previous.researcher_id=current.researcher_id AND previous.id=current.id
      AND previous.resource='experiment' AND previous.next_seq IS NULL
    WHERE current.fields<>previous.fields AND NOT EXISTS(
      SELECT 1 FROM experiments e WHERE e.experiment_id=current.id AND e.researcher_id=current.researcher_id
    );
INSERT INTO report_evidence(evidence_ref,result_ref,table_name,availability,expires_at,object_key)
    SELECT json_extract(t.value,'$.ref'),p.result_ref,json_extract(t.value,'$.table'),
           json_extract(t.value,'$.availability'),
           CASE WHEN json_extract(t.value,'$.table')='factor_samples' AND json_extract(t.value,'$.availability')='available'
           THEN strftime('%Y-%m-%dT%H:%M:%fZ',p.published_at,'+7 days') END,json_extract(t.value,'$.key')
    FROM published_results p JOIN report_upgrade_0008 u USING(result_ref),json_each(u.evidence_json) t;
DROP TABLE report_upgrade_guard;
DROP TABLE report_upgrade_0008;
