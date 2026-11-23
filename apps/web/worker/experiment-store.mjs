import { ResearchError } from "./errors.mjs";
import quotaPolicy from "../../auth/src/quota-policy.config.json" with { type: "json" };

const dayFormat = new Intl.DateTimeFormat("en-CA", { timeZone: quotaPolicy.timezone, year: "numeric", month: "2-digit", day: "2-digit" });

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

// The transaction decides which caller reserved a run. A lost response, concurrent
// request, or exhausted quota must still leave the original receipt available.
export async function admitExperiment(db, owner, command, hash, frozen, authorizeSources) {
  const id = crypto.randomUUID();
  const created = new Date();
  const quotaDay = dayFormat.format(created);
  const folder = command.folder_id ?? "folder_default";
  const kind = frozen.plan.task.kind;
  const name = command.name ?? (kind === "factor_evaluation" ? "因子评估" : "策略回测");
  const write = db.prepare(`
    INSERT INTO experiments (experiment_id, researcher_id, request_id, request_hash, data_ref, folder_id,
      kind, name, hypothesis, origin_json, plan_ref, frozen_json, total_sessions, quota_day, created_at)
    SELECT ?, u.id, ?, ?, ?, f.id, ?, ?, ?, ?, ?, ?, ?, ?, ?
    FROM researchers u JOIN research_folders f ON f.researcher_id=u.id
    WHERE u.id=? AND f.id=? AND
      (SELECT COUNT(*) FROM experiments WHERE researcher_id=u.id AND quota_day=?
        AND quota_state IN ('reserved','consumed')) <
      (CASE u.plan_tier WHEN 'free' THEN ? WHEN 'pro' THEN ? WHEN 'max' THEN ? END)
    ON CONFLICT(researcher_id, request_id) DO NOTHING`).bind(
    id, command.request_id, hash, frozen.run.data_ref, kind, name, command.hypothesis ?? null,
    command.derived_from ? JSON.stringify(command.derived_from) : null, frozen.plan_ref,
    JSON.stringify(frozen), frozen.total_sessions, quotaDay, created.toISOString(), owner, folder,
    quotaDay, quotaPolicy.plans.free.daily_run_limit, quotaPolicy.plans.pro.daily_run_limit,
    quotaPolicy.plans.max.daily_run_limit,
  );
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
  const row = await db.prepare("SELECT * FROM experiments WHERE researcher_id=? AND experiment_id=?").bind(owner, id).first();
  if (!row) throw new ResearchError("NOT_FOUND", "Experiment was not found");
  const frozen = JSON.parse(row.frozen_json);
  return {
    experiment_id: id, state: row.state, kind: row.kind, folder_id: row.folder_id, name: row.name,
    hypothesis: row.hypothesis, created_at: row.created_at, plan_ref: row.plan_ref, result_ref: row.result_ref,
    metrics: JSON.parse(row.metrics_json), derived_from: JSON.parse(row.origin_json), signals: frozen.signals,
    run: frozen.run, progress: { stage: row.state === "succeeded" ? "published" : row.state,
      completed: row.completed_sessions, total: row.total_sessions, unit: "session" },
    evidence_policy: frozen.evidence_policy, error: JSON.parse(row.error_json),
    ...(include_plan && { plan: frozen.plan, resolved_signals: frozen.resolved_signals }),
  };
}
