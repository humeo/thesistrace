CREATE TABLE IF NOT EXISTS forward_upgrade_0011 (
  data_ref TEXT PRIMARY KEY NOT NULL,manifest_key TEXT NOT NULL,index_sha256 TEXT NOT NULL CHECK(length(index_sha256)=64)
);
CREATE TABLE forward_upgrade_guard (all_forward_inputs_certified INTEGER CHECK(all_forward_inputs_certified=1));
INSERT INTO forward_upgrade_guard VALUES(NOT EXISTS(
  SELECT 1 FROM data_versions v LEFT JOIN forward_upgrade_0011 u USING(data_ref)
  WHERE u.data_ref IS NULL OR u.manifest_key<>v.manifest_key OR length(u.index_sha256)<>64
));
DROP TABLE forward_upgrade_guard;
CREATE TABLE forward_coverage_index (
  data_ref TEXT PRIMARY KEY NOT NULL REFERENCES data_versions(data_ref),index_sha256 TEXT NOT NULL CHECK(length(index_sha256)=64)
);
INSERT INTO forward_coverage_index SELECT data_ref,index_sha256 FROM forward_upgrade_0011;

CREATE TABLE forward_tests (
  id TEXT PRIMARY KEY NOT NULL,
  researcher_id TEXT NOT NULL REFERENCES researchers(id),
  registered_at TEXT NOT NULL, first_session TEXT NOT NULL, data_source_ref TEXT NOT NULL,
  start_key TEXT NOT NULL,
  plan_ref TEXT NOT NULL, frozen_json TEXT NOT NULL, source_scopes TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('active','blocked','stopping','stopped')),
  decision_through TEXT, data_through TEXT, result_ref TEXT REFERENCES published_results(result_ref),
  last_advance TEXT, blocked_reason TEXT, stop_cutoff TEXT, deleted_at TEXT,
  revision INTEGER NOT NULL DEFAULT 0,
  UNIQUE(researcher_id,start_key)
);
CREATE TRIGGER release_tracking_slot AFTER UPDATE OF state ON forward_tests
WHEN NEW.state='stopped' AND OLD.state<>'stopped' BEGIN
  DELETE FROM tracking_quota_members WHERE researcher_id=NEW.researcher_id AND forward_test_id=NEW.id;
END;
CREATE INDEX forward_tests_owner ON forward_tests(researcher_id,registered_at DESC,id);
CREATE INDEX forward_tests_plan ON forward_tests(researcher_id,plan_ref) WHERE deleted_at IS NULL;
CREATE TABLE forward_commands (
  researcher_id TEXT NOT NULL REFERENCES researchers(id),operation TEXT NOT NULL,request_id TEXT NOT NULL,
  nonce TEXT NOT NULL UNIQUE, request_hash TEXT NOT NULL,track_id TEXT NOT NULL REFERENCES forward_tests(id),receipt TEXT NOT NULL,
  PRIMARY KEY(researcher_id,operation,request_id)
);
CREATE TABLE forward_advances (
  id TEXT PRIMARY KEY NOT NULL, track_id TEXT NOT NULL REFERENCES forward_tests(id), created_at TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('queued','running','succeeded','blocked','cancelled')),
  target_json TEXT NOT NULL, frozen_json TEXT NOT NULL, predecessor_ref TEXT, after_target_gap TEXT,
  lease_node TEXT,lease_id TEXT,lease_expires INTEGER
);
CREATE UNIQUE INDEX forward_active_advance ON forward_advances(track_id) WHERE state IN ('queued','running','blocked');
CREATE INDEX forward_claim ON forward_advances(state,created_at,id);
CREATE TABLE forward_publications (
  seq INTEGER PRIMARY KEY, track_id TEXT NOT NULL REFERENCES forward_tests(id),
  result_ref TEXT NOT NULL UNIQUE REFERENCES published_results(result_ref), from_session TEXT NOT NULL, decision_through TEXT NOT NULL,
  checkpoint_key TEXT NOT NULL, checkpoint_etag TEXT NOT NULL, UNIQUE(track_id,decision_through)
);
-- A standalone publication supplies its complete rows. Each live advance contributes
-- one immutable segment to the series of its tracking account.
CREATE TABLE tracking_report_segments (
  seq INTEGER PRIMARY KEY,result_ref TEXT NOT NULL UNIQUE REFERENCES published_results(result_ref),series TEXT NOT NULL,from_session TEXT,through_session TEXT
);
CREATE INDEX tracking_series_order ON tracking_report_segments(series,seq);
INSERT INTO tracking_report_segments(result_ref,series)
  SELECT result_ref,'report/'||result_ref FROM published_results WHERE owner_kind='forward_test' ORDER BY rowid;
CREATE TRIGGER index_tracking_result AFTER INSERT ON published_results WHEN NEW.owner_kind='forward_test' BEGIN
  INSERT INTO tracking_report_segments(result_ref,series) VALUES(NEW.result_ref,'report/'||NEW.result_ref);
END;
CREATE TRIGGER link_tracking_advance AFTER INSERT ON forward_publications BEGIN
  UPDATE tracking_report_segments SET series='track/'||NEW.track_id,from_session=NEW.from_session,through_session=NEW.decision_through WHERE result_ref=NEW.result_ref;
END;
CREATE VIEW forward_list_fields AS SELECT researcher_id,id,json_object('state',state,'decision_through',decision_through,
  'data_through',data_through,'result_ref',result_ref,'deleted',deleted_at IS NOT NULL) AS fields FROM forward_tests;
CREATE TRIGGER add_forward_list_row AFTER INSERT ON forward_tests BEGIN
  INSERT INTO research_list_revisions(researcher_id,resource,id,fields)
    SELECT researcher_id,'forward',id,fields FROM forward_list_fields WHERE id=NEW.id;
END;
CREATE TRIGGER change_forward_list_row AFTER UPDATE OF state,decision_through,data_through,result_ref,deleted_at ON forward_tests
WHEN OLD.state<>NEW.state OR OLD.decision_through IS NOT NEW.decision_through OR OLD.data_through IS NOT NEW.data_through
  OR OLD.result_ref IS NOT NEW.result_ref OR OLD.deleted_at IS NOT NEW.deleted_at
BEGIN
  INSERT INTO research_list_revisions(researcher_id,resource,id,fields)
    SELECT researcher_id,'forward',id,fields FROM forward_list_fields WHERE id=NEW.id;
END;
