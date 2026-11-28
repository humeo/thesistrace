import {dataSource} from "./catalog.mjs";
import {catalogVersion} from "./data-versions.mjs";
import {verifiedDatasetJson} from "./dataset-documents.mjs";
import {ResearchError} from "./errors.mjs";
import {contentHash} from "./experiment-intent.mjs";
import {resolvePlan,resolveSignal} from "./experiments.mjs";
import {portfolioDependencies,resolvePortfolio,trackingBasisGap} from "./portfolio.mjs";

const evidencePolicy={level:"standard",tables:["portfolio_summary","portfolio_daily_account","terminal_holdings","execution_events","input_versions"]
  .map(table=>({table,retention_days:table==="execution_events"?7:null,renewable:table==="execution_events"}))};
const invalid=(message,path)=>new ResearchError("INVALID_PLAN",message,path);

export async function forwardInputs(env,owner,input,context,useScope){
  if(context.data_source_ref!==dataSource)throw invalid("Unknown daily data source","/context/data_source_ref");
  const plan=structuredClone(await resolvePlan(env.DB,owner,input,useScope));
  if(plan.task.kind!=="strategy_backtest")throw invalid("Only strategies support forward testing","/plan/task/kind");
  if(Number(context.initial_state.amount)>1_000_000_000)throw invalid("Initial cash exceeds the supported limit","/context/initial_state/amount");
  plan.task.strategy.execution.unfilled??="cancel_remainder";
  const {row,manifest}=await catalogVersion(env,undefined,plan.catalog_ref);
  const {resolved,resolved_rules}=await resolvePortfolio(env,owner,plan,
    (value,field)=>resolveSignal(env.DB,owner,plan.catalog_ref,value,useScope,field),useScope,row);
  const {warmup,families,dependencies}=portfolioDependencies(plan,resolved,{...manifest,fields:manifest.catalog_fields});
  const compile_hash=await contentHash({plan,context,resolved_signals:resolved});
  const signals=Object.fromEntries(Object.entries(resolved).map(([name,s])=>[name,s.signal_ref]));
  return {row,manifest,preview:{valid:true,scope:"complete",issues:[],compile_hash,dependencies,warmup_sessions:warmup,
    last_label_matures_at:null,estimate:{sessions:null,max_assets:null,evidence_rows:null,evidence_bytes:null}},
    frozen:{plan,plan_ref:"plan_"+await contentHash(plan),compile_hash,resolved_signals:resolved,signals,resolved_rules,
      initial_state:context.initial_state,calculation_initial_state:context.initial_state,evidence_policy:evidencePolicy,dependencies,families:Object.fromEntries(families),warmup}};
}

export async function trackingCalendar(env,manifest,row){
  const generation=manifest.generation_sha256;
  const coverage=await verifiedDatasetJson(env,"data/forward-coverage/"+generation+".json",row.forward_coverage_sha256);
  if(coverage?.generation_sha256!==generation)throw new ResearchError("TEMPORARILY_UNAVAILABLE","Tracking coverage differs from its data version");
  return {days:[...manifest.research_sessions,...coverage.missing_sessions,...manifest.calendar_tail].sort(),coverage};
}

export function firstSession(days,now){
  const today=new Date(now.valueOf()+8*3600_000).toISOString().slice(0,10);
  const first=days.find(day=>Date.parse(day+"T15:00:00+08:00")>now.valueOf());
  if(!first || today<days[0])throw new ResearchError("DATA_REF_UNAVAILABLE","The published exchange calendar does not cover registration");
  return first;
}

export function readyInterval(track,frozen,manifest,{days,coverage},now){
  const start=track.decision_through?days.indexOf(track.decision_through)+1:days.indexOf(track.first_session);
  if(start<0)throw new ResearchError("DATA_REF_UNAVAILABLE","The published calendar does not cover the registration day");
  const through=manifest.data_coverage.published_through,end=days.findLastIndex(day=>day<=through && Date.parse(day+"T15:00:00+08:00")<=now.valueOf());
  const target={data_ref:manifest.data_ref,from_session:days[start],through_session:null};
  function result(reason=null){return {target:target.through_session?target:null,reason,through};}
  function missing(session,catalog_id){
    return result({code:"INPUT_NOT_READY",message:"A required daily input is unavailable",retryable:true,missing_input:{session,catalog_id}});
  }
  const actual=new Set(manifest.research_sessions);
  if(track.decision_through && (!start || !actual.has(track.decision_through)))return missing(track.decision_through,"close");
  if(start>end)return result();
  if(start<frozen.warmup)return missing(days[start],"close");
  const phases=frozen.dependencies;
  const fields=new Set(phases.flatMap(p=>p.fields));
  const universes=new Map(phases.filter(p=>p.stage==="signal" || p.stage==="decision").flatMap(p=>p.rule_refs).map(
    u=>[u,new Set(coverage.missing_universe_sessions[u])]));
  for(let i=start-frozen.warmup;i<=end;i++){
    const day=days[i];
    if(!actual.has(day))return missing(day,"close");
    for(const field of fields){
      const family=field==="industry_membership"?"equity.industry_membership":manifest.catalog_fields[field];
      if(i<start-(frozen.families[family]??0))continue;
      const bounds=manifest.field_coverage[family]??manifest.family_coverage[family];
      if(!family || (field!=="industry_membership" && !Object.hasOwn(manifest.fields,field)) ||
        !bounds || day<(bounds.available_from??bounds.start) || day>(bounds.available_to??bounds.end) ||
        (Object.hasOwn(bounds,"published_through") && (!bounds.published_through || day>bounds.published_through)) ||
        bounds.known_gaps?.some(g=>day>=g.from && day<=g.to))return missing(day,field);
    }
    for(const [id,gaps] of universes)if(!Object.hasOwn(coverage.missing_universe_sessions,id) || gaps.has(day))return missing(day,id);
    if(i>=start)target.through_session=day;
  }
  return result();
}

export async function currentInterval(env,track,frozen,now,requested=null) {
  const {row,manifest}=await catalogVersion(env);
  if(row.catalog_ref!==frozen.plan.catalog_ref){
    return {target:null,through:manifest.data_coverage.published_through,
      reason:{code:"INPUT_NOT_READY",message:"The strategy catalog is unavailable in the current data",
        retryable:true,missing_input:{session:requested?.from_session??track.decision_through??track.first_session,
          catalog_id:frozen.plan.catalog_ref}}};
  }
  const calendar=await trackingCalendar(env,manifest,row);
  const result=readyInterval(track,frozen,manifest,calendar,now);
  if(requested){
    // A replacement may reprice the admitted dates but cannot extend the advance.
    if(!result.target || result.target.from_session!==requested.from_session ||
       result.target.through_session<requested.through_session){
      result.target=null;
      result.reason??={code:"INPUT_NOT_READY",message:"The current data does not cover the queued dates",
        retryable:true,missing_input:{session:requested.through_session,catalog_id:"close"}};
    }else if(result.target.through_session>requested.through_session){
      result.target.through_session=requested.through_session;
      result.reason=null;
    }
  }
  if(result.target && track.result_ref){
    const gap=await trackingBasisGap(env,track,manifest);
    if(gap)return {...result,target:null,reason:gap};
  }
  return {...result,generation_sha256:manifest.generation_sha256};
}
