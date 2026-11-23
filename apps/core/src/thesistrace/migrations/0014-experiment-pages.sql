ALTER TABLE research_runs.runs
    ADD COLUMN report_metrics jsonb NOT NULL DEFAULT '[]'::jsonb
    CHECK (jsonb_typeof(report_metrics) = 'array');

CREATE TABLE research_runs.list_snapshots (
    id uuid PRIMARY KEY,
    expires_at timestamptz NOT NULL DEFAULT (now() + interval '15 minutes')
);
CREATE INDEX list_snapshots_expiry ON research_runs.list_snapshots (expires_at);

CREATE TABLE research_runs.list_snapshot_rows (
    snapshot_id uuid NOT NULL REFERENCES research_runs.list_snapshots(id) ON DELETE CASCADE,
    ordinal bigint NOT NULL,
    value jsonb NOT NULL,
    PRIMARY KEY (snapshot_id, ordinal)
);
