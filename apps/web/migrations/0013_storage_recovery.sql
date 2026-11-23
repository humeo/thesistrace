-- Reconciliation decisions belong to the surviving primary after a controlled restore.
CREATE TABLE restored_requests (
  researcher_id TEXT NOT NULL,operation TEXT NOT NULL,request_id TEXT NOT NULL,request_hash TEXT NOT NULL,
  scopes TEXT NOT NULL,receipt TEXT,PRIMARY KEY(researcher_id,operation,request_id)
);
CREATE TABLE restored_chat_inputs (
  researcher_id TEXT NOT NULL,conversation_id TEXT NOT NULL,input_id TEXT NOT NULL,call_id TEXT NOT NULL,
  operation TEXT NOT NULL,arguments_hash TEXT NOT NULL,request_id TEXT NOT NULL,response TEXT,
  PRIMARY KEY(researcher_id,conversation_id,input_id,call_id)
);
CREATE TABLE recovery_report_holds(result_ref TEXT PRIMARY KEY NOT NULL,reason TEXT NOT NULL);
CREATE TABLE recovery_compute_holds(resource_id TEXT PRIMARY KEY NOT NULL,reason TEXT NOT NULL);
CREATE TABLE recovery_deleted_resources(researcher_id TEXT NOT NULL,kind TEXT NOT NULL,id TEXT NOT NULL,PRIMARY KEY(researcher_id,kind,id));
CREATE TABLE recovery_event_holds(event_id TEXT PRIMARY KEY NOT NULL,reason TEXT NOT NULL);
CREATE INDEX restored_chat_request ON restored_chat_inputs(researcher_id,operation,request_id);
CREATE TABLE recovery_pi_holds(researcher_id TEXT PRIMARY KEY NOT NULL,reason TEXT NOT NULL);
CREATE TABLE recovery_event_decisions(event_id TEXT PRIMARY KEY NOT NULL,cycle TEXT NOT NULL,action TEXT NOT NULL,proof TEXT NOT NULL);
CREATE TABLE recovery_folder_inventory(cycle TEXT NOT NULL,researcher_id TEXT NOT NULL,id TEXT NOT NULL,PRIMARY KEY(cycle,researcher_id,id));
CREATE TABLE recovery_request_origins(researcher_id TEXT NOT NULL,conversation_id TEXT NOT NULL,input_id TEXT NOT NULL,operation TEXT NOT NULL,request_id TEXT NOT NULL,PRIMARY KEY(researcher_id,conversation_id,input_id,operation,request_id));
