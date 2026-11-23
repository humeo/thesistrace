CREATE TABLE IF NOT EXISTS membership_upgrade_0010 (
  data_ref TEXT PRIMARY KEY NOT NULL,manifest_key TEXT NOT NULL,index_sha256 TEXT NOT NULL CHECK(length(index_sha256)=64)
);
CREATE TABLE membership_upgrade_guard (all_memberships_certified INTEGER CHECK(all_memberships_certified=1));
INSERT INTO membership_upgrade_guard VALUES(NOT EXISTS(
  SELECT 1 FROM data_versions v LEFT JOIN membership_upgrade_0010 u USING(data_ref)
  WHERE u.data_ref IS NULL OR u.manifest_key<>v.manifest_key OR length(u.index_sha256)<>64
));
DROP TABLE membership_upgrade_guard;
CREATE TABLE research_batches (
  batch_id TEXT PRIMARY KEY NOT NULL,
  researcher_id TEXT NOT NULL REFERENCES researchers(id),
  request_id TEXT NOT NULL,
  request_hash TEXT NOT NULL,
  batch_kind TEXT NOT NULL CHECK(batch_kind IN ('factor_evaluation','strategy_sweep','independent_strategies')),
  scope_json TEXT NOT NULL,
  source_scopes TEXT NOT NULL,
  created_at TEXT NOT NULL,
  notify_chat INTEGER NOT NULL CHECK(notify_chat IN (0,1)),
  cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
  UNIQUE(researcher_id,request_id)
);
CREATE INDEX batches_by_owner ON research_batches(researcher_id,created_at DESC,batch_id DESC);
CREATE TABLE batch_members (
  batch_id TEXT NOT NULL REFERENCES research_batches(batch_id),
  ordinal INTEGER NOT NULL,
  item_key TEXT NOT NULL,
  experiment_id TEXT NOT NULL UNIQUE REFERENCES experiments(experiment_id),
  PRIMARY KEY(batch_id,ordinal),
  UNIQUE(batch_id,item_key)
);
CREATE TABLE batch_cancellations (
  researcher_id TEXT NOT NULL REFERENCES researchers(id),
  request_id TEXT NOT NULL,
  batch_id TEXT NOT NULL REFERENCES research_batches(batch_id),
  state TEXT NOT NULL,
  PRIMARY KEY(researcher_id,request_id)
);
CREATE VIEW batch_counts AS
SELECT m.batch_id,COUNT(*) AS total,
  COUNT(*) FILTER (WHERE e.state='queued') AS queued,
  COUNT(*) FILTER (WHERE e.state='running') AS running,
  COUNT(*) FILTER (WHERE e.state='cancelling') AS cancelling,
  COUNT(*) FILTER (WHERE e.state='succeeded') AS succeeded,
  COUNT(*) FILTER (WHERE e.state='failed') AS failed,
  COUNT(*) FILTER (WHERE e.state='cancelled') AS cancelled
FROM batch_members m JOIN experiments e USING(experiment_id) GROUP BY m.batch_id;
CREATE VIEW batch_progress AS
SELECT b.*,c.total,c.queued,c.running,c.cancelling,c.succeeded,c.failed,c.cancelled,
  CASE
    WHEN c.queued=c.total THEN 'queued'
    WHEN c.queued+c.running+c.cancelling>0 THEN CASE WHEN b.cancel_requested=1 THEN 'cancelling' ELSE 'running' END
    WHEN b.cancel_requested=1 AND c.cancelled>0 THEN 'cancelled'
    WHEN c.succeeded=c.total THEN 'succeeded'
    WHEN c.cancelled=c.total THEN 'cancelled'
    WHEN c.succeeded>0 THEN 'completed_with_failures'
    ELSE 'failed'
  END AS state
FROM research_batches b JOIN batch_counts c USING(batch_id);

CREATE VIEW batch_list_fields AS
SELECT researcher_id,batch_id,json_object('state',state,'counts',json_object(
  'queued',queued,'running',running,'cancelling',cancelling,'succeeded',succeeded,'failed',failed,'cancelled',cancelled)) AS fields
FROM batch_progress;
CREATE TRIGGER change_batch_list_row AFTER UPDATE OF state ON experiments
WHEN OLD.state<>NEW.state AND EXISTS(SELECT 1 FROM batch_members WHERE experiment_id=NEW.experiment_id)
BEGIN
  INSERT INTO research_list_revisions(researcher_id,resource,id,fields)
  SELECT researcher_id,'batch',batch_id,fields FROM batch_list_fields
  WHERE batch_id=(SELECT batch_id FROM batch_members WHERE experiment_id=NEW.experiment_id);
END;

-- Preserve pending deliveries, delivery leases and acknowledgements while adding batch targets.
DROP TRIGGER notify_experiment_finished;
ALTER TABLE research_events RENAME TO previous_research_events;
CREATE TABLE research_events (
  event_id TEXT PRIMARY KEY NOT NULL,
  event_type TEXT NOT NULL CHECK(event_type IN ('experiment.finished','batch.finished')),
  researcher_id TEXT NOT NULL REFERENCES researchers(id),
  request_id TEXT NOT NULL,
  experiment_id TEXT UNIQUE,
  state TEXT NOT NULL CHECK(state IN ('succeeded','failed','completed_with_failures','cancelled')),
  result_ref TEXT,
  next_delivery INTEGER NOT NULL DEFAULT 0,
  delivered_at INTEGER,
  batch_id TEXT UNIQUE REFERENCES research_batches(batch_id),
  CHECK((event_type='experiment.finished' AND experiment_id IS NOT NULL AND batch_id IS NULL)
     OR (event_type='batch.finished' AND batch_id IS NOT NULL AND experiment_id IS NULL))
);
INSERT INTO research_events(event_id,event_type,researcher_id,request_id,experiment_id,state,result_ref,next_delivery,delivered_at)
  SELECT event_id,event_type,researcher_id,request_id,experiment_id,state,result_ref,next_delivery,delivered_at FROM previous_research_events;
DROP TABLE previous_research_events;
CREATE INDEX research_events_due ON research_events(next_delivery,event_id) WHERE delivered_at IS NULL;
CREATE TRIGGER notify_experiment_finished AFTER UPDATE OF state ON experiments
WHEN NEW.notify_chat=1 AND OLD.state NOT IN ('succeeded','failed','cancelled') AND NEW.state IN ('succeeded','failed','cancelled')
BEGIN
  INSERT INTO research_events(event_id,event_type,researcher_id,request_id,experiment_id,state,result_ref)
  VALUES ('experiment.finished.'||NEW.experiment_id,'experiment.finished',NEW.researcher_id,NEW.request_id,NEW.experiment_id,NEW.state,NEW.result_ref);
END;
CREATE TRIGGER notify_batch_finished AFTER UPDATE OF state ON experiments
WHEN OLD.state NOT IN ('succeeded','failed','cancelled') AND NEW.state IN ('succeeded','failed','cancelled')
  AND EXISTS(SELECT 1 FROM batch_members WHERE experiment_id=NEW.experiment_id)
BEGIN
  INSERT INTO research_events(event_id,event_type,researcher_id,request_id,batch_id,state)
  SELECT 'batch.finished.'||p.batch_id,'batch.finished',p.researcher_id,p.request_id,p.batch_id,p.state
  FROM batch_progress p WHERE p.batch_id=(SELECT batch_id FROM batch_members WHERE experiment_id=NEW.experiment_id)
    AND p.notify_chat=1 AND p.queued+p.running+p.cancelling=0
  ON CONFLICT(event_id) DO NOTHING;
END;
