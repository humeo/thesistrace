ALTER TABLE experiments ADD COLUMN notify_chat INTEGER NOT NULL DEFAULT 0 CHECK (notify_chat IN (0,1));

CREATE TABLE experiment_cancellations (
    researcher_id TEXT NOT NULL REFERENCES researchers(id),
    request_id TEXT NOT NULL,
    experiment_id TEXT NOT NULL,
    state TEXT NOT NULL,
    PRIMARY KEY(researcher_id,request_id)
);

CREATE TABLE research_events (
    event_id TEXT PRIMARY KEY NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type='experiment.finished'),
    researcher_id TEXT NOT NULL REFERENCES researchers(id),
    request_id TEXT NOT NULL,
    experiment_id TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK (state IN ('succeeded','failed','cancelled')),
    result_ref TEXT,
    next_delivery INTEGER NOT NULL DEFAULT 0,
    delivered_at INTEGER
);
CREATE INDEX research_events_due ON research_events(next_delivery,event_id) WHERE delivered_at IS NULL;

CREATE TRIGGER notify_experiment_finished AFTER UPDATE OF state ON experiments
WHEN NEW.notify_chat=1 AND OLD.state NOT IN ('succeeded','failed','cancelled')
  AND NEW.state IN ('succeeded','failed','cancelled')
BEGIN
    INSERT INTO research_events(event_id,event_type,researcher_id,request_id,experiment_id,state,result_ref)
    VALUES ('experiment.finished.' || NEW.experiment_id,'experiment.finished',NEW.researcher_id,
            NEW.request_id,NEW.experiment_id,NEW.state,NEW.result_ref);
END;
