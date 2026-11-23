-- A completed batch keeps its member outcome after the experiment itself is erased.
CREATE TABLE erased_batch_members (
  batch_id TEXT NOT NULL REFERENCES research_batches(batch_id),
  ordinal INTEGER NOT NULL,
  item_key TEXT NOT NULL,
  experiment_id TEXT NOT NULL UNIQUE,
  state TEXT NOT NULL CHECK(state IN ('succeeded','failed','cancelled')),
  result_ref TEXT,
  error_json TEXT,
  PRIMARY KEY(batch_id,ordinal),
  UNIQUE(batch_id,item_key)
);
CREATE VIEW batch_member_outcomes AS
  SELECT m.batch_id,m.ordinal,m.item_key,m.experiment_id,e.state,e.result_ref,e.error_json
  FROM batch_members m JOIN experiments e USING(experiment_id)
  UNION ALL
  SELECT batch_id,ordinal,item_key,experiment_id,state,result_ref,error_json FROM erased_batch_members;
DROP VIEW batch_counts;
CREATE VIEW batch_counts AS
SELECT batch_id,COUNT(*) AS total,
  COUNT(*) FILTER (WHERE state='queued') AS queued,
  COUNT(*) FILTER (WHERE state='running') AS running,
  COUNT(*) FILTER (WHERE state='cancelling') AS cancelling,
  COUNT(*) FILTER (WHERE state='succeeded') AS succeeded,
  COUNT(*) FILTER (WHERE state='failed') AS failed,
  COUNT(*) FILTER (WHERE state='cancelled') AS cancelled
FROM batch_member_outcomes GROUP BY batch_id;

UPDATE forward_tests SET frozen_json=json_set(frozen_json,'$.calculation_initial_state',json_extract(frozen_json,'$.initial_state'));
CREATE TABLE retained_workspace_import (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  backup_sha256 TEXT NOT NULL, selection_sha256 TEXT NOT NULL,
  package_sha256 TEXT NOT NULL CHECK(length(package_sha256)=64),
  source_version TEXT NOT NULL,target_version TEXT NOT NULL,counts_json TEXT NOT NULL,
  imported_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
