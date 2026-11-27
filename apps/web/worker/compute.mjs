import { ResearchError } from "./errors.mjs";
import { notifyExperiment } from "./completion-events.mjs";
import {sha256} from "./sha256.mjs";
import {verifyOutput} from "./attempt-output.mjs";
import {claimForward,mountForwardCompute} from "./forward-compute.mjs";
import {prepareComputeAttempt} from "./experiments.mjs";

const failureMessages = new Map([
  ["OPEN_TIME_UNVERIFIABLE","The snapshot does not establish the opening time of a selected security"],
  ["SNAPSHOT_INVALID","The published data snapshot could not be verified"],
  ["FACTOR_DATA_INVALID","The factor inputs could not be evaluated"],
  ["INSUFFICIENT_WARMUP","The available history is too short for this calculation"],
  ["RESOURCE_EXHAUSTED","The calculation exceeded its resource limit"],
  ["CALCULATION_ARITHMETIC","An arithmetic operation could not be completed"],
  ["CALCULATION_FAILED","The research calculation failed"],
]);
const leaseSeconds = 120;
const leaseConflict = () => new ResearchError("STATE_CONFLICT", "This node does not hold the current experiment lease");

async function machineIdentity(c, next) {
  const token = /^Bearer ([A-Za-z0-9._~-]{32,256})$/.exec(c.req.header("Authorization") ?? "")?.[1];
  if (!token) return c.body(null, 401);
  const hash = await sha256(new TextEncoder().encode(token));
  const node = await c.env.DB.prepare("SELECT node_id FROM compute_nodes WHERE token_sha256=?").bind(hash).first();
  if (!node) return c.body(null, 401);
  c.set("node", node.node_id);
  return next();
}

function leaseReceipt(row,frozen) {
  return { experiment_id: row.experiment_id, lease_id: row.lease_id, lease_expires: row.lease_expires,
    publish_prefix: "attempts/" + row.experiment_id + "/" + row.lease_id + "/", frozen };
}

async function claim(c) {
  const db = c.env.DB;
  const available = `deleted_at IS NULL AND NOT EXISTS(SELECT 1 FROM recovery_compute_holds h WHERE h.resource_id=experiments.experiment_id)
    AND (state='queued' OR (state='running' AND lease_expires<=unixepoch()))`;
  const sameCandidate = `experiment_id=? AND lease_id IS ? AND ${available}`;
  while (true) {
    const candidate = await db.prepare(`SELECT experiment_id,lease_id,frozen_json FROM experiments WHERE ${available}
      ORDER BY created_at,experiment_id LIMIT 1`).first();
    if (!candidate) return claimForward(c);
    const id = candidate.experiment_id;
    let attempt;
    try {
      attempt = await prepareComputeAttempt(c.env, JSON.parse(candidate.frozen_json));
    } catch (error) {
      const reason = error.body?.error;
      if (reason?.code !== "INVALID_PLAN" && reason?.code !== "DATA_REF_UNAVAILABLE") throw error;
      const failed = await db.prepare(`UPDATE experiments SET state='failed',error_json=?,completed_sessions=0,
        quota_state=CASE WHEN quota_state='reserved' THEN 'released' ELSE quota_state END,
        data_ref=NULL,lease_id=NULL,lease_node=NULL,lease_expires=NULL WHERE ${sameCandidate}`)
        .bind(JSON.stringify(reason), id, candidate.lease_id).run();
      if (failed.meta.changes) await notifyExperiment(c.env, id);
      continue;
    }
    // Selection reads the published catalog outside D1. Commit the version and lease together
    // only if another node, cancellation or recovery has not taken ownership in the meantime.
    const row = await db.prepare(`UPDATE experiments SET state='running',quota_state='consumed',data_ref=?,
      completed_sessions=0,total_sessions=?,lease_node=?,lease_id=?,lease_expires=unixepoch()+?
      WHERE ${sameCandidate} RETURNING experiment_id,lease_id,lease_expires`)
      .bind(attempt.run.data_ref, attempt.total_sessions, c.get("node"), crypto.randomUUID(), leaseSeconds, id, candidate.lease_id).first();
    if (row) return c.json(leaseReceipt(row, attempt));
  }
}
const currentLease = "experiment_id=? AND lease_id=? AND lease_node=? AND state='running' AND deleted_at IS NULL AND NOT EXISTS(SELECT 1 FROM recovery_compute_holds h WHERE h.resource_id=experiments.experiment_id) AND lease_expires>unixepoch()";
function leaseArgs(c) { return [c.req.param("experiment"), c.req.param("lease"), c.get("node")]; }

async function publish(c) {
  const db = c.env.DB;
  const [id, lease, node] = leaseArgs(c);
  const ref = "result_" + lease;
  const previous = () => db.prepare("SELECT 1 FROM experiments WHERE experiment_id=? AND lease_id=? AND lease_node=? AND state='succeeded' AND result_ref=?").bind(id,lease,node,ref).first();
  const row = await db.prepare("SELECT researcher_id,name,plan_ref,data_ref,kind,json_extract(frozen_json,'$.evidence_policy.tables') AS required_tables FROM experiments WHERE " + currentLease)
    .bind(id,lease,node).first();
  if (!row) {
    if (await previous()) return c.json({ result_ref: ref });
    throw leaseConflict();
  }
  const prefix = "attempts/" + id + "/" + lease + "/";
  const {key,manifest,metrics,table_files}=await verifyOutput(c.env.REPORTS,row,"experiment",id,ref,prefix);
  // The first statement decides ownership at commit time. Index files only while this
  // same attempt is still running, then change its state and enqueue the terminal event.
  const expiring=new Set(JSON.parse(row.required_tables).filter(t=>t.retention_days===7).map(t=>t.table));
  const [insert] = await db.batch([
    db.prepare(`INSERT INTO published_results(result_ref,researcher_id,owner_kind,owner_id,name,published_at,manifest_key)
      SELECT ?,researcher_id,'experiment',experiment_id,name,strftime('%Y-%m-%dT%H:%M:%fZ','now'),? FROM experiments WHERE ` + currentLease)
      .bind(ref,key,id,lease,node),
    ...manifest.tables.filter(t=>t.kind==="evidence").map(t=>db.prepare(`INSERT INTO report_evidence
      (evidence_ref,result_ref,table_name,availability,expires_at,object_key)
      SELECT ?,r.result_ref,?,?,CASE WHEN ? THEN strftime('%Y-%m-%dT%H:%M:%fZ',r.published_at,'+7 days') END,?
      FROM published_results r JOIN experiments e ON e.experiment_id=r.owner_id
      WHERE r.result_ref=? AND e.experiment_id=? AND e.lease_id=? AND e.lease_node=? AND e.state='running'`)
      .bind(t.evidence_ref,t.name,t.availability,Number(expiring.has(t.name) && t.availability==="available"),
        t.availability==="available"?table_files[t.name]:null,ref,id,lease,node)),
    db.prepare(`UPDATE experiments SET state='succeeded',result_ref=?,metrics_json=?,completed_sessions=total_sessions
      WHERE experiment_id=? AND lease_id=? AND lease_node=? AND state='running' AND EXISTS
      (SELECT 1 FROM published_results WHERE result_ref=? AND owner_id=?)`).bind(ref,JSON.stringify(metrics),id,lease,node,ref,id),
  ]);
  if (!insert.meta.changes && !(await previous())) throw leaseConflict();
  await notifyExperiment(c.env,id);
  return c.json({ result_ref: ref });
}

export function mountCompute(app) {
  app.use("/internal/compute/*", machineIdentity);
  mountForwardCompute(app,failureMessages);
  app.post("/internal/compute/claim", claim);
  const base = "/internal/compute/experiments/:experiment/leases/:lease";
  app.post(base + "/renew", async c => {
    const row = await c.env.DB.prepare("UPDATE experiments SET lease_expires=unixepoch()+? WHERE " + currentLease + " RETURNING lease_expires")
      .bind(leaseSeconds,...leaseArgs(c)).first();
    if (!row) throw leaseConflict();
    return c.json(row);
  });
  app.post(base + "/publish", publish);
  app.post(base + "/fail", async c => {
    const payload=await c.req.json().catch(()=>null);
    const message=failureMessages.get(payload?.reason);
    if(!message || Object.keys(payload).length!==1)throw new ResearchError("INVALID_INPUT","Expected a calculation failure reason");
    const path=payload.reason==="OPEN_TIME_UNVERIFIABLE"?"/run/period/observe_through":"";
    const error={code:"EXECUTION_FAILED",message,retryable:false,issues:[{code:payload.reason,path,message}]};
    const result = await c.env.DB.prepare("UPDATE experiments SET state='failed',error_json=? WHERE " + currentLease)
      .bind(JSON.stringify(error),...leaseArgs(c)).run();
    if (!result.meta.changes) throw leaseConflict();
    await notifyExperiment(c.env,c.req.param("experiment"));
    return c.body(null,204);
  });
}
