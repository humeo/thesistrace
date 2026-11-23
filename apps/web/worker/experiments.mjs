import { validateInput } from "./contract.mjs";
import { ResearchError } from "./errors.mjs";
import { contentHash, experimentIntent } from "./experiment-intent.mjs";
import { admitExperiment, experimentDetail, previousReceipt } from "./experiment-store.mjs";
import { signalRequirements } from "./factor-expression.mjs";
import { bootstrap } from "./reports.mjs";
import { notifyExperiment } from "./completion-events.mjs";

function requireScopes(actor, scopes) {
  for (const scope of scopes) {
    if (!actor.owner && !actor.scopes.has(scope)) throw new ResearchError("FORBIDDEN", "Operation requires " + scope);
  }
}
function invalid(message, path) { throw new ResearchError("INVALID_PLAN", message, path); }

function factorEvidence(task, level) {
  const names = ["factor_summary", "factor_daily_stats", "factor_missing_counts"];
  if (task.metrics.includes("quintile_returns")) names.push("factor_quantile_returns");
  if (level === "detailed") names.push("factor_samples");
  return { level, tables: names.map(table => ({ table, retention_days: table === "factor_samples" ? 7 : null, renewable: false })) };
}

async function resolveOrigin(db, owner, origin, useScope) {
  if (!origin) return;
  const experiment = origin.kind === "experiment";
  useScope(experiment ? "research:read" : "tracking:read");
  const row = experiment
    ? await db.prepare("SELECT 1 FROM experiments WHERE researcher_id=? AND experiment_id=? UNION ALL SELECT 1 FROM published_results WHERE researcher_id=? AND owner_kind='experiment' AND owner_id=? LIMIT 1")
      .bind(owner, origin.experiment_id, owner, origin.experiment_id).first()
    : await db.prepare("SELECT 1 FROM published_results WHERE researcher_id=? AND owner_kind='forward_test' AND result_ref=?")
      .bind(owner, origin.result_ref).first();
  if (!row) throw new ResearchError("NOT_FOUND", "Source was not found", "/derived_from");
}

async function resolvePlan(db, owner, input, useScope) {
  if (!input.plan_ref) return input;
  useScope("research:read");
  const plan = await db.prepare("SELECT json_extract(frozen_json,'$.plan') FROM experiments WHERE researcher_id=? AND plan_ref=? LIMIT 1")
    .bind(owner, input.plan_ref).first("json_extract(frozen_json,'$.plan')");
  if (!plan) throw new ResearchError("NOT_FOUND", "Plan was not found", "/plan/plan_ref");
  return JSON.parse(plan);
}

async function resolveSignal(db, owner, catalogRef, input, useScope) {
  if (!input.signal_ref) {
    const value = { catalog_ref: catalogRef, definition: input };
    return { ...value, signal_ref: "signal_" + await contentHash(value) };
  }
  useScope("research:read");
  const row = await db.prepare(`SELECT s.value FROM experiments e, json_each(e.frozen_json,'$.resolved_signals') s
    WHERE e.researcher_id=? AND json_extract(s.value,'$.signal_ref')=? LIMIT 1`).bind(owner, input.signal_ref).first();
  if (!row) throw new ResearchError("NOT_FOUND", "Signal was not found", "/plan/task/signal");
  const value = JSON.parse(row.value);
  if (value.catalog_ref !== catalogRef) invalid("Signal belongs to another catalog", "/plan/catalog_ref");
  return value;
}

function validateFactor(task, run, manifest, definition) {
  if (run.initial_state) invalid("A factor evaluation cannot start with a portfolio", "/run/initial_state");
  if (!manifest.universes.includes(definition.universe_ref)) invalid("Unknown stock universe", "/plan/task/signal/universe_ref");
  if (!task.metrics.every(metric => manifest.metrics.includes(metric))) invalid("Unknown factor metric", "/plan/task/metrics");
  const period = run.period;
  const first = manifest.research_sessions.indexOf(period.decision_from);
  const last = manifest.research_sessions.indexOf(period.decision_to);
  if (first < 0 || last < first) invalid("Expected ordered trading sessions in this data version", "/run/period");
  if (period.observe_through !== period.decision_to + "T15:00:00+08:00") invalid("Factor observation ends at the final decision close", "/run/period/observe_through");
  const { lookback, families, industryWarmup } = signalRequirements(definition.expression, manifest);
  if (first < lookback) invalid("Insufficient warmup sessions", "/run/period/decision_from");
  if (definition.neutralization === "industry") families.add("equity.industry_membership");
  for (const family of families) {
    const from = family === "equity.industry_membership" && !industryWarmup ? first : first - lookback;
    const coverage = manifest.family_coverage[family];
    if (!coverage || coverage.start > manifest.research_sessions[from] || coverage.end < period.decision_to) {
      invalid("Required data family does not cover the study period: " + family, "/run/data_ref");
    }
  }
  return last - first + 1;
}

export async function submitExperiment(env, actor, raw) {
  requireScopes(actor, ["research:execute"]);
  const { command, hash } = await experimentIntent(raw);
  const { researcher_id: owner } = await bootstrap(env, actor.subject);
  const authorize = scopes => requireScopes(actor, scopes);
  const replay = await previousReceipt(env.DB, owner, command.request_id, hash, authorize);
  if (replay) return replay;
  const scopes = new Set();
  function useScope(scope) { authorize([scope]); scopes.add(scope); }
  await resolveOrigin(env.DB, owner, command.derived_from, useScope);
  const plan = await resolvePlan(env.DB, owner, command.plan, useScope);
  const task = plan.task;
  const run = command.run;
  if (task.kind !== "factor_evaluation") invalid("A strategy requires portfolio admission", "/plan/task/kind");
  const version = await env.DB.prepare("SELECT catalog_ref,manifest_key FROM data_versions WHERE data_ref=?").bind(run.data_ref).first();
  if (!version) throw new ResearchError("DATA_REF_UNAVAILABLE", "Data version is unavailable", "/run/data_ref");
  if (plan.catalog_ref !== version.catalog_ref) invalid("Unknown catalog for this version", "/plan/catalog_ref");
  const file = await env.REPORTS.get(version.manifest_key);
  if (!file) throw new ResearchError("TEMPORARILY_UNAVAILABLE", "Data version manifest is unavailable");
  const manifest = await file.json();
  if (manifest.data_ref !== run.data_ref || manifest.catalog_ref !== plan.catalog_ref) {
    throw new ResearchError("TEMPORARILY_UNAVAILABLE", "Data version manifest does not match its index");
  }
  const subject = await resolveSignal(env.DB, owner, plan.catalog_ref, task.signal, useScope);
  const total = validateFactor(task, run, manifest, subject.definition);
  task.signal = { signal_ref: subject.signal_ref };
  const resolved = { subject };
  const compileHash = await contentHash({ plan, context: { mode: "historical", run }, resolved_signals: resolved });
  if (command.expected_compile_hash && command.expected_compile_hash !== compileHash) {
    throw new ResearchError("COMPILE_HASH_MISMATCH", "Plan differs from preview", "/expected_compile_hash");
  }
  const frozen = { plan, run, resolved_signals: resolved, signals: { subject: subject.signal_ref }, compile_hash: compileHash,
    plan_ref: "plan_" + await contentHash(plan), source_scopes: [...scopes], data_manifest_key: version.manifest_key,
    evidence_policy: factorEvidence(task, run.evidence_level), total_sessions: total };
  return admitExperiment(env.DB, owner, command, hash, frozen, authorize,actor.source === "chat");
}

export async function getExperiment(env, actor, query) {
  requireScopes(actor, ["research:read"]);
  validateInput("get_experiment", query);
  const owner = await env.DB.prepare("SELECT id FROM researchers WHERE workos_subject=?").bind(actor.subject).first("id");
  if (!owner) throw new ResearchError("NOT_FOUND", "Experiment was not found");
  return experimentDetail(env.DB, owner, query);
}

export async function cancelExperiment(env,actor,query) {
  requireScopes(actor,["research:cancel"]);
  validateInput("cancel_experiment",query);
  const owner = await env.DB.prepare("SELECT id FROM researchers WHERE workos_subject=?").bind(actor.subject).first("id");
  if (!owner) throw new ResearchError("NOT_FOUND","Experiment was not found");
  const {id,request_id} = query;
  const db = env.DB;
  const [insert,,read] = await db.batch([
    db.prepare(`INSERT INTO experiment_cancellations(researcher_id,request_id,experiment_id,state)
      SELECT researcher_id,?,experiment_id,CASE WHEN state IN ('queued','running') THEN 'cancelling' ELSE state END
      FROM experiments WHERE researcher_id=? AND experiment_id=? ON CONFLICT DO NOTHING`).bind(request_id,owner,id),
    db.prepare(`UPDATE experiments SET state='cancelled',lease_expires=NULL,
      quota_state=CASE WHEN quota_state='reserved' THEN 'released' ELSE quota_state END
      WHERE researcher_id=? AND experiment_id=? AND state IN ('queued','running','cancelling')
      AND EXISTS (SELECT 1 FROM experiment_cancellations WHERE researcher_id=? AND request_id=? AND experiment_id=?)`)
      .bind(owner,id,owner,request_id,id),
    db.prepare("SELECT experiment_id,state FROM experiment_cancellations WHERE researcher_id=? AND request_id=?").bind(owner,request_id),
  ]);
  const receipt = read.results[0];
  if (!receipt) throw new ResearchError("NOT_FOUND","Experiment was not found");
  if (receipt.experiment_id !== id) throw new ResearchError("IDEMPOTENCY_CONFLICT","This cancellation key belongs to another experiment","/request_id");
  await notifyExperiment(env,id);
  return {...receipt,request_id,replayed:!insert.meta.changes};
}
