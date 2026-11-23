CREATE TABLE researchers (
    id TEXT PRIMARY KEY NOT NULL,
    workos_subject TEXT NOT NULL UNIQUE
);

CREATE TABLE research_folders (
    researcher_id TEXT NOT NULL REFERENCES researchers(id),
    id TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('default', 'regular', 'batch_system')),
    PRIMARY KEY (researcher_id, id)
);

CREATE TABLE published_results (
    result_ref TEXT PRIMARY KEY NOT NULL,
    researcher_id TEXT NOT NULL REFERENCES researchers(id),
    owner_kind TEXT NOT NULL CHECK (owner_kind IN ('experiment', 'forward_test')),
    owner_id TEXT NOT NULL,
    name TEXT NOT NULL,
    published_at TEXT NOT NULL,
    manifest_key TEXT NOT NULL UNIQUE
);

CREATE INDEX results_by_owner ON published_results
    (researcher_id, owner_kind, published_at DESC, result_ref);
