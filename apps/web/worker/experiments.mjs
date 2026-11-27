import {visibleOwner,requireVerifiedReport,requireVerifiedState} from "./recovery-visibility.mjs";
import {restoredReceipt} from "./recovery-records.mjs";
import {forwardInputs} from "./forward-inputs.mjs";
import { validDraftFields, validateInput } from "./contract.mjs";
import { ResearchError,requireScopes } from "./errors.mjs";
import { contentHash, experimentIntent, normalizeResearch } from "./experiment-intent.mjs";
import { cancelActiveExperiment, admitExperiment, experimentDetail, previousReceipt } from "./experiment-store.mjs";
import { signalRequirements } from "./factor-expression.mjs";
import { bootstrap } from "./reports.mjs";
import { notifyExperiment } from "./completion-events.mjs";
import { catalogVersion,requireFamilyCoverage,researchRelease,selectResearchData, SnapshotCoverageError } from "./data-versions.mjs";
import {portfolioInputs,selectPortfolioData,validateStrategyPrograms} from "./portfolio.mjs";

export {requireScopes};
function invalid(message, path) { throw new ResearchError("INVALID_PLAN", message, path); }

function factorEvidence(task) {
  const names = ["factor_summary", "factor_coverage"];
  if (task.metrics.includes("mean_daily_rank_ic")) names.push("factor_daily_stats");
  if (task.metrics.includes("quintile_returns")) names.push("factor_quantile_summary");
  return { level: "standard", tables: names.map(table => ({ table, retention_days: null, renewable: false })) };
}

async function resolveOrigin(db, owner, origin, useScope) {
  if (!origin) return;
  const experiment = origin.kind === "experiment";
  useScope(experiment ? "research:read" : "tracking:read");
  if(experiment && origin.result_ref){
    const selected=await db.prepare(`SELECT 1 FROM published_results r
        WHERE r.researcher_id=? AND r.owner_kind='experiment' AND r.owner_id=? AND r.result_ref=? AND ${visibleOwner}
        AND NOT EXISTS (SELECT 1 FROM experiments e WHERE e.researcher_id=r.researcher_id
          AND e.experiment_id=r.owner_id AND e.deleted_at IS NOT NULL)`)
      .bind(owner,origin.experiment_id,origin.result_ref).first();
    if(!selected)throw new ResearchError("NOT_FOUND","Selected source report was not found","/derived_from/result_ref");
    await requireVerifiedReport(db,origin.result_ref);
    return;
  }
  const row = experiment
    ? await db.prepare("SELECT 1 FROM experiments WHERE researcher_id=? AND experiment_id=? AND deleted_at IS NULL UNION ALL SELECT 1 FROM published_results r WHERE researcher_id=? AND owner_kind='experiment' AND owner_id=? AND "+visibleOwner+" AND NOT EXISTS (SELECT 1 FROM experiments e WHERE e.experiment_id=r.owner_id AND e.researcher_id=r.researcher_id) LIMIT 1")
      .bind(owner, origin.experiment_id, owner, origin.experiment_id).first()
    : await db.prepare("SELECT 1 FROM published_results r WHERE r.researcher_id=? AND owner_kind='forward_test' AND result_ref=? AND "+visibleOwner+" AND NOT EXISTS (SELECT 1 FROM forward_tests f WHERE f.id=r.owner_id AND f.deleted_at IS NOT NULL)")
      .bind(owner, origin.result_ref).first();
  if (!row) throw new ResearchError("NOT_FOUND", "Source was not found", "/derived_from");
  if(origin.result_ref)await requireVerifiedReport(db,origin.result_ref);
}

async function referenceValue(db,owner,ref,lookup,useScope,field){
  let denied;
  for(const [relation,scope] of [["experiments","research:read"],["forward_tests","tracking:read"]]){
    const row=await db.prepare(lookup(relation)).bind(owner,ref).first();
    if(!row)continue;
    try{useScope(scope);}catch(error){if(error.body?.error?.code!=="FORBIDDEN")throw error;denied=error;continue;}
    return JSON.parse(row.value);
  }
  if(denied)throw denied;
  throw new ResearchError("NOT_FOUND","Research reference was not found",field);
}

export async function resolveFrozenRule(db,owner,ref,useScope,field) {
  return referenceValue(db,owner,ref,table=>"SELECT r.value FROM "+table+
    " e,json_each(e.frozen_json,'$.resolved_rules') r WHERE e.researcher_id=? AND e.deleted_at IS NULL AND r.key=? LIMIT 1",
    useScope,field);
}

export async function resolvePlan(db, owner, input, useScope) {
  if (!input.plan_ref) return input;
  return referenceValue(db,owner,input.plan_ref,table=>"SELECT json_extract(frozen_json,'$.plan') AS value FROM "+table+
    " WHERE researcher_id=? AND plan_ref=? AND deleted_at IS NULL LIMIT 1",useScope,"/plan/plan_ref");
}

export async function resolveSignal(db, owner, catalogRef, input, useScope, field="/plan/task/signal") {
  if (!input.signal_ref) {
    const value = { catalog_ref: catalogRef, definition: input };
    return { ...value, signal_ref: "signal_" + await contentHash(value) };
  }
  const value=await referenceValue(db,owner,input.signal_ref,table=>"SELECT s.value FROM "+table+
    " e,json_each(e.frozen_json,'$.resolved_signals') s WHERE e.researcher_id=? AND e.deleted_at IS NULL AND json_extract(s.value,'$.signal_ref')=? LIMIT 1",useScope,field+"/signal_ref");
  if (value.catalog_ref !== catalogRef) invalid("Signal belongs to another catalog", "/plan/catalog_ref");
  return value;
}

function validateFactor(task, run, manifest, definition) {
  if (run.initial_state) invalid("A factor evaluation cannot start with a portfolio", "/run/initial_state");
  if (!manifest.universes.includes(definition.universe_ref)) invalid("Unknown stock universe", "/plan/task/signal/universe_ref");
  if (!task.metrics.every(metric => manifest.metrics.includes(metric))) invalid("Unknown factor metric", "/plan/task/metrics");
  const period = run.period;
  const { lookback, families, fields, industryWarmup } = signalRequirements(definition.expression, manifest);
  const first = manifest.research_sessions.indexOf(period.decision_from);
  const last = manifest.research_sessions.indexOf(period.decision_to);
  if (period.decision_to < period.decision_from) invalid("Decision dates must be ordered","/run/period");
  if (first < 0 || last < 0) throw new SnapshotCoverageError("Expected trading sessions in this data version","/run/period");
  if (period.observe_through !== period.decision_to + "T15:00:00+08:00") invalid("Factor observation ends at the final decision close", "/run/period/observe_through");
  if (first < lookback) throw new SnapshotCoverageError("Insufficient warmup sessions",
    "/run/period/decision_from",null,"INVALID_PLAN",{warmup:lookback});
  if (definition.neutralization === "industry") families.add("equity.industry_membership");
  if (families.has("equity.industry_membership")) fields.add("industry_membership");
  for (const family of families) {
    const history = family === "equity.industry_membership" && !industryWarmup ? 0 : lookback;
    requireFamilyCoverage(manifest,family,first,history,period.decision_to);
  }
  const total=last-first+1;
  const maturityIndex=last+task.label.entry_offset_sessions+Math.max(...task.label.holding_sessions);
  const maturity=manifest.research_sessions[maturityIndex] ?? manifest.calendar_tail?.[maturityIndex-manifest.research_sessions.length];
  return {total,warmup_sessions:lookback,last_label_matures_at:maturity ? maturity+"T09:30:00+08:00" : null,
    dependencies:[{stage:"signal",fields:[...fields].sort(),rule_refs:[definition.universe_ref]},
      {stage:"label",fields:[task.label.price],rule_refs:[]}],
    estimate:{sessions:total+lookback,max_assets:null,evidence_rows:null,evidence_bytes:null}};
}

async function selectHistoricalData(env, release, {plan, run, resolved_signals, source_account}) {
  const {row, value: assessment} = plan.task.kind === "factor_evaluation"
    ? await selectResearchData(env, release, run, manifest => validateFactor(plan.task, run, manifest, resolved_signals.subject.definition))
    : await selectPortfolioData(env, release, plan, run, resolved_signals, source_account);
  const selectedRun = {...run, data_ref: row.data_ref};
  const compile_hash = await contentHash({plan, context: {mode: "historical", run: selectedRun}, resolved_signals});
  return {run: selectedRun, compile_hash, assessment};
}

export async function prepareComputeAttempt(env, frozen) {
  if (frozen.run.data_ref) return frozen;
  const release = await researchRelease(env, undefined, frozen.plan.catalog_ref);
  const {run, compile_hash, assessment} = await selectHistoricalData(env, release, frozen);
  return {...frozen, run, compile_hash, total_sessions: assessment.total};
}

async function compileHistorical(env,owner,input,run,useScope) {
  const plan = await resolvePlan(env.DB, owner, input, useScope);
  const task = plan.task;
  normalizeResearch(plan,run);
  const resolve=(input,field)=>resolveSignal(env.DB,owner,plan.catalog_ref,input,useScope,field);
  let release,resolved,evidence,account,resolved_rules={};
  if(task.kind==="factor_evaluation"){
    const subject=await resolve(task.signal);
    release=await researchRelease(env,run.data_ref,plan.catalog_ref);
    task.signal={signal_ref:subject.signal_ref};
    resolved={subject};
    evidence=factorEvidence(task);
  }else{
    ({release,resolved,evidence,account,resolved_rules}=await portfolioInputs(env,owner,plan,run,resolve,useScope));
  }
  const frozen={plan,run,resolved_signals:resolved,resolved_rules,
    signals:Object.fromEntries(Object.entries(resolved).map(([name,s])=>[name,s.signal_ref])),
    plan_ref:"plan_"+await contentHash(plan),...(account && {source_account:account}),evidence_policy:evidence};
  const {compile_hash,assessment}=await selectHistoricalData(env,release,frozen);
  const {total,...facts}=assessment;
  return {preview:{valid:true,scope:"complete",issues:[],compile_hash,...facts},
    frozen:{...frozen,total_sessions:total,...(run.data_ref && {compile_hash})}};
}

export async function validatePlan(env,actor,raw) {
  requireScopes(actor,["research:read"]);
  const {plan,context}=structuredClone(validateInput("validate_plan",raw));
  const owner=await env.DB.prepare("SELECT id FROM researchers WHERE workos_subject=?").bind(actor.subject).first("id");
  const useScope=scope=>requireScopes(actor,[scope]);
  try {
    if (context.mode==="draft") {
      const {manifest}=await catalogVersion(env,context.data_ref,context.catalog_ref ?? plan.catalog_ref);
      if (plan.catalog_ref && plan.catalog_ref!==manifest.catalog_ref) invalid("Catalog differs from draft context","/plan/catalog_ref");
      if (plan.language_version!==undefined && plan.language_version!==1) invalid("Unsupported research language","/plan/language_version");
      const task=plan.task ?? {};
      const strategy=task.kind==="strategy_backtest" || (!task.kind && !!task.strategy);
      if (!validDraftFields(strategy ? "StrategyTask" : "FactorTask",task)) invalid("Invalid draft task fields","/plan/task");
      const policy=task.strategy?.policy;
      if(policy)validateStrategyPrograms(policy);
      const signals=[["/plan/task/signal",task.signal],["/plan/task/strategy/policy/score",policy?.score],
        ...Object.entries(policy?.signals??{}).map(([key,input])=>["/plan/task/strategy/policy/signals/"+key,input])];
      for (const [field,input] of signals) {
        if(!input)continue;
        const {definition}=await resolveSignal(env.DB,owner,manifest.catalog_ref,input,useScope,field);
        if (definition.expression) signalRequirements(definition.expression,manifest,field+"/expression");
        if (definition.universe_ref && !manifest.universes.includes(definition.universe_ref)) invalid("Unknown stock universe",field+"/universe_ref");
      }
      if (task.metrics?.some(metric=>!manifest.metrics.includes(metric))) invalid("Unknown factor metric","/plan/task/metrics");
      return {valid:true,scope:"draft",issues:[]};
    }
    if(context.mode==="forward")return (await forwardInputs(env,owner,plan,context,useScope)).preview;
    return (await compileHistorical(env,owner,plan,context.run,useScope)).preview;
  } catch(error) {
    const issue=error.body?.error;
    if (issue?.code!=="INVALID_PLAN") throw error;
    return {valid:false,issues:(issue.issues??[issue]).map(({code,message,path})=>({
      code,message,path:path.startsWith("/run/") ? "/context"+path : path
    }))};
  }
}

export async function submitExperiment(env, actor, raw) {
  requireScopes(actor, ["research:execute"]);
  const { command, hash } = await experimentIntent(raw);
  const { researcher_id: owner } = await bootstrap(env, actor.subject);
  const authorize = scopes => requireScopes(actor, scopes);
  const restored=await restoredReceipt(env.DB,actor,owner,"run_experiment",command.request_id,hash);
  if(restored)return restored;
  const replay = await previousReceipt(env.DB, owner, command.request_id, hash, authorize);
  if (replay) return replay;
  const frozen=await prepareExperiment(env,actor,owner,command);
  return admitExperiment(env.DB,owner,command,hash,frozen,authorize,actor.source==="chat");
}

export async function prepareExperiment(env,actor,owner,command) {
  const scopes = new Set();
  function useScope(scope) { requireScopes(actor,[scope]); scopes.add(scope); }
  await resolveOrigin(env.DB, owner, command.derived_from, useScope);
  const {frozen,preview}=await compileHistorical(env,owner,command.plan,command.run,useScope);
  if (command.expected_compile_hash && command.expected_compile_hash !== preview.compile_hash) {
    throw new ResearchError("COMPILE_HASH_MISMATCH", "Plan differs from preview", "/expected_compile_hash");
  }
  frozen.source_scopes=[...scopes];
  return frozen;
}

export async function getExperiment(env, actor, query) {
  requireScopes(actor, ["research:read"]);
  validateInput("get_experiment", query);
  const owner = await env.DB.prepare("SELECT id FROM researchers WHERE workos_subject=?").bind(actor.subject).first("id");
  if (!owner) throw new ResearchError("NOT_FOUND", "Experiment was not found");
  return experimentDetail(env.DB, owner, query);
}

export async function cancelExperimentOutcome(env,actor,query) {
  requireScopes(actor,["research:cancel"]);
  validateInput("cancel_experiment",query);
  const owner = await env.DB.prepare("SELECT id FROM researchers WHERE workos_subject=?").bind(actor.subject).first("id");
  if (!owner) throw new ResearchError("NOT_FOUND","Experiment was not found");
  const {id,request_id} = query;
  const db = env.DB;
  const old=await restoredReceipt(db,actor,owner,"cancel_experiment",request_id,await contentHash(id));
  if(old){
    const current=await db.prepare("SELECT experiment_id,state,result_ref FROM experiments WHERE researcher_id=? AND experiment_id=? AND deleted_at IS NULL").bind(owner,id).first();
    return {receipt:old,current};
  }
  if(await db.prepare("SELECT 1 FROM experiments WHERE researcher_id=? AND experiment_id=? AND deleted_at IS NULL").bind(owner,id).first())await requireVerifiedState(db,id);
  const [insert,,read,current] = await db.batch([
    db.prepare(`INSERT INTO experiment_cancellations(researcher_id,request_id,experiment_id,state)
      SELECT researcher_id,?,experiment_id,CASE WHEN state IN ('queued','running') THEN 'cancelling' ELSE state END
      FROM experiments WHERE researcher_id=? AND experiment_id=? AND deleted_at IS NULL ON CONFLICT DO NOTHING`).bind(request_id,owner,id),
    db.prepare(`${cancelActiveExperiment}
      WHERE researcher_id=? AND experiment_id=? AND state IN ('queued','running','cancelling')
      AND EXISTS (SELECT 1 FROM experiment_cancellations WHERE researcher_id=? AND request_id=? AND experiment_id=?)`)
      .bind(owner,id,owner,request_id,id),
    db.prepare("SELECT experiment_id,state FROM experiment_cancellations WHERE researcher_id=? AND request_id=?").bind(owner,request_id),
    db.prepare("SELECT experiment_id,state,result_ref FROM experiments WHERE researcher_id=? AND experiment_id=? AND deleted_at IS NULL").bind(owner,id),
  ]);
  const receipt = read.results[0];
  if (!receipt) throw new ResearchError("NOT_FOUND","Experiment was not found");
  if (receipt.experiment_id !== id) throw new ResearchError("IDEMPOTENCY_CONFLICT","This cancellation key belongs to another experiment","/request_id");
  await notifyExperiment(env,id);
  return {receipt:{...receipt,request_id,replayed:!insert.meta.changes},current:current.results[0]??null};
}

export async function cancelExperiment(env,actor,query){
  return (await cancelExperimentOutcome(env,actor,query)).receipt;
}
