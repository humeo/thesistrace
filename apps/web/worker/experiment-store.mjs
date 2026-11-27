import {requireVerifiedState} from "./recovery-visibility.mjs";
import { ResearchError } from "./errors.mjs";
import quotaPolicy from "../../auth/src/quota-policy.config.json" with { type: "json" };

const dayFormat = new Intl.DateTimeFormat("en-CA", { timeZone: quotaPolicy.timezone, year: "numeric", month: "2-digit", day: "2-digit" });

export const cancelActiveExperiment=`UPDATE experiments SET state='cancelled',lease_expires=NULL,
  quota_state=CASE WHEN quota_state='reserved' THEN 'released' ELSE quota_state END`;

function receipt(row, replayed) {
  const frozen = JSON.parse(row.frozen_json);
  return { experiment_id: row.experiment_id, request_id: row.request_id, state: "queued",
    plan_ref: row.plan_ref, signals: frozen.signals, evidence_policy: frozen.evidence_policy,
    poll_after_ms: 1000, replayed };
}

function checkReplay(row, hash, authorizeSources) {
  if (!row) return null;
  if (row.request_hash !== hash) {
    throw new ResearchError("IDEMPOTENCY_CONFLICT", "The request ID belongs to another experiment", "/request_id");
  }
  authorizeSources(JSON.parse(row.frozen_json).source_scopes);
  return receipt(row, true);
}

export async function previousReceipt(db, owner, requestId, hash, authorizeSources) {
  const row = await db.prepare("SELECT * FROM experiments WHERE researcher_id=? AND request_id=?")
    .bind(owner, requestId).first();
  return checkReplay(row, hash, authorizeSources);
}

export async function ownerUsage(env, subject) {
  const day = dayFormat.format(new Date());
  const [research, tracking] = await env.DB.batch([
    env.DB.prepare(`SELECT u.plan_tier, COUNT(e.experiment_id) FILTER (WHERE e.quota_state='reserved') reserved,
      COUNT(e.experiment_id) FILTER (WHERE e.quota_state='consumed') actual FROM researchers u
      LEFT JOIN experiments e ON e.researcher_id=u.id AND e.quota_day=?
      WHERE u.workos_subject=? GROUP BY u.id`).bind(day, subject),
    env.DB.prepare(`SELECT q.forward_test_id, q.selected FROM tracking_quota_members q
      JOIN researchers u ON q.researcher_id=u.id WHERE u.workos_subject=? ORDER BY q.forward_test_id`).bind(subject),
  ]);
  const row = research.results[0];
  if (!row) throw new ResearchError("NOT_FOUND", "Researcher was not found");
  const plan = quotaPolicy.plans[row.plan_tier];
  const selected = tracking.results.filter(track => track.selected).map(track => track.forward_test_id);
  const resets = new Date(Date.parse(day + "T00:00:00+08:00") + 86_400_000).toISOString();
  return { timezone: quotaPolicy.timezone, resets_at: resets,
    research: { actual: row.actual, reserved: row.reserved, limit: plan.daily_run_limit,
      remaining: Math.max(0, plan.daily_run_limit - row.actual - row.reserved) },
    tracking: { limit: plan.active_daily_track_limit, selected_track_ids: selected,
      selection_required: selected.length > plan.active_daily_track_limit, retained_count: tracking.results.length } };
}

// The transaction decides which caller reserved a run. A lost response, concurrent
// request, or exhausted quota must still leave the original receipt available.
export function experimentInsert(db,{owner,command,hash,frozen,id,created,notifyChat=false,batchId=null}) {
  const quotaDay = dayFormat.format(created);
  const folder = command.folder_id ?? "folder_default";
  const kind = frozen.plan.task.kind;
  const name = command.name ?? (kind === "factor_evaluation" ? "因子评估" : "策略回测");
  return db.prepare(`
    INSERT INTO experiments (experiment_id, researcher_id, request_id, request_hash, data_ref, folder_id,
      kind, name, hypothesis, origin_json, plan_ref, frozen_json, total_sessions, quota_day, created_at,notify_chat)
    SELECT ?, u.id, ?, ?, ?, f.id, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
    FROM researchers u JOIN research_folders f ON f.researcher_id=u.id
    WHERE u.id=? AND f.id=? AND (? IS NULL OR EXISTS(SELECT 1 FROM research_batches WHERE batch_id=?)) AND
      (SELECT COUNT(*) FROM experiments WHERE researcher_id=u.id AND quota_day=?
        AND quota_state IN ('reserved','consumed')) <
      (CASE u.plan_tier WHEN 'free' THEN ? WHEN 'pro' THEN ? WHEN 'max' THEN ? END)
    ON CONFLICT(researcher_id, request_id) DO NOTHING`).bind(
    id, command.request_id, hash, frozen.run.data_ref ?? null, kind, name, command.hypothesis ?? null,
    command.derived_from ? JSON.stringify(command.derived_from) : null, frozen.plan_ref,
    JSON.stringify(frozen), frozen.total_sessions, quotaDay, created.toISOString(),Number(notifyChat), owner, folder, batchId,batchId,
    quotaDay, quotaPolicy.plans.free.daily_run_limit, quotaPolicy.plans.pro.daily_run_limit,
    quotaPolicy.plans.max.daily_run_limit,
  );
}

export function batchReservation(db,{batchId,owner,command,hash,scopes,scope,created,notifyChat}){
  return db.prepare(`INSERT INTO research_batches(batch_id,researcher_id,request_id,request_hash,batch_kind,scope_json,source_scopes,created_at,notify_chat)
    SELECT ?,id,?,?,?,?,?,?,? FROM researchers WHERE id=? AND
      (SELECT count(*) FROM experiments WHERE researcher_id=? AND quota_day=? AND quota_state IN ('reserved','consumed'))+?
      <= CASE plan_tier WHEN 'free' THEN ? WHEN 'pro' THEN ? WHEN 'max' THEN ? END
    ON CONFLICT(researcher_id,request_id) DO NOTHING`)
    .bind(batchId,command.request_id,hash,command.batch_kind,JSON.stringify(scope),JSON.stringify(scopes),
      created.toISOString(),Number(notifyChat),owner,owner,dayFormat.format(created),command.items.length,
      quotaPolicy.plans.free.daily_run_limit,quotaPolicy.plans.pro.daily_run_limit,quotaPolicy.plans.max.daily_run_limit);
}

export async function admitExperiment(db, owner, command, hash, frozen, authorizeSources,notifyChat=false) {
  const id=crypto.randomUUID(),folder=command.folder_id??"folder_default";
  const write=experimentInsert(db,{id,owner,command,hash,frozen,created:new Date(),notifyChat});
  const [, record, folders] = await db.batch([write,
    db.prepare("SELECT * FROM experiments WHERE researcher_id=? AND request_id=?").bind(owner, command.request_id),
    db.prepare("SELECT id FROM research_folders WHERE researcher_id=? AND id=?").bind(owner, folder),
  ]);
  const row = record.results[0];
  if (row?.experiment_id === id) return receipt(row, false);
  const replay = checkReplay(row, hash, authorizeSources);
  if (replay) return replay;
  if (!folders.results.length) throw new ResearchError("NOT_FOUND", "Folder was not found", "/folder_id");
  throw new ResearchError("QUOTA_EXCEEDED", "Daily experiment limit reached");
}

export async function experimentDetail(db, owner, { id, include_plan }) {
  const row = await db.prepare("SELECT * FROM experiments WHERE researcher_id=? AND experiment_id=? AND deleted_at IS NULL").bind(owner, id).first();
  if (!row) throw new ResearchError("NOT_FOUND", "Experiment was not found");
  await requireVerifiedState(db,id);
  const frozen = JSON.parse(row.frozen_json);
  return {
    experiment_id: id, state: row.state, kind: row.kind, folder_id: row.folder_id, name: row.name,
    hypothesis: row.hypothesis, created_at: row.created_at, plan_ref: row.plan_ref, result_ref: row.result_ref,
    metrics: JSON.parse(row.metrics_json).slice(0,64), derived_from: JSON.parse(row.origin_json), signals: frozen.signals,
    run: {...frozen.run,...(row.data_ref && {data_ref:row.data_ref})}, progress: { stage: row.state === "succeeded" ? "published" : row.state,
      completed: row.completed_sessions, total: row.total_sessions, unit: "session" },
    evidence_policy: frozen.evidence_policy, error: JSON.parse(row.error_json),
    ...(include_plan && { plan: frozen.plan, resolved_signals: frozen.resolved_signals }),
  };
}
