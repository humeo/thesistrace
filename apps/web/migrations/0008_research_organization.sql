ALTER TABLE experiments ADD COLUMN deleted_at TEXT;

CREATE TABLE organization_receipts (
    researcher_id TEXT NOT NULL REFERENCES researchers(id),
    operation TEXT NOT NULL,
    request_id TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    receipt_json TEXT NOT NULL,
    PRIMARY KEY(researcher_id, operation, request_id)
) WITHOUT ROWID;

CREATE UNIQUE INDEX unique_folder_name ON research_folders(researcher_id, name COLLATE NOCASE);
-- SQLite's date functions round fractional seconds. Convert the whole second to UTC,
-- then attach the original fractional digits so different offsets and submilliseconds sort correctly.
ALTER TABLE published_results ADD COLUMN published_sort_time TEXT GENERATED ALWAYS AS (
    strftime('%Y-%m-%dT%H:%M:%S',CASE WHEN length(published_at)=10 THEN published_at ELSE
      substr(published_at,1,19)||CASE WHEN substr(published_at,-6,1) IN ('+','-') THEN substr(published_at,-6) ELSE 'Z' END END)
    ||'.'||CASE WHEN substr(published_at,20,1)='.' THEN rtrim(substr(published_at,21,length(published_at)-20-
      CASE WHEN substr(published_at,-6,1) IN ('+','-') THEN 6 ELSE 1 END),'0') ELSE '' END
) VIRTUAL;
ALTER TABLE experiments ADD COLUMN created_sort_time TEXT GENERATED ALWAYS AS (
    strftime('%Y-%m-%dT%H:%M:%S',CASE WHEN length(created_at)=10 THEN created_at ELSE
      substr(created_at,1,19)||CASE WHEN substr(created_at,-6,1) IN ('+','-') THEN substr(created_at,-6) ELSE 'Z' END END)
    ||'.'||CASE WHEN substr(created_at,20,1)='.' THEN rtrim(substr(created_at,21,length(created_at)-20-
      CASE WHEN substr(created_at,-6,1) IN ('+','-') THEN 6 ELSE 1 END),'0') ELSE '' END
) VIRTUAL;
CREATE INDEX experiment_publications_by_date ON published_results(researcher_id,owner_id,published_sort_time DESC,result_ref DESC)
    WHERE owner_kind='experiment';

-- Only mutable list fields are versioned. Plans, scalar values and files remain in their original stores.
CREATE TABLE research_list_revisions (
    seq INTEGER PRIMARY KEY,
    researcher_id TEXT NOT NULL,
    resource TEXT NOT NULL,
    id TEXT NOT NULL,
    fields TEXT NOT NULL,
    next_seq INTEGER,
    retired_at INTEGER
);
CREATE INDEX research_list_range ON research_list_revisions(researcher_id,resource,next_seq,seq);
CREATE UNIQUE INDEX research_list_current ON research_list_revisions(researcher_id,resource,id) WHERE next_seq IS NULL;
CREATE INDEX research_list_expiry ON research_list_revisions(retired_at) WHERE retired_at IS NOT NULL;

CREATE TRIGGER advance_list_revision BEFORE INSERT ON research_list_revisions
BEGIN
    UPDATE research_list_revisions SET next_seq=(SELECT COALESCE(MAX(seq),0)+1 FROM research_list_revisions),retired_at=unixepoch()
    WHERE researcher_id=NEW.researcher_id AND resource=NEW.resource AND id=NEW.id AND next_seq IS NULL;
END;

CREATE VIEW current_experiment_list_fields AS
    SELECT researcher_id, experiment_id AS id,json_object('name',name,'folder_id',folder_id,'hypothesis',hypothesis,
        'state',state,'data_ref',data_ref,'result_ref',result_ref,'deleted',deleted_at IS NOT NULL) AS fields FROM experiments
    UNION ALL
    SELECT researcher_id,owner_id,json_object('name',name,'state','succeeded','result_ref',result_ref,'folder_id','folder_default')
    FROM published_results r WHERE owner_kind='experiment' AND NOT EXISTS (
        SELECT 1 FROM experiments e WHERE e.researcher_id=r.researcher_id AND e.experiment_id=r.owner_id)
    AND r.result_ref=(SELECT p.result_ref FROM published_results p WHERE p.owner_kind='experiment'
        AND p.owner_id=r.owner_id AND p.researcher_id=r.researcher_id ORDER BY p.published_sort_time DESC,p.result_ref DESC LIMIT 1);

INSERT INTO research_list_revisions(researcher_id,resource,id,fields)
    SELECT researcher_id,'experiment',id,fields FROM current_experiment_list_fields;
INSERT INTO research_list_revisions(researcher_id,resource,id,fields)
    SELECT researcher_id,'folder',id,json_object('name',name,'kind',kind) FROM research_folders;

CREATE TRIGGER add_experiment_list_row AFTER INSERT ON experiments
BEGIN
    INSERT INTO research_list_revisions(researcher_id,resource,id,fields)
    SELECT researcher_id,'experiment',id,fields FROM current_experiment_list_fields WHERE researcher_id=NEW.researcher_id AND id=NEW.experiment_id;
END;
CREATE TRIGGER change_experiment_list_row AFTER UPDATE OF name,folder_id,hypothesis,state,data_ref,result_ref,deleted_at ON experiments
WHEN OLD.name<>NEW.name OR OLD.folder_id<>NEW.folder_id OR OLD.hypothesis IS NOT NEW.hypothesis OR OLD.state<>NEW.state
    OR OLD.data_ref IS NOT NEW.data_ref OR OLD.result_ref IS NOT NEW.result_ref OR OLD.deleted_at IS NOT NEW.deleted_at
BEGIN
    INSERT INTO research_list_revisions(researcher_id,resource,id,fields)
    SELECT researcher_id,'experiment',id,fields FROM current_experiment_list_fields WHERE researcher_id=NEW.researcher_id AND id=NEW.experiment_id;
END;
CREATE TRIGGER add_retained_report_list_row AFTER INSERT ON published_results
WHEN NEW.owner_kind='experiment' AND NOT EXISTS(SELECT 1 FROM experiments WHERE researcher_id=NEW.researcher_id AND experiment_id=NEW.owner_id)
    AND NEW.result_ref=(SELECT result_ref FROM published_results WHERE owner_kind='experiment' AND researcher_id=NEW.researcher_id
        AND owner_id=NEW.owner_id ORDER BY published_sort_time DESC,result_ref DESC LIMIT 1)
BEGIN
    INSERT INTO research_list_revisions(researcher_id,resource,id,fields) VALUES(NEW.researcher_id,'experiment',NEW.owner_id,
      json_object('name',NEW.name,'state','succeeded','result_ref',NEW.result_ref,'folder_id','folder_default'));
END;

CREATE TRIGGER add_folder_list_row AFTER INSERT ON research_folders
BEGIN
    INSERT INTO research_list_revisions(researcher_id,resource,id,fields) VALUES(NEW.researcher_id,'folder',NEW.id,json_object('name',NEW.name,'kind',NEW.kind));
END;
CREATE TRIGGER rename_folder_list_row AFTER UPDATE OF name ON research_folders WHEN OLD.name<>NEW.name
BEGIN
    INSERT INTO research_list_revisions(researcher_id,resource,id,fields) VALUES(NEW.researcher_id,'folder',NEW.id,json_object('name',NEW.name,'kind',NEW.kind));
END;
CREATE TRIGGER delete_folder_list_row AFTER DELETE ON research_folders
BEGIN
    INSERT INTO research_list_revisions(researcher_id,resource,id,fields) VALUES(OLD.researcher_id,'folder',OLD.id,json_object('deleted',1));
END;
