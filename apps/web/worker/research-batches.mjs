import {restoredReceipt} from "./recovery-records.mjs";
import {invalidField,toolContract,validateInput} from "./contract.mjs";
import {catalogVersion} from "./data-versions.mjs";
import {datasetDocument} from "./dataset-documents.mjs";
import {ResearchError} from "./errors.mjs";
import {contentHash,experimentIntent} from "./experiment-intent.mjs";
import {batchReservation,cancelActiveExperiment,experimentInsert} from "./experiment-store.mjs";
import {prepareExperiment,requireScopes} from "./experiments.mjs";
import {decisionDue,settlementIndex} from "./portfolio.mjs";
import {bootstrap} from "./reports.mjs";
import {sha256} from "./sha256.mjs";
import {listSnapshot} from "./research-lists.mjs";
import {deliverCompletion} from "./completion-events.mjs";

const states=["queued","running","succeeded","failed","cancelling","cancelled"];
const terminal=new Set(["succeeded","completed_with_failures","failed","cancelled"]);
const missing=()=>new ResearchError("NOT_FOUND","Batch was not found");
const invalid=(message,path)=>new ResearchError("INVALID_PLAN",message,path);

function issue(error,key,pointer,map=()=>pointer){
  const reason=error.body.error;
  const details=reason.issues??[{code:reason.code,message:reason.message,path:reason.path}];
  const member=typeof key==="string" && /^[A-Za-z0-9][A-Za-z0-9._~-]{0,127}$/.test(key)?{item_key:key}:{};
  reason.issues=details.map(detail=>({...detail,path:map(detail.path),...member}));
  reason.path=pointer;
  return error;
}
function validateCommand(raw){
  const contract=toolContract("submit_research_batch");
  if(contract.validate(raw).valid)return;
  const error=new ResearchError("INVALID_INPUT","Invalid batch request");
  const defs=contract.descriptor.inputSchema.$defs;
  if(Array.isArray(raw?.items) && raw.items.length<=20){
    for(const [i,item] of raw.items.entries()){
      const root="/items/"+i;
      let field=invalidField(defs.BatchItem,item,defs,root);
      if(item && typeof item==="object" && (!field || field===root)){
        const strategy=raw.batch_kind==="strategy_sweep" || raw.batch_kind==="independent_strategies";
        if(strategy!==Object.hasOwn(item,"initial_state"))field=root+"/initial_state";
        else if(strategy && Object.hasOwn(item,"evidence_level"))field=root+"/evidence_level";
      }
      if(field)throw issue(error,item?.item_key,field);
    }
  }
  throw error;
}

async function fixedAssetMember(env,manifest,scope,strategy){
  const asset="equity:"+strategy.policy.asset,generation=manifest.generation_sha256;
  const file=await datasetDocument(env,"data/membership/"+generation+".json");
  if(!file)throw new ResearchError("TEMPORARILY_UNAVAILABLE","Published universe index unavailable");
  const index=await file.json();
  if(index.generation_sha256!==generation || !index.pages)throw new ResearchError("TEMPORARILY_UNAVAILABLE","Invalid universe index");
  const shard=(await sha256(new TextEncoder().encode(asset))).slice(0,2);
  const digest=index.pages[shard];
  let spans=[];
  if(digest){
    const page=await datasetDocument(env,"data/membership/pages/"+digest+".json");
    if(!page)throw new ResearchError("TEMPORARILY_UNAVAILABLE","Published universe membership unavailable");
    const bytes=await page.arrayBuffer();
    if(await sha256(bytes)!==digest)throw new ResearchError("TEMPORARILY_UNAVAILABLE","Published universe membership differs from index");
    spans=JSON.parse(new TextDecoder().decode(bytes))[asset]?.[scope.universe_ref]??[];
  }
  const days=manifest.research_sessions,start=days.indexOf(scope.period.decision_from),end=days.indexOf(scope.period.decision_to);
  const firstStartsMonth=start===0 && strategy.schedule.rule==="first_session_of_month" &&
    (await settlementIndex(env,generation)).first_starts_month;
  let interval=0;
  for(let i=start;i<=end;i++){
    if(!decisionDue(strategy.schedule,days,i,start,firstStartsMonth))continue;
    while(interval<spans.length && spans[interval][1]<i)interval++;
    if(!spans[interval] || spans[interval][0]>i)return false;
  }
  return true;
}

async function verifyMember(env,manifest,scope,kind,frozen){
  const {task}=frozen.plan;
  if(task.kind!==(kind==="factor_evaluation"?"factor_evaluation":"strategy_backtest"))
    throw invalid("Member task differs from batch kind","/plan/task/kind");
  const policy=task.strategy?.policy;
  const universes=Object.values(frozen.resolved_signals).map(s=>s.definition.universe_ref);
  if(policy?.universe_ref)universes.push(policy.universe_ref);
  if(universes.some(u=>u!==scope.universe_ref))throw invalid("Member universe differs from batch","/plan/task");
  if(policy?.kind==="buy_notional" && !await fixedAssetMember(env,manifest,scope,task.strategy))
    throw invalid("Fixed security is outside the universe or unverified on a decision date","/plan/task/strategy/policy/asset");
  if(kind==="strategy_sweep"){
    const name=policy.kind==="top_k_equal_weight"?"selection":policy.modules?.alpha?.params?.signal;
    if(!name || !frozen.signals[name])throw invalid("Sweep members must select a common signal","/plan/task/strategy/policy");
    return frozen.signals[name];
  }
}

function batchReceipt(row,items,replayed){
  return {batch_id:row.batch_id,request_id:row.request_id,replayed,state:"queued",items,poll_after_ms:1000};
}
async function previous(db,actor,owner,id,hash){
  const row=await db.prepare("SELECT * FROM research_batches WHERE researcher_id=? AND request_id=?").bind(owner,id).first();
  if(!row)return null;
  if(row.request_hash!==hash)throw new ResearchError("IDEMPOTENCY_CONFLICT","Request belongs to another batch","/request_id");
  requireScopes(actor,JSON.parse(row.source_scopes));
  const {results}=await db.prepare("SELECT item_key,experiment_id FROM batch_member_outcomes WHERE batch_id=? ORDER BY ordinal").bind(row.batch_id).all();
  return batchReceipt(row,results,true);
}

export async function batchIntent(raw){
  validateCommand(raw);
  const {batch_kind,scope,items}=raw;
  const keys=new Set(),children=[];
  for(const [i,{item_key,initial_state,evidence_level,...fields}] of items.entries()){
    if(keys.has(item_key))throw issue(new ResearchError("INVALID_INPUT","Duplicate batch item key"),item_key,"/items/"+i+"/item_key");
    keys.add(item_key);
    const run={period:scope.period,...(initial_state && {initial_state}),...(evidence_level && {evidence_level})};
    children.push(await experimentIntent({...fields,run,folder_id:"folder_batch_research",request_id:crypto.randomUUID()}));
  }
  const hash=await contentHash([batch_kind,scope.universe_ref,children.map((child,i)=>[items[i].item_key,child.hash])]);
  return {hash,children};
}

export async function submitBatch(env,actor,raw){
  requireScopes(actor,["research:execute"]);
  const {hash,children}=await batchIntent(raw);
  const {request_id,batch_kind,scope,items}=raw;
  const {researcher_id:owner}=await bootstrap(env,actor.subject);
  const replay=await restoredReceipt(env.DB,actor,owner,"submit_research_batch",request_id,hash)??await previous(env.DB,actor,owner,request_id,hash);
  if(replay)return replay;
  const {manifest}=await catalogVersion(env);
  if(!manifest.universes.includes(scope.universe_ref))throw invalid("Unknown batch universe","/scope/universe_ref");
  const batchId=crypto.randomUUID(),created=new Date(),sources=new Set(),records=[],inserts=[];
  let signal,resolvedScope;
  for(const [ordinal,item] of items.entries()){
    const {item_key}=item;
    const experiment_id=crypto.randomUUID();
    try{
      const {command,hash}=children[ordinal];
      const frozen=await prepareExperiment(env,actor,owner,command,manifest.data_ref);
      const selection=await verifyMember(env,manifest,scope,batch_kind,frozen);
      if(signal && signal!==selection)throw invalid("Sweep members must select the same resolved signal","/plan/task/strategy/policy");
      signal=selection;
      resolvedScope??={...scope,data_ref:manifest.data_ref,period:frozen.run.period};
      frozen.source_scopes.forEach(value=>sources.add(value));
      inserts.push(experimentInsert(env.DB,{owner,command,hash,frozen,id:experiment_id,created,batchId}));
      inserts.push(env.DB.prepare(`INSERT INTO batch_members(batch_id,ordinal,item_key,experiment_id)
        SELECT batch_id,?,?,? FROM research_batches WHERE batch_id=?`).bind(ordinal,item_key,experiment_id,batchId));
      records.push({item_key,experiment_id});
    }catch(error){
      if(!(error instanceof ResearchError))throw error;
      const memberPath=(path="/plan")=>{
        if(path==="/run" || path==="/run/data_ref")return "/scope";
        if(path.startsWith("/run/period"))return "/scope"+path.slice(4);
        return "/items/"+ordinal+(item.plan.plan_ref && path.startsWith("/plan")?"/plan/plan_ref":path.replace(/^\/run\//,"/"));
      };
      throw issue(error,item_key,memberPath(error.body.error.path),memberPath);
    }
  }
  const reserve=batchReservation(env.DB,{batchId,owner,command:raw,hash,scopes:[...sources],scope:resolvedScope,created,notifyChat:actor.source==="chat"});
  const revision=env.DB.prepare(`INSERT INTO research_list_revisions(researcher_id,resource,id,fields)
    SELECT researcher_id,'batch',batch_id,fields FROM batch_list_fields WHERE batch_id=?`).bind(batchId);
  const [insert]=await env.DB.batch([reserve,...inserts,revision]);
  if(insert.meta.changes)return batchReceipt({batch_id:batchId,request_id},records,false);
  const existing=await previous(env.DB,actor,owner,request_id,hash);
  if(existing)return existing;
  throw new ResearchError("QUOTA_EXCEEDED","Daily experiment limit cannot cover this batch");
}

function summary(row){
  return {batch_id:row.batch_id,batch_kind:row.batch_kind,state:row.state,created_at:row.created_at,
    counts:Object.fromEntries(states.map(state=>[state,row[state]]))};
}
const ownerFor=(db,subject)=>db.prepare("SELECT id FROM researchers WHERE workos_subject=?").bind(subject).first("id");
export async function getBatch(env,actor,query){
  requireScopes(actor,["research:read"]);
  const {id}=validateInput("get_research_batch",query),owner=await ownerFor(env.DB,actor.subject);
  const [header,members]=await env.DB.batch([
    env.DB.prepare("SELECT * FROM batch_progress WHERE researcher_id=? AND batch_id=?").bind(owner,id),
    env.DB.prepare(`SELECT m.item_key,m.experiment_id,m.state,m.result_ref,m.error_json FROM batch_member_outcomes m
      JOIN research_batches b USING(batch_id) WHERE b.researcher_id=? AND m.batch_id=? ORDER BY ordinal`).bind(owner,id),
  ]);
  const row=header.results[0];
  if(!row)throw missing();
  return {...summary(row),scope:JSON.parse(row.scope_json),
    progress:{stage:terminal.has(row.state)?"finished":row.state,completed:row.failed+row.succeeded+row.cancelled,total:row.total,unit:"item"},
    items:members.results.map(({error_json,...item})=>({...item,error:JSON.parse(error_json)}))};
}

export async function listBatches(env,actor,raw){
  requireScopes(actor,["research:read"]);
  const {filters={},cursor,limit=20}=validateInput("list_research_batches",raw);
  const query={...filters};
  for(const key of ["kinds","states"])if(query[key])query[key]=query[key].toSorted();
  const {page,owner,version,after}=await listSnapshot(env,actor,"batch",query,cursor);
  const parts=["h.researcher_id=?","h.resource='batch'","h.seq<=?","(h.next_seq IS NULL OR h.next_seq>?)"];
  const args=[owner,Number(version),Number(version)];
  for(const [field,selected] of [["b.batch_kind",query.kinds],["json_extract(h.fields,'$.state')",query.states]]){
    if(selected){parts.push(field+" IN (SELECT value FROM json_each(?))");args.push(JSON.stringify(selected));}
  }
  if(query.data_ref){parts.push("json_extract(b.scope_json,'$.data_ref')=?");args.push(query.data_ref);}
  if(after){parts.push("(b.created_at,b.batch_id)<(?,?)");args.push(...after);}
  const {results}=await env.DB.prepare(`SELECT b.batch_id,b.batch_kind,b.created_at,h.fields FROM research_list_revisions h
    JOIN research_batches b ON b.batch_id=h.id AND b.researcher_id=h.researcher_id WHERE `+parts.join(" AND ")+" ORDER BY b.created_at DESC,b.batch_id DESC LIMIT ?")
    .bind(...args,limit+1).all();
  return page.render(results.map(({fields,...batch})=>({key:[batch.created_at,batch.batch_id],item:{...batch,...JSON.parse(fields)}})),limit,version,(items,next_cursor)=>({items,next_cursor}));
}

export async function cancelBatch(env,actor,raw){
  requireScopes(actor,["research:cancel"]);
  const {id,request_id}=validateInput("cancel_research_batch",raw);
  const db=env.DB,owner=await ownerFor(db,actor.subject);
  const old=await restoredReceipt(db,actor,owner,"cancel_research_batch",request_id,await contentHash(id));
  if(old)return old;
  const held=await db.prepare(`SELECT 1 FROM research_batches b JOIN batch_members m USING(batch_id) JOIN recovery_compute_holds h ON h.resource_id=m.experiment_id
    WHERE b.researcher_id=? AND b.batch_id=? LIMIT 1`).bind(owner,id).first();
  if(held)throw new ResearchError("TEMPORARILY_UNAVAILABLE","Batch members are awaiting reconciliation");
  const [accepted,,,stored]=await db.batch([
    db.prepare(`INSERT INTO batch_cancellations SELECT researcher_id,?,batch_id,
      CASE WHEN queued+running+cancelling>0 THEN 'cancelling' ELSE state END
      FROM batch_progress WHERE researcher_id=? AND batch_id=? ON CONFLICT DO NOTHING`).bind(request_id,owner,id),
    db.prepare(`UPDATE research_batches SET cancel_requested=1 WHERE researcher_id=? AND batch_id=? AND EXISTS(
      SELECT 1 FROM batch_cancellations WHERE researcher_id=? AND request_id=? AND batch_id=? AND state='cancelling')`).bind(owner,id,owner,request_id,id),
    db.prepare(`${cancelActiveExperiment}
      WHERE state IN ('queued','running','cancelling') AND researcher_id=? AND experiment_id IN (
      SELECT m.experiment_id FROM batch_members m JOIN batch_cancellations c USING(batch_id)
      WHERE c.researcher_id=? AND c.request_id=? AND c.batch_id=? AND c.state='cancelling')`).bind(owner,owner,request_id,id),
    db.prepare("SELECT batch_id,state FROM batch_cancellations WHERE researcher_id=? AND request_id=?").bind(owner,request_id),
  ]);
  const result=stored.results[0];
  if(!result)throw missing();
  if(result.batch_id!==id)throw new ResearchError("IDEMPOTENCY_CONFLICT","Request belongs to another batch cancellation","/request_id");
  await deliverCompletion(env,"batch.finished."+id);
  return {...result,request_id,replayed:!accepted.meta.changes};
}
