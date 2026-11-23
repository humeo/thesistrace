import {BACKGROUND_CONTEXT as context} from "@earendil-works/chord/context";
import {defineDocFamily,InboxDoc} from "@earendil-works/pi-durable";
import {saveOnce} from "./recovery-records.mjs";
import {contentHash} from "./experiment-intent.mjs";
import {originDoc,pendingExperiments} from "./chat-research.mjs";
import {checkpointWhen} from "./pi-documents.mjs";

const writes=new Set(["run_experiment","submit_research_batch","cancel_experiment","cancel_research_batch","start_forward_test","refresh_forward_test","stop_forward_test"]);
const reconstructed=defineDocFamily({kind:"research.recovered-completion",version:1,scope:"session",family:true,checkpointWhen,initial:()=>({added:false})});

async function toolFact(workspace,owner,task){
  if(task.input.kind!=="model")return null;
  const storage=workspace.piStorage,conversation=task.conversationId;
  const assistant=(await storage.entry(task.input.assistant,context))?.entry;
  const call=assistant?.model?.[0]?.content?.find(part=>part.type==="toolCall" && part.id===task.input.callId);
  if(!writes.has(call?.name))return null;
  const entryId=task.state.outcome?.result?.entryId;
  const message=entryId && (await storage.entry(entryId,context))?.entry?.model?.[0];
  let body;
  if(message?.role==="toolResult" && message.toolCallId===call.id && !message.isError){
    try{body=JSON.parse(message.content.find(part=>part.type==="text")?.text);}catch{/* May have stopped before producing an SDK receipt. */}
  }
  const requestId=task.memos?.request_id??body?.request_id;
  const origin=requestId && await workspace.harness.snapshot(originDoc,requestId,context);
  let input=origin?.message_id && (await storage.entry(origin.message_id,context))?.entry;
  if(!input){
    // Tracking calls have no completion subscription. The last placed input is the one Pi attached to this tool round.
    let cursor;
    do{
      const page=await storage.scanEntries({conversationId:conversation,maxEntryId:assistant.id},32,cursor,context);
      input=page.items.find(entry=>["research.input","research.finished"].includes(entry.kind));cursor=page.next;
    }while(!input && cursor);
  }
  const inputId=input?.data?.request_id??input?.data?.event_id;
  if(!inputId)throw Error("Stored Pi tool is missing its originating input");
  const key="facts/chat/"+await contentHash([owner,conversation,inputId,call.id]);
  const saved=await workspace.env.RECOVERY.get(key);
  if(saved)return null; // Its independent runtime intent will be replayed by verify_facts.
  const fact={type:"chat",owner,conversation,input:inputId,call:call.id,op:call.name,hash:await contentHash(call.arguments),
    request_id:requestId??"unconfirmed-"+await contentHash([owner,conversation,inputId,call.id])};
  if(body?.request_id && call.name!=="cancel_experiment")fact.response={isError:false,structuredContent:body,content:[{type:"text",text:JSON.stringify(body)}]};
  return saveOnce(workspace.env.RECOVERY,key,fact);
}

// Called by the bound maintenance coordinator while application writes are paused.
export async function capturePiPage(workspace,owner,cursor){
  const page=await workspace.piStorage.scanTasks({kind:"pi.tool"},4,cursor??undefined,context);
  const facts=[];
  for(const task of page.items){
    const fact=await toolFact(workspace,owner,task);
    if(fact)facts.push(fact);
  }
  return {facts,cursor:page.next??null};
}

export async function captureOrigin(workspace,requestId){
  const origin=await workspace.harness.snapshot(originDoc,requestId,context);
  if(!origin?.message_id)return null;
  const input=(await workspace.piStorage.entry(origin.message_id,context))?.entry;
  const id=input?.data?.request_id??input?.data?.event_id;
  return id?{conversation:origin.conversation_id,input:id}:null;
}
export async function eventProof(workspace,event){
  const origin=await workspace.harness.snapshot(originDoc,event.request_id,context);
  if(!origin)return null;
  const submission=await workspace.piStorage.submissionByRequest(origin.conversation_id,event.event_id,context);
  if(!submission)return null;
  const entry=submission.entry && (await workspace.piStorage.entry(submission.entry,context))?.entry;
  const queued=submission.status==="queued" && (await workspace.harness.snapshot(InboxDoc,origin.conversation_id,context))?.items.find(i=>i.id===submission.id);
  return {type:"event",owner:event.researcher_id,event,origin,submission_state:submission.status,record:entry?.data??queued?.entry?.data??null,
    receipt:{event_id:event.event_id,submission_id:submission.id}};
}

export async function repairCompletion(workspace,fact){
  const {event,origin,record}=fact;
  if(!origin || !record)return "held";
  const chat=await workspace.harness.conversation(origin.conversation_id,context);
  if(!chat)return "held";
  const current=await workspace.piStorage.submissionByRequest(chat.id,event.event_id,context);
  const pending=["queued","placed"].includes(fact.submission_state);
  if(pending && !current){
    await chat.commit(async tx=>Object.assign(await tx.doc(originDoc,event.request_id,origin),origin),context);
    return "redeliver";
  }
  if(!pending && current?.status==="placed")return "hold_workspace";
  if(!pending && current?.status==="queued")await (await workspace.harness.submission(current.id,context)).abort(context);
  const present=current?.entry || (pending && current?.status==="queued");
  await chat.commit(async tx=>{
    const marker=await tx.doc(reconstructed,event.event_id,null);
    if(marker.added)return;
    if(!present)await tx.appendEntry(chat.id,{kind:"research.finished",data:record,
      model:[{role:"user",content:JSON.stringify({type:event.event_type,...record}),timestamp:Date.parse(fact.captured_at) || Date.now()}]});
    const request=await tx.doc(originDoc,event.request_id,origin);
    Object.assign(request,origin,{finished:true,result_ref:event.result_ref,final_state:event.state});
    const pending=await tx.doc(pendingExperiments,chat.id);
    pending.ids=pending.ids.filter(id=>id!==event.request_id);
    if(event.experiment_id)await workspace.conversations.recordExperiment(tx,origin.project_id,{experiment_id:event.experiment_id,result_ref:event.result_ref});
    marker.added=true;
  },context);
  return "delivered";
}
