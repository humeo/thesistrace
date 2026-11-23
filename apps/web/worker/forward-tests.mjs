import {requireVerifiedState} from "./recovery-visibility.mjs";
import {restoredReceipt,witnessDeletion} from "./recovery-records.mjs";
import {trackingBasisGap} from "./portfolio.mjs";
import {validateInput,validateOwnerCommand} from "./contract.mjs";
import {contentHash} from "./experiment-intent.mjs";
import {requireScopes} from "./experiments.mjs";
import {bootstrap} from "./reports.mjs";
import {ResearchError} from "./errors.mjs";
import {catalogVersion} from "./data-versions.mjs";
import {firstSession,forwardInputs,readyInterval,trackingCalendar} from "./forward-inputs.mjs";
import {listSnapshot} from "./research-lists.mjs";
import {collectionPage} from "./collection-page.mjs";
import quota from "../../auth/src/quota-policy.config.json" with { type:"json" };

const missing=()=>new ResearchError("NOT_FOUND","Tracking project was not found");
const conflict=message=>new ResearchError("STATE_CONFLICT",message);
const ownerId=(db,actor)=>db.prepare("SELECT id FROM researchers WHERE workos_subject=?").bind(actor.subject).first("id");
const quotaLimit="CASE plan_tier WHEN 'free' THEN ? WHEN 'pro' THEN ? WHEN 'max' THEN ? END";
const limits=["free","pro","max"].map(tier=>quota.plans[tier].active_daily_track_limit);
const changedBy="EXISTS(SELECT 1 FROM forward_commands WHERE nonce=?)";
const pageResult=(items,next_cursor)=>({items,next_cursor});

async function previous(db,actor,owner,op,command,hash){
  const old=await restoredReceipt(db,actor,owner,"forward."+op,command.request_id,hash);
  if(old)return old;
  const row=await db.prepare(`SELECT c.request_hash,c.receipt,f.source_scopes FROM forward_commands c JOIN forward_tests f ON c.track_id=f.id
    WHERE c.researcher_id=? AND c.operation=? AND c.request_id=?`).bind(owner,op,command.request_id).first();
  if(!row)return null;
  if(row.request_hash!==hash)throw new ResearchError("IDEMPOTENCY_CONFLICT","This key belongs to another tracking command","/request_id");
  if(op==="start")requireScopes(actor,JSON.parse(row.source_scopes));
  return {...JSON.parse(row.receipt),replayed:true};
}

export async function forwardStartIntent(raw){
  if(raw?.plan?.task?.kind==="factor_evaluation")throw new ResearchError("INVALID_PLAN","Only strategies can be tracked","/plan/task/kind");
  const command=validateInput("start_forward_test",raw);
  const {plan,initial_state,data_source_ref}=structuredClone(command);
  if(plan.task?.kind==="strategy_backtest")plan.task.strategy.execution.unfilled??="cancel_remainder";
  const hash=await contentHash([plan,initial_state,data_source_ref]);
  return {command,plan,hash};
}

export const forwardActionHash=command=>contentHash(command.selected_ids?
  {...command,selected_ids:command.selected_ids.toSorted()}:command);

export async function startForward(env,actor,raw){
  requireScopes(actor,["tracking:execute"]);
  const {command,plan,hash}=await forwardStartIntent(raw);
  const {initial_state,data_source_ref,request_id}=command;
  const db=env.DB,{researcher_id:owner}=await bootstrap(env,actor.subject);
  const old=await previous(db,actor,owner,"start",command,hash);
  if(old)return old;
  const scopes=new Set(),useScope=scope=>{requireScopes(actor,[scope]);scopes.add(scope);};
  const {manifest,frozen}=await forwardInputs(env,owner,plan,{mode:"forward",initial_state,data_source_ref},useScope);
  const {days}=await trackingCalendar(env,manifest),now=new Date(),id=crypto.randomUUID(),first=firstSession(days,now);
  const receipt={forward_test_id:id,request_id,replayed:false,state:"active",registered_at:now.toISOString(),first_session:first,
    plan_ref:frozen.plan_ref,signals:frozen.signals,evidence_policy:frozen.evidence_policy};
  const [insert]=await db.batch([
    db.prepare(`INSERT INTO forward_tests(id,researcher_id,start_key,registered_at,first_session,data_source_ref,plan_ref,frozen_json,source_scopes,state)
      SELECT ?,id,?,?,?,?,?,?,?,'active' FROM researchers WHERE id=? AND
      (SELECT count(*) FROM tracking_quota_members WHERE researcher_id=? AND selected=1)<`+quotaLimit+" ON CONFLICT(researcher_id,start_key) DO NOTHING")
      .bind(id,request_id,receipt.registered_at,first,data_source_ref,frozen.plan_ref,JSON.stringify(frozen),JSON.stringify([...scopes]),owner,owner,...limits),
    db.prepare("INSERT INTO forward_commands SELECT researcher_id,'start',start_key,?,?,id,? FROM forward_tests WHERE id=?")
      .bind(crypto.randomUUID(),hash,JSON.stringify(receipt),id),
    db.prepare("INSERT INTO tracking_quota_members SELECT researcher_id,id,1 FROM forward_tests WHERE id=?").bind(id),
  ]);
  if(insert.meta.changes)return receipt;
  const existing=await previous(db,actor,owner,"start",command,hash);
  if(existing)return existing;
  throw new ResearchError("QUOTA_EXCEEDED","The active strategy limit has been reached");
}

async function modify(env,actor,op,command,prepare){
  const db=env.DB,owner=await ownerId(db,actor);
  const hash=await forwardActionHash(command),id=command.id;
  for(let attempt=0;attempt<4;attempt++){
    const old=await previous(db,actor,owner,op,command,hash);
    if(old)return old;
    const row=await db.prepare("SELECT * FROM forward_tests WHERE researcher_id=? AND id=? AND deleted_at IS NULL").bind(owner,id).first();
    if(!row){
      const replay=await previous(db,actor,owner,op,command,hash);
      if(replay)return replay;
      throw missing();
    }
    await requireVerifiedState(db,id);
    const nonce=crypto.randomUUID();
    const {body,writes=[],guard="1",guardArgs=[]}=await prepare(row,nonce);
    const receipt={...body,forward_test_id:id,request_id:command.request_id,replayed:false};
    const [saved]=await db.batch([db.prepare(`INSERT INTO forward_commands
      SELECT researcher_id,?,?,?,?,id,? FROM forward_tests WHERE id=? AND revision=? AND deleted_at IS NULL AND (${guard}) ON CONFLICT DO NOTHING`)
      .bind(op,command.request_id,nonce,hash,JSON.stringify(receipt),id,row.revision,...guardArgs),
      ...writes,db.prepare("UPDATE forward_tests SET revision=revision+1 WHERE id=? AND "+changedBy).bind(id,nonce)]);
    if(saved.meta.changes)return receipt;
  }
  throw new ResearchError("TEMPORARILY_UNAVAILABLE","Tracking changed during this request. Retry the same command.");
}

export async function refreshForward(env,actor,raw){
  requireScopes(actor,["tracking:execute"]);
  const command=validateInput("refresh_forward_test",raw);
  const db=env.DB;
  return modify(env,actor,"refresh",command,async(row,nonce)=>{
    if(["stopping","stopped"].includes(row.state))throw conflict("Tracking has stopped");
    const existing=await db.prepare("SELECT * FROM forward_advances WHERE track_id=? AND state IN ('queued','running','blocked')").bind(row.id).first();
    const quotaRows=await db.prepare(`SELECT q.forward_test_id,q.selected,plan_tier,`+quotaLimit+` AS limit_count FROM tracking_quota_members q
      JOIN researchers ON researchers.id=q.researcher_id WHERE q.researcher_id=? ORDER BY q.forward_test_id`).bind(...limits,row.researcher_id).all();
    const members=quotaRows.results,limit=members[0]?.limit_count??0;
    const eligible=members.map(q=>q.forward_test_id),selected=members.filter(q=>q.selected).map(q=>q.forward_test_id),writes=[];
    const over=selected.length>limit;
    let selection=command.selected_ids;
    if(!selection && over){
      const err=new ResearchError("SELECTION_REQUIRED","Select the strategies to keep tracking");
      err.body.error.selection={max_active:limit,eligible_ids:selected};
      throw err;
    }
    if(!selection && !selected.includes(row.id))selection=[...selected,row.id];
    const roster={guard:`(SELECT plan_tier FROM researchers WHERE id=?)=? AND
      (SELECT json_group_array(json_array(forward_test_id,selected)) FROM
        (SELECT forward_test_id,selected FROM tracking_quota_members WHERE researcher_id=? ORDER BY forward_test_id))=?`,
      guardArgs:[row.researcher_id,members[0]?.plan_tier??"",row.researcher_id,JSON.stringify(members.map(q=>[q.forward_test_id,q.selected]))]};
    if(selection){
      if(!selection.includes(row.id) || new Set(selection).size!==selection.length || selection.length>limit ||
        selection.some(id=>!eligible.includes(id)) || (over && (selection.length!==limit || selection.some(id=>!selected.includes(id)))) ||
        (!over && selected.some(id=>!selection.includes(id))))
        throw new ResearchError("INVALID_INPUT","Choose active strategies within the current limit","/selected_ids");
      writes.push(db.prepare("UPDATE tracking_quota_members SET selected=forward_test_id IN (SELECT value FROM json_each(?)) WHERE researcher_id=? AND "+changedBy)
        .bind(JSON.stringify(selection),row.researcher_id,nonce));
    }
    const previous=JSON.parse(row.last_advance);
    const summary=(outcome,target=null,reason=null)=>({state:reason?"blocked":"active",outcome,target,reason,decision_through:row.decision_through});
    if(existing && existing.state!=="blocked")return {body:summary("already_queued",JSON.parse(existing.target_json)),writes,...roster};
    const frozen=JSON.parse(row.frozen_json);
    const {row:version,manifest}=await catalogVersion(env,existing?JSON.parse(existing.target_json).data_ref:undefined,frozen.plan.catalog_ref);
    const now=new Date(),stamp=now.toISOString();
    let {target,reason,through}=existing?{target:JSON.parse(existing.target_json),reason:JSON.parse(existing.after_target_gap),through:row.data_through}:
      readyInterval(row,frozen,manifest,await trackingCalendar(env,manifest),now);
    if(!existing && target && row.result_ref){
      const gap=await trackingBasisGap(env,row,manifest);
      if(gap){target=null;reason=gap;}
    }
    const state=target || !reason?"active":"blocked";
    const next=target?{state:"queued",target,updated_at:stamp}:previous;
    if(target){
      if(existing)writes.push(db.prepare("UPDATE forward_advances SET state='queued',lease_id=NULL,lease_expires=NULL WHERE id=? AND "+changedBy)
        .bind(existing.id,nonce));
      else {
        const run={data_ref:target.data_ref,initial_state:frozen.calculation_initial_state,period:{decision_from:target.from_session,decision_to:target.through_session,
          observe_through:target.through_session+"T15:00:00+08:00"}};
        writes.push(db.prepare(`INSERT INTO forward_advances(id,track_id,created_at,state,target_json,frozen_json,predecessor_ref,after_target_gap)
          SELECT ?,?,?,'queued',?,?,?,? WHERE `+changedBy).bind(crypto.randomUUID(),row.id,stamp,JSON.stringify(target),
          JSON.stringify({...frozen,run,data_manifest_key:version.manifest_key,first_session:row.first_session}),row.result_ref,JSON.stringify(reason),nonce));
      }
    }
    writes.push(db.prepare("UPDATE forward_tests SET state=?,last_advance=?,blocked_reason=?,data_through=? WHERE id=? AND "+changedBy)
      .bind(state,next?JSON.stringify(next):null,!target && reason?JSON.stringify(reason):null,through,row.id,nonce));
    return {body:summary(target?"queued":reason?"waiting_for_data":"up_to_date",target,target?null:reason),writes,...roster};
  });
}

export async function stopForward(env,actor,raw){
  requireScopes(actor,["tracking:stop"]);
  const command=validateInput("stop_forward_test",raw),db=env.DB;
  return modify(env,actor,"stop",command,async(row,nonce)=>{
    const cutoff=row.stop_cutoff??new Date().toISOString();
    const last=JSON.parse(row.last_advance);
    const state=last?.state==="running" || last?.state==="stopping"?"stopping":"stopped";
    const body={state,stop_cutoff:cutoff,result_ref:row.result_ref};
    const stopped=last && ["queued","running","blocked","stopping"].includes(last.state)?{...last,state:state==="stopping"?"stopping":"cancelled",updated_at:cutoff}:last;
    return {body,writes:[
      db.prepare("UPDATE forward_tests SET state=?,stop_cutoff=?,last_advance=?,blocked_reason=NULL WHERE id=? AND "+changedBy)
        .bind(state,cutoff,stopped?JSON.stringify(stopped):null,row.id,nonce),
      db.prepare("UPDATE forward_advances SET state='cancelled' WHERE track_id=? AND state IN ('queued','blocked') AND "+changedBy).bind(row.id,nonce),
    ]};
  });
}

export async function deleteForward(env,actor,raw){
  if(!actor.owner)throw new ResearchError("FORBIDDEN","Only the owner may delete tracking");
  validateOwnerCommand("track_delete",raw);
  const owner=await ownerId(env.DB,actor);
  return witnessDeletion(env,owner,"forward_test",raw.id,()=>modify(env,actor,"delete",raw,async(row,nonce)=>{
    if(row.state!=="stopped")throw conflict("Stop tracking before deletion");
    return {body:{},writes:[env.DB.prepare("UPDATE forward_tests SET deleted_at=? WHERE id=? AND "+changedBy).bind(new Date().toISOString(),row.id,nonce)]};
  }));
}

export async function getForward(env,actor,raw){
  requireScopes(actor,["tracking:read"]);
  const {id,view="detail",include_plan,cursor,limit=20}=validateInput("get_forward_test",raw);
  const db=env.DB,owner=await ownerId(db,actor);
  const track=await db.prepare("SELECT * FROM forward_tests WHERE researcher_id=? AND id=? AND deleted_at IS NULL").bind(owner,id).first();
  if(!track)throw missing();
  await requireVerifiedState(db,id);
  if(view==="publications"){
    const page=await collectionPage(env,actor.subject,"forward.publications",{id},cursor,3600);
    const version=page.position?.version??String(await db.prepare("SELECT COALESCE(MAX(seq),0) n FROM forward_publications WHERE track_id=?").bind(id).first("n"));
    const {results}=await db.prepare(`SELECT p.seq,p.result_ref,p.decision_through,r.published_at FROM forward_publications p JOIN published_results r USING(result_ref)
      WHERE p.track_id=? AND p.seq<=? AND p.seq<? ORDER BY p.seq DESC LIMIT ?`).bind(id,Number(version),page.position?.after[0]??Number.MAX_SAFE_INTEGER,limit+1).all();
    return page.render(results.map(({seq,...item})=>({key:[seq],item})),limit,version,(items,next_cursor)=>({view,forward_test_id:id,items,next_cursor}));
  }
  const frozen=JSON.parse(track.frozen_json);
  return {view,forward_test_id:id,kind:"strategy_backtest",state:track.state,registered_at:track.registered_at,first_session:track.first_session,
    data_source_ref:track.data_source_ref,plan_ref:track.plan_ref,decision_through:track.decision_through,data_through:track.data_through,
    result_ref:track.result_ref,signals:frozen.signals,evidence_policy:frozen.evidence_policy,initial_state:frozen.initial_state,
    last_advance:JSON.parse(track.last_advance),blocked_reason:JSON.parse(track.blocked_reason),stop_cutoff:track.stop_cutoff,
    ...(include_plan && {plan:frozen.plan,resolved_signals:frozen.resolved_signals})};
}

export async function listForward(env,actor,raw){
  requireScopes(actor,["tracking:read"]);
  const {filters={},select=["kind","registered_at","first_session","decision_through","result_ref"],limit=20,cursor}=validateInput("list_forward_tests",raw);
  const query={...filters,ids:filters.ids?.toSorted(),states:filters.states?.toSorted(),select:select.toSorted()};
  const {page,owner,version,after}=await listSnapshot(env,actor,"forward",query,cursor);
  const parts=["f.deleted_at IS NULL","NOT EXISTS(SELECT 1 FROM recovery_compute_holds h WHERE h.resource_id=f.id)","h.researcher_id=?","h.resource='forward'","h.seq<=?","(h.next_seq IS NULL OR h.next_seq>?)","json_extract(h.fields,'$.deleted')=0"];
  const args=[owner,Number(version),Number(version)];
  for(const [column,values] of [["f.id",query.ids],["json_extract(h.fields,'$.state')",query.states]]){
    if(values){parts.push(column+" IN (SELECT value FROM json_each(?))");args.push(JSON.stringify(values));}
  }
  if(query.data_source_ref){parts.push("f.data_source_ref=?");args.push(query.data_source_ref);}
  if(after){parts.push("(f.registered_at,f.id)<(?,?)");args.push(...after);}
  const {results}=await env.DB.prepare(`SELECT f.id,f.registered_at,f.first_session,f.plan_ref,f.data_source_ref,h.fields FROM forward_tests f
    JOIN research_list_revisions h ON h.id=f.id AND f.researcher_id=h.researcher_id WHERE `+parts.join(" AND ")+" ORDER BY f.registered_at DESC,f.id DESC LIMIT ?").bind(...args,limit+1).all();
  return page.render(results.map(({fields,...row})=>{
    const values={...row,...JSON.parse(fields),kind:"strategy_backtest"};
    return {key:[row.registered_at,row.id],item:{forward_test_id:row.id,state:values.state,...Object.fromEntries(select.map(k=>[k,values[k]]))}};
  }),limit,version,pageResult);
}
