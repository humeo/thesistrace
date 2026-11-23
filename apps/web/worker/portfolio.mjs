import {ResearchError} from "./errors.mjs";
import {readLanguageCatalog,selectResearchData,SnapshotCoverageError} from "./data-versions.mjs";
import {signalRequirements} from "./factor-expression.mjs";
import {matchesSchema} from "./contract.mjs";

const path="/plan/task/strategy";
const invalid=(message,field)=>{throw new ResearchError("INVALID_PLAN",message,field);};
const absent=()=>new ResearchError("NOT_FOUND","Source account was not found","/run/initial_state/account_ref");

async function sourceAccount(env,owner,accountRef,useScope){
  if(!accountRef.startsWith("account."))throw absent();
  const ref=accountRef.slice("account.".length);
  const published=await env.DB.prepare(`SELECT r.* FROM published_results r WHERE r.researcher_id=? AND r.result_ref=?
    AND NOT EXISTS (SELECT 1 FROM experiments e WHERE r.owner_kind='experiment' AND e.experiment_id=r.owner_id AND e.deleted_at IS NOT NULL)`).bind(owner,ref).first();
  if(!published)throw absent();
  useScope(published.owner_kind==="experiment"?"research:read":"tracking:read");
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

export async function portfolioInputs(env,owner,plan,run,resolve,useScope){
  const {policy,execution}=plan.task.strategy;
  if(!run.initial_state)invalid("Strategy backtests require a starting account","/run/initial_state");
  if(run.evidence_level)invalid("Strategy runs use standard portfolio evidence","/run/evidence_level");
  if(run.initial_state.kind==="cash" && Number(run.initial_state.amount)>1_000_000_000)invalid("Initial cash exceeds the supported limit","/run/initial_state/amount");
  const source=run.initial_state.kind==="snapshot"?await sourceAccount(env,owner,run.initial_state.account_ref,useScope):null;
  if(source && source.next_session!==run.period.decision_from)invalid("Start on the next exchange session after the source close","/run/initial_state/account_ref");
  const catalog=await readLanguageCatalog(env,plan.catalog_ref);
  const rule=(kind,ref,field)=>{
    const item=catalog.entries.find(x=>x.kind===kind && (x.detail?.definition_ref??x.id)===ref);
    if(!item)invalid("Unknown "+kind+" reference",field);
    return item;
  };
  rule("market_rules",execution.market_rules_ref,path+"/execution/market_rules_ref");
  rule("cost_model",execution.cost_model_ref,path+"/execution/cost_model_ref");
  const resolved={};
  async function signal(container,key,name){
    const frozen=await resolve(container[key]);
    resolved[name]=frozen;
    container[key]={signal_ref:frozen.signal_ref};
  }
  if(policy.kind==="top_k_equal_weight")await signal(policy,"score","selection");
  if(policy.kind==="framework"){
    for(const name of Object.keys(policy.signals))await signal(policy.signals,name,name);
    for(const [slot,module] of Object.entries(policy.modules)){
      const root=path+"/policy/modules/"+slot;
      if(module.program){rule("runtime",module.program.runtime_ref,root+"/program/runtime_ref");continue;}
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
  const {row:version,value:assessment}=await selectResearchData(env,run.data_ref,plan.catalog_ref,run.period,manifest=>{
    const calendar=manifest.research_sessions;
    const period=run.period,first=calendar.indexOf(period.decision_from),last=calendar.indexOf(period.decision_to);
    const cutoff=period.observe_through.slice(0,10),end=calendar.indexOf(cutoff);
    if(period.decision_to<period.decision_from || period.observe_through<period.decision_to+"T15:00:00+08:00")
      invalid("The cutoff must include all decision closes","/run/period");
    if(first<0 || last<0 || end<0)throw new SnapshotCoverageError("Trading sessions are missing","/run/period");
    if(source && source.as_of!==calendar[first-1]+"T15:00:00+08:00")throw new SnapshotCoverageError("The dataset lacks the previous settled close","/run/data_ref");
    const universes=new Set(policy.universe_ref?[policy.universe_ref]:[]);
    const families=new Set(["equity.eod_price"]),fields=new Set();
    if(policy.program || Object.values(policy.modules??{}).some(m=>m.program))families.add("equity.industry_membership");
    let warmup=0;
    for(const {definition} of Object.values(resolved)){
      const r=signalRequirements(definition.expression,manifest);
      warmup=Math.max(warmup,r.lookback);
      for(const family of r.families)families.add(family);
      for(const field of r.fields)fields.add(field);
      if(definition.neutralization==="industry")families.add("equity.industry_membership");
      universes.add(definition.universe_ref);
    }
    if([...universes].some(u=>!manifest.universes.includes(u)))invalid("Unknown strategy universe",path+"/policy");
    if(first<warmup)throw new SnapshotCoverageError("Insufficient warmup sessions","/run/period/decision_from");
    for(const family of families){
      const bounds=manifest.family_coverage[family],quality=manifest.field_coverage?.[family],begin=calendar[first-warmup];
      if(!bounds || bounds.start>begin || bounds.end<cutoff || (quality && (!quality.published_through || quality.published_through<cutoff ||
          quality.known_gaps.some(g=>g.from<=cutoff && g.to>=begin))))throw new SnapshotCoverageError("Insufficient strategy data coverage: "+family,"/run/data_ref");
    }
    const total=end-first+1;
    return {total,warmup_sessions:warmup,last_label_matures_at:null,dependencies:[
      ...(fields.size?[{stage:"signal",fields:[...fields].sort(),rule_refs:[...universes].sort()}]:[]),
      {stage:"decision",fields:[],rule_refs:[...universes].sort()},
      {stage:"execution",fields:[execution.at.slice(5)],rule_refs:[execution.market_rules_ref,execution.cost_model_ref]},
      {stage:"valuation",fields:["close"],rule_refs:[]}],estimate:{sessions:total+warmup,max_assets:null,evidence_rows:null,evidence_bytes:null}};
  });
  return {version,assessment,resolved,account:source,evidence:{level:"standard",tables:["portfolio_summary","portfolio_daily_account","terminal_holdings","execution_events"]
    .map(table=>({table,retention_days:null,renewable:false}))}};
}
