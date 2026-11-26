import {maintenanceObject,saveOnce} from "./recovery-records.mjs";
import {contentHash} from "./experiment-intent.mjs";
import {sha256} from "./sha256.mjs";

// The operator pauses mutations before capturing these primary-key ordered pages.
// Each entry contains the identity and proof needed to reconcile it, without copying table rows or model text.
export const sources=[
  ["owners","SELECT id,workos_subject FROM researchers ORDER BY id"],
  ["folders","SELECT researcher_id,id FROM research_folders WHERE kind='regular' ORDER BY researcher_id,id"],
  ["experiments",`SELECT e.experiment_id,e.researcher_id,e.request_id,e.request_hash,e.state,e.result_ref,e.deleted_at,e.plan_ref,
    json_extract(e.frozen_json,'$.signals') signals,json_extract(e.frozen_json,'$.evidence_policy') policy,
    json_extract(e.frozen_json,'$.source_scopes') scopes,
    EXISTS(SELECT 1 FROM batch_members b WHERE b.experiment_id=e.experiment_id) member FROM experiments e ORDER BY e.experiment_id`],
  ["batches","SELECT batch_id,researcher_id,request_id,request_hash,source_scopes FROM research_batches ORDER BY batch_id"],
  ["forward","SELECT id,researcher_id,state,result_ref,deleted_at FROM forward_tests ORDER BY id"],
  ["commands",`SELECT c.*,f.source_scopes FROM forward_commands c JOIN forward_tests f ON c.track_id=f.id
    ORDER BY c.researcher_id,c.operation,c.request_id`],
  ["recovered","SELECT * FROM restored_requests ORDER BY researcher_id,operation,request_id"],
  ["cancelExperiment","SELECT * FROM experiment_cancellations ORDER BY researcher_id,request_id"],
  ["cancelBatch","SELECT * FROM batch_cancellations ORDER BY researcher_id,request_id"],
  ["priorOrigins","SELECT * FROM recovery_request_origins ORDER BY researcher_id,conversation_id,input_id,operation,request_id"],
  ["heldEvents","SELECT event_id FROM recovery_event_holds ORDER BY event_id"],
  ["heldStates","SELECT * FROM recovery_compute_holds ORDER BY resource_id"],
  ["organization","SELECT * FROM organization_receipts ORDER BY researcher_id,operation,request_id"],
  ["events","SELECT event_id,event_type,researcher_id,request_id,experiment_id,batch_id,state,result_ref,delivered_at FROM research_events ORDER BY event_id"],
  ["reports","SELECT r.* FROM published_results r ORDER BY r.result_ref"],
];
export async function capturePage(env,index,offset){
  const [type,query]=sources[index],db=env.DB;
  const {results}=await db.prepare(query+" LIMIT 8 OFFSET ?").bind(offset).all();
  const facts=[];
  const command=(row,op,scopes,receipt)=>({type:"request",owner:row.researcher_id,op,request_id:row.request_id,
    hash:row.request_hash,scopes,receipt});
  for(const row of results){
    if(type==="folders")facts.push({type:"folder",owner:row.researcher_id,id:row.id});
    if(type==="owners")facts.push({type:"owner",...row});
    if(type==="experiments"){
      if(!row.member)facts.push(command(row,"run_experiment",JSON.parse(row.scopes)??[],{experiment_id:row.experiment_id,plan_ref:row.plan_ref,
        state:"queued",request_id:row.request_id,signals:JSON.parse(row.signals),evidence_policy:JSON.parse(row.policy),poll_after_ms:1000,replayed:false}));
      facts.push({type:"state",kind:"experiment",owner:row.researcher_id,id:row.experiment_id,state:row.state,result_ref:row.result_ref});
      if(row.deleted_at)facts.push({type:"deleted",kind:"experiment",owner:row.researcher_id,id:row.experiment_id});
    }
    if(type==="batches"){
      const members=await db.prepare("SELECT item_key,experiment_id FROM batch_member_outcomes WHERE batch_id=? ORDER BY ordinal").bind(row.batch_id).all();
      facts.push(command(row,"submit_research_batch",JSON.parse(row.source_scopes),{batch_id:row.batch_id,request_id:row.request_id,
        state:"queued",items:members.results,poll_after_ms:1000,replayed:false}));
    }
    if(type==="commands")facts.push(command(row,"forward."+row.operation,row.operation==="start"?JSON.parse(row.source_scopes):[],JSON.parse(row.receipt)));
    if(type==="forward"){
      facts.push({type:"state",kind:"forward_test",owner:row.researcher_id,id:row.id,state:row.state,result_ref:row.result_ref});
      if(row.deleted_at)facts.push({type:"deleted",kind:"forward_test",owner:row.researcher_id,id:row.id});
    }
    if(type==="priorOrigins")facts.push({type:"origin",owner:row.researcher_id,op:row.operation,request_id:row.request_id,input:row.input_id,conversation:row.conversation_id});
    if(type==="heldEvents")facts.push({type:"uncertain_event",id:row.event_id});
    if(type==="heldStates")facts.push({type:"hold",id:row.resource_id,reason:row.reason});
    if(type==="recovered")facts.push(command(row,row.operation,JSON.parse(row.scopes),JSON.parse(row.receipt)));
    if(type==="cancelExperiment" || type==="cancelBatch"){
      const batch=type==="cancelBatch",field=batch?"batch_id":"experiment_id";
      facts.push(command({...row,request_hash:await contentHash(row[field])},batch?"cancel_research_batch":"cancel_experiment",[],
        {[field]:row[field],request_id:row.request_id,state:row.state,replayed:false}));
    }
    if(type==="organization")facts.push(command(row,row.operation,[],JSON.parse(row.receipt_json)));
    if(type==="events"){
      const {delivered_at,...event}=row;
      const hash=await contentHash([row.researcher_id,event.event_id]),settledKey="proof/events/"+hash;
      const settled=await env.RECOVERY.get(settledKey);
      let proof=settled?await settled.json():await maintenanceObject(env,row.researcher_id,"event",{event});
      if(proof && !settled && ["done","unanswered"].includes(proof.submission_state)){
        proof=await saveOnce(env.RECOVERY,settledKey,proof);
      }
      if(proof){
        const key="facts/events/"+await contentHash([row.researcher_id,event.event_id]);
        await saveOnce(env.RECOVERY,key,proof);facts.push(proof);
      }else if(delivered_at){
        const key="facts/events/"+await contentHash([row.researcher_id,event.event_id]);
        const original=await env.RECOVERY.get(key);
        if(!original)throw Error("A delivered completion is missing its personal workspace receipt");
        facts.push(await original.json());
      }else if(await env.RECOVERY.head("intents/events/"+await contentHash([row.researcher_id,event.event_id]))){
        facts.push({type:"uncertain_event",id:event.event_id});
      }
    }
    if(type==="reports"){
      const object=await env.REPORTS.get(row.manifest_key);
      const evidence=await db.prepare("SELECT evidence_ref,table_name,availability,expires_at,object_key FROM report_evidence WHERE result_ref=? ORDER BY evidence_ref")
        .bind(row.result_ref).all();
      const proof={type:"report",index:row,digest:object?await sha256(await object.arrayBuffer()):null,evidence:evidence.results};
      const key="proof/reports/"+await contentHash([row.researcher_id,row.result_ref]);
      const prior=await env.RECOVERY.get(key);
      const original=prior?await prior.json():proof.digest?await saveOnce(env.RECOVERY,key,proof):proof;
      const current=new Map(evidence.results.map(e=>[e.evidence_ref,e]));
      facts.push({...original,evidence:original.evidence.map(e=>row.owner_kind==="forward_test" && e.table_name==="execution_events" && current.has(e.evidence_ref)
        ?{...e,expires_at:current.get(e.evidence_ref).expires_at}:e)});
    }
  }
  for(const fact of [...facts]){
    if(fact.type!=="request" || !["run_experiment","submit_research_batch","cancel_experiment","cancel_research_batch"].includes(fact.op))continue;
    const origin=await maintenanceObject(env,fact.owner,"origin",{request_id:fact.request_id});
    if(origin)facts.push({type:"origin",owner:fact.owner,op:fact.op,request_id:fact.request_id,...origin});
  }
  return {facts,count:results.length};
}
