import {ResearchError} from "./errors.mjs";
import {contentHash} from "./experiment-intent.mjs";

export const restoreControl="maintenance/active.json";
export const unresolved=()=>new ResearchError("TEMPORARILY_UNAVAILABLE","The original research request is awaiting reconciliation");
export async function requireOpen(env){
  const control=await env.RECOVERY.get(restoreControl);
  if(control && (await control.json()).phase!=="open")throw new ResearchError("TEMPORARILY_UNAVAILABLE","Storage reconciliation is in progress");
}
export async function saveOnce(bucket,key,value){
  const body=JSON.stringify(value);
  if(await bucket.put(key,body,{onlyIf:{etagDoesNotMatch:"*"}}))return value;
  const stored=await bucket.get(key);
  if(!stored)throw unresolved();
  return stored.json();
}

export async function restoredReceipt(db,actor,owner,operation,id,hash){
  const row=await db.prepare("SELECT request_hash,scopes,receipt FROM restored_requests WHERE researcher_id=? AND operation=? AND request_id=?")
    .bind(owner,operation,id).first();
  if(!row){
    const names={"forward.start":"start_forward_test","forward.refresh":"refresh_forward_test","forward.stop":"stop_forward_test"};
    const unknown=await db.prepare("SELECT 1 FROM restored_chat_inputs WHERE researcher_id=? AND operation=? AND request_id=? AND response IS NULL LIMIT 1")
      .bind(owner,names[operation]??operation,id).first();
    if(unknown)throw unresolved();
    return null;
  }
  if(row.request_hash!==hash)throw new ResearchError("IDEMPOTENCY_CONFLICT","This key belongs to a different research request","/request_id");
  for(const scope of JSON.parse(row.scopes)){
    if(!actor.owner && !actor.scopes.has(scope))throw new ResearchError("FORBIDDEN","Operation requires "+scope);
  }
  if(!row.receipt)throw unresolved();
  return {...JSON.parse(row.receipt),replayed:true};
}

export async function witnessDeletion(env,owner,kind,id,write){
  const fact={type:"deleted",owner,kind,id};
  const key="facts/deleted/"+await contentHash([owner,kind,id]);
  const receipt=await write();
  // The success response follows the independent tombstone. Both steps can be safely retried.
  await saveOnce(env.RECOVERY,key,fact);
  return receipt;
}

export async function chatWriteIdentity(workspace,api,input,name,args,context){
  const env=workspace.env,owner=await workspace.state.storage.get("researcher");
  const inputId=input.input_id,conversation=api.conversationId,call=api.callId;
  if(!owner || !inputId)throw unresolved();
  const hash=await contentHash(args),db=env.DB;
  const restored=await db.prepare(`SELECT * FROM restored_chat_inputs WHERE researcher_id=? AND conversation_id=? AND input_id=?
    ORDER BY (call_id=?) DESC LIMIT 1`).bind(owner,String(conversation),inputId,call).first();
  if(restored){
    if(restored.call_id!==call || restored.operation!==name || hash!==restored.arguments_hash || !restored.response)throw unresolved();
    return {requestId:restored.request_id,response:JSON.parse(restored.response)};
  }
  const key="facts/chat/"+await contentHash([owner,conversation,inputId,call]);
  const requestId=await api.memo("request_id",crypto.randomUUID(),context);
  const record=await saveOnce(env.RECOVERY,key,{type:"chat",owner,conversation,input:inputId,call,op:name,hash,request_id:requestId});
  if(record.op!==name || record.hash!==hash)throw unresolved();
  return {requestId:record.request_id,key,record};
}
export async function finishChatWrite(env,identity,result){
  if(!identity.key || result.isError && result.structuredContent?.error?.retryable)return;
  await saveOnce(env.RECOVERY,identity.key+".receipt",{...identity.record,response:result});
}

export async function previousEvent(env,event){
  const key="facts/events/"+await contentHash([event.researcher_id,event.event_id]);
  const saved=await env.RECOVERY.get(key);
  if(!saved)return {key,receipt:null};
  const previous=await saved.json();
  for(const field of ["event_id","event_type","researcher_id","request_id","experiment_id","batch_id","state","result_ref"])
    if((event[field]??null)!==(previous.event[field]??null))throw unresolved();
  return {key,receipt:previous.receipt};
}

export async function maintenanceObject(env,owner,action,payload){
  const stub=env.WORKSPACES.get(env.WORKSPACES.idFromName(owner));
  const res=await stub.fetch(new Request("https://workspace.internal/maintenance/"+action,{method:"POST",
    headers:{"x-workspace-researcher":owner},body:JSON.stringify(payload)}));
  if(!res.ok)throw Error("Could not reconcile a personal workspace");
  return res.status===204?null:res.json();
}
