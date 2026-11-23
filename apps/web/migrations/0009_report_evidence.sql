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
-- Accepted factor reports from 0008 used this immutable evidence reference and file layout.
INSERT INTO report_evidence(evidence_ref,result_ref,table_name,availability,expires_at,object_key)
    SELECT 'factor_samples.'||e.result_ref,e.result_ref,'factor_samples',
      CASE json_extract(e.frozen_json,'$.run.evidence_level') WHEN 'detailed' THEN 'available' ELSE 'not_recorded' END,
      CASE json_extract(e.frozen_json,'$.run.evidence_level') WHEN 'detailed' THEN strftime('%Y-%m-%dT%H:%M:%fZ',p.published_at,'+7 days') END,
      CASE json_extract(e.frozen_json,'$.run.evidence_level') WHEN 'detailed' THEN
        'attempts/'||e.experiment_id||'/'||e.lease_id||'/factor_samples.json' END
    FROM experiments e JOIN published_results p ON e.result_ref=p.result_ref
    WHERE e.kind='factor_evaluation' AND e.state='succeeded';
