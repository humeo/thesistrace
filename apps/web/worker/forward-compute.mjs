import Decimal from "decimal.js";
import {sha256} from "./sha256.mjs";
import {contentHash} from "./experiment-intent.mjs";
import {currentInterval} from "./forward-inputs.mjs";
import {ResearchError} from "./errors.mjs";
import {verifyOutput,missingFile} from "./attempt-output.mjs";

const leaseSeconds=120;
const conflict=()=>new ResearchError("STATE_CONFLICT","This node does not hold the current tracking lease");
const stamp="strftime('%Y-%m-%dT%H:%M:%fZ','now')";
const active="f.state='active' AND f.deleted_at IS NULL AND f.result_ref IS a.predecessor_ref AND NOT EXISTS(SELECT 1 FROM recovery_compute_holds h WHERE h.resource_id=f.id)";
const live="a.id=? AND a.lease_id=? AND a.lease_node=? AND a.lease_expires>unixepoch() AND a.state='running' AND "+active;
const joined=" FROM forward_advances a JOIN forward_tests f ON f.id=a.track_id ";
const leaseArgs=c=>[c.req.param("advance"),c.req.param("lease"),c.get("node")];
const prefixFor=(id,lease)=>"tracking-attempts/"+id+"/"+lease+"/";
const progress=(state,target)=>JSON.stringify({state,target,updated_at:new Date().toISOString()});

export async function finishStopping(db,advance,lease,node){
  const match=advance?"a.id=? AND a.lease_id=? AND a.lease_node=?":"a.lease_expires<=unixepoch()";
  const args=advance?[advance,lease,node]:[];
  await db.batch([
    db.prepare(`UPDATE forward_advances SET state='cancelled' WHERE id IN (SELECT a.id`+joined+
      "WHERE f.state='stopping' AND a.state='running' AND "+match+")").bind(...args),
    db.prepare(`UPDATE forward_tests SET state='stopped',revision=revision+1,last_advance=json_set(last_advance,'$.state','cancelled','$.updated_at',`+
      stamp+") WHERE state='stopping' AND NOT EXISTS (SELECT 1 FROM forward_advances WHERE track_id=forward_tests.id AND state='running')"),
  ]);
}

export async function claimForward(c){
  const db=c.env.DB,node=c.get("node"),lease=crypto.randomUUID();
  await finishStopping(db);
  const available=active+" AND (a.state='queued' OR (a.state='running' AND a.lease_expires<=unixepoch()))";
  const same="id IN (SELECT a.id"+joined+"WHERE a.id=? AND a.lease_id IS ? AND a.target_json=? AND "+available+")";
  let row;
  while(!row){
    const candidate=await db.prepare("SELECT a.*,f.researcher_id,f.result_ref,f.decision_through,f.first_session"+
      joined+"WHERE "+available+" ORDER BY a.created_at,a.id LIMIT 1").first();
    if(!candidate)return c.body(null,204);
    const frozen=JSON.parse(candidate.frozen_json),requested=JSON.parse(candidate.target_json);
    const {target,reason,generation_sha256}=await currentInterval(c.env,candidate,frozen,new Date(),requested);
    const args=[candidate.id,candidate.lease_id,candidate.target_json];
    if(!target){
      await db.batch([
        db.prepare("UPDATE forward_advances SET state='cancelled' WHERE "+same).bind(...args),
        db.prepare("UPDATE forward_tests SET state='blocked',revision=revision+1,blocked_reason=?,last_advance=? WHERE id=? AND changes()=1")
          .bind(JSON.stringify(reason),progress("blocked",requested),candidate.track_id),
      ]);
      continue;
    }
    frozen.run.data_ref=target.data_ref;
    frozen.generation_sha256=generation_sha256;
    const [claim]=await db.batch([
      db.prepare("UPDATE forward_advances SET state='running',lease_node=?,lease_id=?,lease_expires=unixepoch()+?,target_json=?,frozen_json=?,after_target_gap=? WHERE "+same+" RETURNING *")
        .bind(node,lease,leaseSeconds,JSON.stringify(target),JSON.stringify(frozen),JSON.stringify(reason),...args),
      db.prepare("UPDATE forward_tests SET revision=revision+1,last_advance=? WHERE id=? AND changes()=1")
        .bind(progress("running",target),candidate.track_id),
    ]);
    row=claim.results[0];
  }
  const checkpoint=row.predecessor_ref && await db.prepare(`SELECT checkpoint_key AS key,checkpoint_etag AS etag,result_ref
    FROM forward_publications WHERE track_id=? AND result_ref=?`).bind(row.track_id,row.predecessor_ref).first();
  if(row.predecessor_ref && !checkpoint)throw missingFile("Preceding account is unavailable");
  return c.json({forward_test_id:row.track_id,advance_id:row.id,lease_id:lease,lease_expires:row.lease_expires,
    publish_prefix:prefixFor(row.id,lease),frozen:JSON.parse(row.frozen_json),...(checkpoint && {checkpoint})});
}

async function rejected(c){
  await finishStopping(c.env.DB,...leaseArgs(c));
  throw conflict();
}

async function publish(c){
  const db=c.env.DB,args=leaseArgs(c),[id,lease,node]=args,ref="result_"+lease;
  const previous=()=>db.prepare(`SELECT p.result_ref FROM forward_publications p JOIN forward_advances a ON p.track_id=a.track_id
    WHERE a.id=? AND a.lease_id=? AND a.lease_node=? AND a.state='succeeded' AND p.result_ref=?`).bind(...args,ref).first();
  const row=await db.prepare(`SELECT f.id AS track,f.plan_ref,f.first_session,a.target_json,a.after_target_gap,
    'strategy_backtest' AS kind,json_extract(a.frozen_json,'$.run.data_ref') AS data_ref,
    json_extract(a.frozen_json,'$.generation_sha256') AS generation_sha256,
    json_extract(a.frozen_json,'$.evidence_policy.tables') AS required_tables`+joined+"WHERE "+live).bind(...args).first();
  if(!row)return await previous()?c.json({result_ref:ref}):rejected(c);
  const target=JSON.parse(row.target_json),gap=JSON.parse(row.after_target_gap),prefix=prefixFor(id,lease);
  const {manifest,key,table_files,checkpoint,account}=await verifyOutput(c.env.REPORTS,row,"forward_test",row.track,ref,prefix);
  if(checkpoint?.key!==prefix+"checkpoint.json" || !checkpoint.etag)throw missingFile("Missing tracking checkpoint");
  const object=await c.env.REPORTS.get(checkpoint.key,{onlyIf:{etagMatches:checkpoint.etag}});
  const bytes=object?.etag===checkpoint.etag && object.size===checkpoint.bytes && typeof object.arrayBuffer==="function" && await object.arrayBuffer();
  if(!bytes || await sha256(bytes)!==checkpoint.sha256)throw missingFile("Tracking checkpoint content differs");
  const snapshot=JSON.parse(new TextDecoder().decode(bytes)),state=snapshot?.continuation?.strategy_state;
  const close=state?.daily?.at(-1),decimal=value=>typeof value==="string" && /^-?\d+(\.\d+)?(e[+-]?\d+)?$/i.test(value) && new Decimal(value).isFinite();
  if(snapshot.forward_test_id!==row.track || snapshot.result_ref!==ref || snapshot.through_session!==target.through_session ||
    !row.generation_sha256 || snapshot.generation_sha256!==row.generation_sha256 ||
    account.generation_sha256!==row.generation_sha256 ||
    !decimal(snapshot.closing_performance?.peak) || !decimal(snapshot.closing_performance?.drawdown) || !decimal(snapshot.closing_nav) ||
    state?.daily?.length!==1 || close.session!==target.through_session || close.net_nav!==snapshot.closing_nav ||
    !decimal(close.net_cash) || new Decimal(close.net_cash).toFixed(2,Decimal.ROUND_HALF_EVEN)!==account.account.cash ||
    !snapshot.position_basis || await contentHash(snapshot.position_basis)!==await contentHash(account.position_basis) ||
    !Array.isArray(state.positions) || await contentHash(state.positions)!==await contentHash(account.positions) ||
    !state.decision_state || !Object.hasOwn(state,"pending_target") || !snapshot.return_baseline || !snapshot.benchmark_baseline ||
    await contentHash(snapshot.return_baseline)!==await contentHash(manifest.return_baseline) ||
    await contentHash(snapshot.benchmark_baseline)!==await contentHash(manifest.benchmark_baseline) ||
    manifest.last_valued_at?.slice(0,10)!==target.through_session)throw missingFile("Checkpoint differs from its closing account");
  const published="EXISTS (SELECT 1 FROM forward_publications WHERE result_ref=?)";
  const [insert]=await db.batch([
    db.prepare(`INSERT INTO published_results(result_ref,researcher_id,owner_kind,owner_id,name,published_at,manifest_key)
      SELECT ?,f.researcher_id,'forward_test',f.id,'',`+stamp+",?"+joined+"WHERE "+live).bind(ref,key,...args),
    db.prepare(`INSERT INTO forward_publications(track_id,result_ref,from_session,decision_through,checkpoint_key,checkpoint_etag)
      SELECT ?,?,?,?,?,? WHERE changes()=1`)
      .bind(row.track,ref,target.from_session,target.through_session,checkpoint.key,checkpoint.etag),
    ...manifest.tables.filter(t=>t.kind==="evidence").map(t=>db.prepare(`INSERT INTO report_evidence(evidence_ref,result_ref,table_name,availability,expires_at,object_key)
      SELECT ?,r.result_ref,?,?,strftime('%Y-%m-%dT%H:%M:%fZ',r.published_at,'+7 days'),? FROM published_results r
      WHERE r.result_ref=? AND EXISTS(SELECT 1 FROM forward_advances WHERE id=? AND lease_id=? AND state='running')`)
      .bind(t.evidence_ref,t.name,t.availability,table_files[t.name],ref,id,lease)),
    db.prepare("UPDATE forward_tests SET state=?,result_ref=?,decision_through=?,blocked_reason=?,last_advance=?,revision=revision+1 WHERE id=? AND "+published+
      " AND EXISTS(SELECT 1 FROM forward_advances WHERE id=? AND lease_id=? AND state='running')")
      .bind(gap?"blocked":"active",ref,target.through_session,gap?JSON.stringify(gap):null,progress("succeeded",target),row.track,ref,id,lease),
    db.prepare("UPDATE forward_advances SET state='succeeded' WHERE id=? AND lease_id=? AND state='running' AND "+published).bind(id,lease,ref),
  ]);
  if(!insert.meta.changes && !await previous())return rejected(c);
  return c.json({result_ref:ref});
}

export function mountForwardCompute(app,failureMessages){
  const base="/internal/compute/forward/:advance/leases/:lease";
  app.post(base+"/renew",async c=>{
    const row=await c.env.DB.prepare("UPDATE forward_advances SET lease_expires=unixepoch()+? WHERE id IN (SELECT a.id"+joined+"WHERE "+live+") RETURNING lease_expires")
      .bind(leaseSeconds,...leaseArgs(c)).first();
    return row?c.json(row):rejected(c);
  });
  app.post(base+"/publish",publish);
  app.post(base+"/fail",async c=>{
    const body=await c.req.json().catch(()=>null),message=failureMessages.get(body?.reason);
    if(!message || Object.keys(body).length!==1)throw new ResearchError("INVALID_INPUT","Expected a calculation failure reason");
    const db=c.env.DB,args=leaseArgs(c);
    const [update]=await db.batch([
      db.prepare("UPDATE forward_advances SET state='blocked' WHERE id IN (SELECT a.id"+joined+"WHERE "+live+")").bind(...args),
      db.prepare(`UPDATE forward_tests SET state='blocked',revision=revision+1,blocked_reason=?,
        last_advance=json_set(last_advance,'$.state','blocked','$.updated_at',`+stamp+") WHERE state='active' AND id=(SELECT track_id FROM forward_advances WHERE id=? AND lease_id=? AND lease_node=? AND state='blocked')")
        .bind(JSON.stringify({code:"EXECUTION_FAILED",message,retryable:true}),...args),
    ]);
    return update.meta.changes?c.body(null,204):rejected(c);
  });
}
