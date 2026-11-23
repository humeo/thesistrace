ALTER TABLE research_runs.owner_receipts ADD CONSTRAINT owner_receipts_source_grants CHECK (
    operation NOT IN ('deleted_submission','start_forward')
    OR (outcome ? 'source_grants' AND jsonb_typeof(outcome->'source_grants') = 'array')
);
