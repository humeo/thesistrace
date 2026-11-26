import {presentFindings} from "./present-findings.mjs";
import {requireOpen,chatWriteIdentity,finishChatWrite,previousEvent,saveOnce} from "./recovery-records.mjs";
import {checkpointWhen} from "./pi-documents.mjs";
import { defineDoc, defineDocFamily } from "@earendil-works/pi-durable";
import { researchToolDescriptor } from "./research-mcp.mjs";
import { ResearchError } from "./errors.mjs";
import {activeSessionActor,originatingInput} from "./chat-authorization.mjs";
import {askUserTool,reviewOperation} from "./user-questions.mjs";

export const originDoc = defineDocFamily({kind:"research.request-origin",version:1,checkpointWhen,scope:"session",family:true,
  initial:origin=>({...origin,receipt:null,finished:false})});
export const pendingExperiments = defineDoc({kind:"research.pending",version:1,checkpointWhen,scope:"conversation",initial:()=>({ids:[]})});

function modelInput(name) {
  const descriptor = researchToolDescriptor(name);
  const schema = descriptor.inputSchema;
  const root = schema.$ref ? schema.$defs[schema.$ref.slice("#/$defs/".length)] : schema;
  if (!root.properties?.request_id) return {name,description:descriptor.description,parameters:{...schema,...root}};
  const {request_id,...properties} = root.properties;
  properties.review_before_execution={type:"boolean",description:"Set true when the researcher asks to review this specific operation before it runs."};
  return {name,description:descriptor.description,parameters:{...root,properties,
    required:root.required.filter(key=>key!=="request_id"),$defs:schema.$defs}};
}

const submits=new Set(["run_experiment","submit_research_batch"]);
const trackingWrites=new Set(["start_forward_test","refresh_forward_test","stop_forward_test"]);
const cancels=new Set(["cancel_experiment","cancel_research_batch"]);

export function chatResearch(workspace) {
  const tools = ["lookup_catalog","validate_plan","run_experiment","get_experiment","list_experiments",
    "list_research_folders","cancel_experiment","read_result","read_evidence",
    "submit_research_batch","get_research_batch","list_research_batches","cancel_research_batch",
    "start_forward_test","refresh_forward_test","stop_forward_test","get_forward_test","list_forward_tests"].map(name=>({
    ...modelInput(name),replay:"safe",
    async execute(inputArgs,api,context) {
      const {review_before_execution,...args}=inputArgs;
      let input,actor;
      try{
        await requireOpen(workspace.env);
        input=await originatingInput(workspace,api,context);
        actor=await activeSessionActor(workspace,input.session_id);
      }catch(error){
        if(!(error instanceof ResearchError))throw error;
        return {output:[{type:"text",text:JSON.stringify(error.body)}],isError:true};
      }
      const write = submits.has(name) || cancels.has(name);
      if(review_before_execution && (write || trackingWrites.has(name))){
        const pending=await reviewOperation(name,args,api,context);
        if(pending)return pending;
      }
      let identity;
      try{if(write || trackingWrites.has(name))identity=await chatWriteIdentity(workspace,api,input,name,args,context);}
      catch(error){
        if(!(error instanceof ResearchError))throw error;
        return {output:[{type:"text",text:JSON.stringify(error.body)}],isError:true};
      }
      const requestId=identity?.requestId;
      const {message_id,project_id,session_id,live}=input;
      if (write) {
        await api.commit(async tx=>{
          await tx.doc(originDoc,requestId,{conversation_id:api.conversationId,project_id,message_id,session_id});
        },context);
      }
      const result = identity?.response??await workspace.callResearch(actor,name,
        requestId ? {...args,request_id:requestId} : args);
      if(identity)await finishChatWrite(workspace.env,identity,result);
      if (!result.isError && write) {
        const receipt=result.structuredContent;
        const cancelling=cancels.has(name);
        const card=receipt.batch_id?{batch_id:receipt.batch_id,state:receipt.state}:cancelling?result._meta.current:
          {experiment_id:receipt.experiment_id,state:receipt.state,result_ref:null};
        if(name==="cancel_experiment")result.content.push({type:"text",text:JSON.stringify({current_experiment:card})});
        await api.commit(async tx=>{
          const origin=await tx.doc(originDoc,requestId,{});
          if(origin.receipt)return;
          origin.receipt=receipt;
          if(cancelling){
            if(card)await tx.appendEntry(api.conversationId,{kind:"research.control",data:card});
            return;
          }
          if(!origin.finished)(await tx.doc(pendingExperiments,api.conversationId)).ids.push(requestId);
          for(const member of (receipt.items??[card]))
            await workspace.conversations.recordExperiment(tx,origin.project_id,{experiment_id:member.experiment_id,result_ref:null});
          await tx.appendEntry(api.conversationId,{kind:"research.receipt",data:{...card,request_id:requestId}});
        },context);
      }
      // Pi ends a tool round when every slot agrees. Reads alone still need a model answer.
      const terminate = submits.has(name) ? !result.isError : live.tools?.some(slot=>submits.has(slot.name));
      return {output:result.content,isError:result.isError===true,...(terminate && {control:{terminate:true}})};
    },
  }));
  return {name:"thesistrace-research",tools:[...tools,askUserTool(workspace),presentFindings(workspace)]};
}

export async function receiveCompletion(workspace,event,context) {
  await requireOpen(workspace.env);
  const acknowledged=await previousEvent(workspace.env,event);
  const decision=acknowledged.receipt && await workspace.env.DB.prepare("SELECT action FROM recovery_event_decisions WHERE event_id=?").bind(event.event_id).first("action");
  if(["held","hold_workspace"].includes(decision))throw new ResearchError("TEMPORARILY_UNAVAILABLE","The completion destination is awaiting reconciliation");
  if(acknowledged.receipt && decision!=="redeliver")return acknowledged.receipt;
  const origin = await workspace.harness.snapshot(originDoc,event.request_id,context);
  const batch=event.event_type==="batch.finished";
  const target=batch?"batch_id":"experiment_id";
  if (!origin || !event[target] || (origin.receipt && origin.receipt[target]!==event[target])) {
    throw new ResearchError("NOT_FOUND","The originating research request was not found");
  }
  if (!await workspace.conversations.includes(origin.project_id,origin.conversation_id)) {
    return {event_id:event.event_id,disposition:"conversation_deleted"};
  }
  const conversation = await workspace.harness.conversation(origin.conversation_id,context);
  const kind=batch?null:await workspace.env.DB.prepare("SELECT kind FROM experiments WHERE experiment_id=? AND researcher_id=?")
    .bind(event.experiment_id,event.researcher_id).first("kind");
  const record={event_id:event.event_id,[target]:event[target],state:event.state,project_id:origin.project_id};
  let members;
  if(batch){
    members=(await workspace.env.DB.prepare(`SELECT e.experiment_id,e.result_ref FROM batch_members m JOIN experiments e USING(experiment_id)
      WHERE m.batch_id=? AND e.researcher_id=? ORDER BY m.ordinal`).bind(event.batch_id,event.researcher_id).all()).results;
    record.counts=await workspace.env.DB.prepare("SELECT queued,running,cancelling,succeeded,failed,cancelled FROM batch_progress WHERE researcher_id=? AND batch_id=?")
      .bind(event.researcher_id,event.batch_id).first();
    if(!record.counts)throw new ResearchError("NOT_FOUND","Batch was not found");
  }else Object.assign(record,{result_ref:event.result_ref,research_kind:kind});
  await saveOnce(workspace.env.RECOVERY,acknowledged.key.replace("facts/events/","intents/events/"),
    {event,conversation:origin.conversation_id,project:origin.project_id});
  await workspace.arm();
  const submissionId = await workspace.conversations.submitIfPresent(conversation,origin.project_id,{requestId:event.event_id,type:"input",whenBusy:"followUp",
    content:JSON.stringify({type:event.event_type,...record}),entry:{kind:"research.finished",data:{...record,session_id:origin.session_id}}});
  if (submissionId===null) return {event_id:event.event_id,disposition:"conversation_deleted"};
  await conversation.commit(async tx=>{
    const request=await tx.doc(originDoc,event.request_id,{});
    request.finished=true;
    request.result_ref=event.result_ref;
    request.research_kind=kind;
    request.final_state=event.state;
    const pending = await tx.doc(pendingExperiments,conversation.id);
    pending.ids=pending.ids.filter(id=>id!==event.request_id);
    for(const member of (members??[record]))await workspace.conversations.recordExperiment(tx,origin.project_id,member);
  },context);
  workspace.state.waitUntil(conversation.waitForIdle(context));
  const receipt={event_id:event.event_id,submission_id:submissionId};
  if(decision==="redeliver")await workspace.env.DB.prepare("UPDATE recovery_event_decisions SET action='delivered' WHERE event_id=? AND action='redeliver'").bind(event.event_id).run();
  return (await saveOnce(workspace.env.RECOVERY,acknowledged.key,{type:"event",owner:event.researcher_id,event,origin,record:{...record,session_id:origin.session_id},receipt})).receipt;
}
