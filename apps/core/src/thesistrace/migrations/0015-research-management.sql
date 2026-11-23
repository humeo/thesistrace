ALTER TABLE research_runs.runs ADD COLUMN hypothesis text;
UPDATE research_runs.runs SET hypothesis = immutable_input->>'hypothesis';
ALTER TABLE research_runs.runs DROP COLUMN search_notes;
ALTER TABLE research_runs.runs ADD COLUMN search_notes text
    GENERATED ALWAYS AS (lower(hypothesis)) STORED;
CREATE INDEX research_runs_search_idx ON research_runs.runs USING gin (
    lower(name) research_runs.gin_trgm_ops, search_notes research_runs.gin_trgm_ops,
    search_formula research_runs.gin_trgm_ops
);
ALTER TABLE research_runs.run_ownership ADD COLUMN deleted_result_ref text;
CREATE TABLE research_runs.owner_receipts (
    researcher_id uuid NOT NULL REFERENCES researchers.researchers(id),
    operation text NOT NULL,
    request_id text NOT NULL,
    fingerprint text NOT NULL,
    outcome jsonb NOT NULL,
    PRIMARY KEY (researcher_id, operation, request_id)
);
