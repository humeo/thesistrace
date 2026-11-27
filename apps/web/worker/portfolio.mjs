import {visibleOwner,requireVerifiedReport} from "./recovery-visibility.mjs";
import {ResearchError} from "./errors.mjs";
import {validateStrategyPrograms} from "./strategy-program.mjs";
export {validateStrategyPrograms} from "./strategy-program.mjs";
import {readLanguageCatalog,requireFamilyCoverage,researchRelease,selectResearchData,SnapshotCoverageError} from "./data-versions.mjs";
import {signalRequirements} from "./factor-expression.mjs";
import {resolveFrozenRule} from "./experiments.mjs";
import {matchesSchema} from "./contract.mjs";
import {sha256} from "./sha256.mjs";
import {datasetDocument} from "./dataset-documents.mjs";

const path="/plan/task/strategy";
const invalid=(message,field)=>{throw new ResearchError("INVALID_PLAN",message,field);};
const absent=()=>new ResearchError("NOT_FOUND","Source account was not found","/run/initial_state/account_ref");

export async function settlementIndex(env,generation){
  const directory=await datasetDocument(env,"data/settlement/"+generation+".json");
  if(!directory)throw new ResearchError("TEMPORARILY_UNAVAILABLE","Settlement index is unavailable");
  const index=await directory.json();
  if(index.generation_sha256!==generation)
    throw new ResearchError("TEMPORARILY_UNAVAILABLE","Settlement index differs from its generation");
  return index;
}

export function decisionDue(schedule,sessions,day,start,firstStartsMonth){
  if(schedule.rule==="first_session_of_month")return day===0?firstStartsMonth:sessions[day-1].slice(0,7)!==sessions[day].slice(0,7);
  return schedule.rule==="every_session" || (day-start)%schedule.every_sessions===0;
}

async function checkOpeningTime(env,manifest,strategy,period){
  const {policy,schedule,execution}=strategy;
  const time=period.observe_through.slice(11,19);
  if(policy.kind!=="buy_notional" || execution.at!=="next_open" || time<"09:30:00" || time>="15:00:00")return;
  const sessions=manifest.research_sessions;
  const end=sessions.indexOf(period.observe_through.slice(0,10)),decision=end-1;
  const start=sessions.indexOf(period.decision_from);
  if(decision<start || sessions[decision]>period.decision_to)return;
  const index=await settlementIndex(env,manifest.generation_sha256);
  const due=decisionDue(schedule,sessions,decision,start,index.first_starts_month);
  if(due && !index.opening_intervals["equity:"+policy.asset]?.some(([first,last])=>first<=end && end<=last))
    throw new SnapshotCoverageError("The dataset does not establish when this asset first traded",
      "/run/period/observe_through",null,"OPEN_TIME_UNVERIFIABLE");
}

async function sourceAccount(env,owner,accountRef,useScope){
  if(!accountRef.startsWith("account."))throw absent();
  const ref=accountRef.slice("account.".length);
  const published=await env.DB.prepare(`SELECT r.* FROM published_results r WHERE r.researcher_id=? AND r.result_ref=? AND ${visibleOwner}
    AND NOT EXISTS (SELECT 1 FROM experiments e WHERE r.owner_kind='experiment' AND e.experiment_id=r.owner_id AND e.deleted_at IS NOT NULL)
    AND NOT EXISTS (SELECT 1 FROM forward_tests f WHERE r.owner_kind='forward_test' AND f.id=r.owner_id AND f.deleted_at IS NOT NULL)`).bind(owner,ref).first();
  if(!published)throw absent();
  useScope(published.owner_kind==="experiment"?"research:read":"tracking:read");
  await requireVerifiedReport(env.DB,ref);
  const file=await env.REPORTS.get(published.manifest_key);
  if(!file)throw new ResearchError("TEMPORARILY_UNAVAILABLE","Source account manifest is unavailable");
  const {manifest,account_file}=await file.json();
  if(manifest.result_ref!==ref || manifest.owner.kind!==published.owner_kind ||
     (manifest.owner.experiment_id??manifest.owner.forward_test_id)!==published.owner_id)throw new ResearchError("TEMPORARILY_UNAVAILABLE","Source report identity differs");
  if(manifest.account_snapshot?.account_ref!==accountRef || manifest.kind!=="strategy_backtest")throw absent();
  if(!account_file?.etag || !account_file.key)throw new ResearchError("TEMPORARILY_UNAVAILABLE","Source account file is unavailable");
  if(manifest.last_valued_at!==manifest.account_snapshot.as_of)invalid("The source must be a settled closing account","/run/initial_state/account_ref");
  return {...account_file,account_ref:accountRef,as_of:manifest.last_valued_at,data_ref:manifest.data_ref};
}

async function checkHandover(env,source,period,continuing=false){
  const unavailable=()=>new ResearchError("TEMPORARILY_UNAVAILABLE","Source settlement evidence is unavailable");
  const body=await env.REPORTS.get(source.key,{onlyIf:{etagMatches:source.etag}});
  if(!body || !("json" in body))throw unavailable();
  const original=await body.json();
  if(original.account.account_ref!==source.account_ref || original.account.as_of!==source.as_of ||
      original.data_ref!==source.data_ref || !Array.isArray(original.positions))throw unavailable();
  const held=original.positions.map(p=>p.instrument_id),day=source.as_of.slice(0,10);
  async function read(generation){
    const index=await settlementIndex(env,generation);
    const digest=index.sessions[day];
    if(!digest)throw new SnapshotCoverageError("Settlement session missing in selected data","/run/data_ref");
    const object=held.length && await datasetDocument(env,"data/settlement/marks/"+digest+".json");
    if(held.length && !object)throw unavailable();
    if(!held.length)return {index};
    const bytes=await object.arrayBuffer();
    if(await sha256(bytes)!==digest)throw unavailable();
    const marks=JSON.parse(new TextDecoder().decode(bytes));
    return {index,valued:new Set(marks.valued),today:new Set(marks.basis_today),carried:marks.basis_carried_from};
  }
  let prior;
  return async manifest=>{
    if(continuing && (!held.length || manifest.generation_sha256===original.generation_sha256))return;
    const current=await read(manifest.generation_sha256);
    if(!continuing && current.index.gaps_before.some(d=>d>=period.decision_from && d<=period.observe_through.slice(0,10)))
      throw new SnapshotCoverageError("Missing exchange sessions during handover","/run/data_ref");
    for(const asset of held)if(!continuing && !current.valued.has(asset))
      throw new SnapshotCoverageError("Missing baseline close for "+asset,"/run/initial_state/account_ref");
    if(!held.length || manifest.generation_sha256===original.generation_sha256)return;
    prior??=await read(original.generation_sha256);
    if(current.index.factor_family===prior.index.factor_family)return;
    const basis=(marks,asset)=>marks.today.has(asset)?day:marks.carried[asset];
    for(const asset of held){
      const target=basis(current,asset);
      if(!target || target!==basis(prior,asset))
        throw new SnapshotCoverageError("Missing common settlement basis for "+asset,"/run/initial_state/account_ref");
    }
  };
}

export async function trackingBasisGap(env,track,manifest){
  if(!track.result_ref)return null;
  // The admitted manual refresh already owns the account. This internal read returns no account to its caller.
  const account=await sourceAccount(env,track.researcher_id,"account."+track.result_ref,()=>{});
  const verify=await checkHandover(env,account,null,true);
  try{await verify(manifest);return null;}catch(error){
    if(!(error instanceof SnapshotCoverageError))throw error;
    return {code:"INPUT_NOT_READY",message:error.message,retryable:true,
      missing_input:{session:track.decision_through,catalog_id:"equity.adjustment_factor"}};
  }
}

const signalPath=(policy,name)=>path+"/policy/"+(policy.kind==="top_k_equal_weight"?"score":"signals/"+name);

export async function resolvePortfolio(env,owner,plan,resolve,useScope,release){
  const {policy,execution}=plan.task.strategy;
  const catalog=await readLanguageCatalog(env,release);
  const rule=(kind,ref,field)=>{
    const item=catalog.entries.find(x=>x.kind===kind && x.detail?.definition_ref===ref);
    if(!item)invalid("Unknown "+kind+" reference",field);
    return item;
  };
  rule("market_rules",execution.market_rules_ref,path+"/execution/market_rules_ref");
  const resolved_rules={};
  async function bind(ref,field){
    const definition=await resolveFrozenRule(env.DB,owner,ref,useScope,field);
    resolved_rules[ref]=definition;
    return definition;
  }
  const costField=path+"/execution/cost_model_ref";
  if(/^cost_[a-f0-9]{64}$/.test(execution.cost_model_ref))await bind(execution.cost_model_ref,costField);
  else rule("cost_model",execution.cost_model_ref,costField);
  validateStrategyPrograms(policy);
  const resolved={};
  async function signal(container,key,name){
    const frozen=await resolve(container[key],signalPath(policy,name));
    resolved[name]=frozen;
    container[key]={signal_ref:frozen.signal_ref};
  }
  if(policy.kind==="top_k_equal_weight")await signal(policy,"score","selection");
  if(policy.kind==="framework"){
    for(const name of Object.keys(policy.signals))await signal(policy.signals,name,name);
    for(const [slot,module] of Object.entries(policy.modules)){
      const root=path+"/policy/modules/"+slot;
      if(module.program){rule("runtime",module.program.runtime_ref,root+"/program/runtime_ref");continue;}
      if(/^module_[a-f0-9]{64}$/.test(module.module_ref)){
        const terms=await bind(module.module_ref,root+"/module_ref");
        if(terms.slot!==slot || Object.keys(module.params??{}).length)
          invalid("Module differs from the frozen framework step",root);
        continue;
      }
      const entry=rule("module",module.module_ref,root+"/module_ref");
      if(entry.detail.slot!==slot)invalid("Framework module belongs to another stage",root);
      const params=module.params??{};
      if(!matchesSchema(entry.detail.parameters_schema,params))
        invalid("Module parameters differ from their catalog schema",root+"/params");
      if(slot==="alpha" && (!resolved[params.signal] || resolved[params.signal].definition.universe_ref!==policy.universe_ref))
        invalid("Framework score must refer to a declared signal in this universe",root+"/params/signal");
    }
  }
  if(policy.kind==="direct_python")rule("runtime",policy.program.runtime_ref,path+"/policy/program/runtime_ref");
  return {resolved,resolved_rules};
}

export function portfolioDependencies(plan,resolved,manifest){
  const {policy,execution}=plan.task.strategy;
  const universes=new Set(policy.universe_ref?[policy.universe_ref]:[]);
  const families=new Map([["equity.eod_price",0]]),fields=new Set();
  if(policy.program || Object.values(policy.modules??{}).some(m=>m.program)){families.set("equity.industry_membership",0);fields.add("industry_membership");}
  let warmup=0;
  for(const [name,{definition}] of Object.entries(resolved)){
    const r=signalRequirements(definition.expression,manifest,signalPath(policy,name)+"/expression");
    warmup=Math.max(warmup,r.lookback);
    if(definition.neutralization==="industry")r.families.add("equity.industry_membership");
    for(const family of r.families){
      const history=family==="equity.industry_membership" && !r.industryWarmup?0:r.lookback;
      families.set(family,Math.max(families.get(family)??0,history));
    }
    for(const field of r.fields)fields.add(field);
    if(r.families.has("equity.industry_membership"))fields.add("industry_membership");
    universes.add(definition.universe_ref);
  }
  if([...universes].some(u=>!manifest.universes.includes(u)))invalid("Unknown strategy universe",path+"/policy");
  return {warmup,families,dependencies:[
      ...(fields.size?[{stage:"signal",fields:[...fields].sort(),rule_refs:[...universes].sort()}]:[]),
      {stage:"decision",fields:[],rule_refs:[...universes].sort()},
      {stage:"execution",fields:[execution.at.slice(5)],rule_refs:[execution.market_rules_ref,execution.cost_model_ref]},
      {stage:"valuation",fields:["close"],rule_refs:[]}]};
}

export async function portfolioInputs(env,owner,plan,run,resolve,useScope){
  if(!run.initial_state)invalid("Strategy backtests require a starting account","/run/initial_state");
  if(run.evidence_level)invalid("Strategy runs use standard portfolio evidence","/run/evidence_level");
  if(run.initial_state.kind==="cash" && Number(run.initial_state.amount)>1_000_000_000)invalid("Initial cash exceeds the supported limit","/run/initial_state/amount");
  const source=run.initial_state.kind==="snapshot"?await sourceAccount(env,owner,run.initial_state.account_ref,useScope):null;
  if(source && source.next_session!==run.period.decision_from)invalid("Start on the next exchange session after the source close","/run/initial_state/account_ref");
  const release=await researchRelease(env,run.data_ref,plan.catalog_ref);
  const {resolved,resolved_rules}=await resolvePortfolio(env,owner,plan,resolve,useScope,release);
  return {release,resolved,resolved_rules,account:source,evidence:{level:"standard",tables:["portfolio_summary","portfolio_return_curve","terminal_holdings","execution_events"]
    .map(table=>({table,retention_days:table==="execution_events"?7:null,renewable:false}))}};
}

export async function selectPortfolioData(env,release,plan,run,resolved,source){
  const handover=source && await checkHandover(env,source,run.period);
  return selectResearchData(env,release,run,manifest=>{
    const calendar=manifest.research_sessions;
    const period=run.period,first=calendar.indexOf(period.decision_from),last=calendar.indexOf(period.decision_to);
    const cutoff=period.observe_through.slice(0,10),end=calendar.indexOf(cutoff);
    if(period.decision_to<period.decision_from || period.observe_through<period.decision_to+"T15:00:00+08:00")
      invalid("The cutoff must include all decision closes","/run/period");
    if(first<0 || last<0 || end<0)throw new SnapshotCoverageError("Trading sessions are missing",
      "/run/period",null,"INVALID_PLAN",{session:period.observe_through.slice(0,10)});
    if(source && source.as_of!==calendar[first-1]+"T15:00:00+08:00")throw new SnapshotCoverageError(
      "The dataset lacks the previous settled close","/run/data_ref",null,"INVALID_PLAN",
      {previous_session:source.as_of.slice(0,10)});
    const {warmup,families,dependencies}=portfolioDependencies(plan,resolved,manifest);
    if(first<warmup)throw new SnapshotCoverageError("Insufficient warmup sessions",
      "/run/period/decision_from",null,"INVALID_PLAN",{warmup});
    for(const [family,history] of families)requireFamilyCoverage(manifest,family,first,history,cutoff);
    const total=end-first+1;
    return {total,warmup_sessions:warmup,last_label_matures_at:null,dependencies,estimate:{sessions:total+warmup,max_assets:null,evidence_rows:null,evidence_bytes:null}};
  },async manifest=>{
    if(handover)await handover(manifest);
    await checkOpeningTime(env,manifest,plan.task.strategy,run.period);
  });
}
