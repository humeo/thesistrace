CREATE INDEX experiments_by_plan ON experiments(researcher_id, plan_ref);

CREATE TABLE tracking_quota_members (
    researcher_id TEXT NOT NULL REFERENCES researchers(id),
    forward_test_id TEXT NOT NULL,
    selected INTEGER NOT NULL CHECK (selected IN (0, 1)),
    PRIMARY KEY (researcher_id, forward_test_id)
);
