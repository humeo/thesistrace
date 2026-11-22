CREATE TABLE research_runs.result_versions (
    public_ref text PRIMARY KEY REFERENCES publication.manifests(sha256) ON DELETE CASCADE,
    header_ref text NOT NULL REFERENCES publication.manifests(sha256),
    rows_ref text NOT NULL REFERENCES publication.manifests(sha256),
    data_ref text NOT NULL
);
