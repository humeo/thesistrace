import {checkpointWhen} from "./pi-documents.mjs";
import { defineDoc, defineDocFamily } from "@earendil-works/pi-durable";
import { researchToolDescriptor } from "./research-mcp.mjs";
import { ResearchError } from "./errors.mjs";
import {activeSessionActor,originatingInput} from "./chat-authorization.mjs";
import {askUserTool} from "./user-questions.mjs";

export const originDoc = defineDocFamily({kind:"research.request-origin",version:1,checkpointWhen,scope:"session",family:true,
  initial:origin=>({...origin,receipt:null,finished:false})});
export const pendingExperiments = defineDoc({kind:"research.pending",version:1,checkpointWhen,scope:"conversation",initial:()=>({ids:[]})});

function modelInput(name) {
  const descriptor = researchToolDescriptor(name);
  const schema = descriptor.inputSchema;
  const root = schema.$ref ? schema.$defs[schema.$ref.slice("#/$defs/".length)] : schema;
  if (!root.properties?.request_id) return {name,description:descriptor.description,parameters:{...schema,...root}};
  const {request_id,...properties} = root.properties;
  return {name,description:descriptor.description,parameters:{...root,properties,
    required:root.required.filter(key=>key!=="request_id"),$defs:schema.$defs}};
}

export function chatResearch(workspace) {
  const tools = ["lookup_catalog","validate_plan","run_experiment","get_experiment","list_experiments",
    "list_research_folders","cancel_experiment","read_result","read_evidence"].map(name=>({
    ...modelInput(name),replay:"safe",
    async execute(args,api,context) {
      let input,actor;
      try{
        input=await originatingInput(workspace,api,context);
        actor=await activeSessionActor(workspace,input.session_id);
      }catch(error){
        if(!(error instanceof ResearchError))throw error;
        return {output:[{type:"text",text:JSON.stringify(error.body)}],isError:true};
      }
      const write = name==="run_experiment" || name==="cancel_experiment";
      const requestId = write ? await api.memo("request_id",crypto.randomUUID(),context) : undefined;
      const {message_id,project_id,session_id,live}=input;
      if (write) {
        await api.commit(async tx=>{
          await tx.doc(originDoc,requestId,{conversation_id:api.conversationId,project_id,message_id,session_id});
        },context);
      }
      const result = await workspace.callResearch(actor,name,
        write ? {...args,request_id:requestId} : args);
      if (!result.isError && write) {
        const receipt=result.structuredContent;
        const cancelling=name==="cancel_experiment";
        let card={experiment_id:receipt.experiment_id,state:receipt.state,result_ref:null};
        if(cancelling){
          const current=await workspace.callResearch(await activeSessionActor(workspace,session_id),"get_experiment",{id:receipt.experiment_id});
          if(current.isError)return {isError:true,output:[...result.content,...current.content]};
          const {state,result_ref}=current.structuredContent;
          card={...card,state,result_ref};
          result.content.push({type:"text",text:JSON.stringify({current_experiment:card})});
        }
        await api.commit(async tx=>{
          const origin=await tx.doc(originDoc,requestId,{});
          if(origin.receipt)return;
          origin.receipt=receipt;
          if(cancelling){
            await tx.appendEntry(api.conversationId,{kind:"research.control",data:card});
            return;
          }
          if(!origin.finished)(await tx.doc(pendingExperiments,api.conversationId)).ids.push(requestId);
          await workspace.conversations.recordExperiment(tx,origin.project_id,card);
          await tx.appendEntry(api.conversationId,{kind:"research.receipt",data:{...card,request_id:requestId}});
        },context);
      }
      // Pi ends a tool round when every slot agrees. Reads alone still need a model answer.
      const terminate = name==="run_experiment" ? !result.isError : live.tools?.some(slot=>slot.name==="run_experiment");
      return {output:result.content,isError:result.isError===true,...(terminate && {control:{terminate:true}})};
    },
  }));
  return {name:"thesistrace-research",tools:[...tools,askUserTool(workspace)]};
}

export async function receiveCompletion(workspace,event,context) {
  const origin = await workspace.harness.snapshot(originDoc,event.request_id,context);
  if (!origin || (origin.receipt && origin.receipt.experiment_id!==event.experiment_id)) {
    throw new ResearchError("NOT_FOUND","The originating research request was not found");
  }
  const conversation = await workspace.harness.conversation(origin.conversation_id,context);
  const kind=await workspace.env.DB.prepare("SELECT kind FROM experiments WHERE experiment_id=? AND researcher_id=?")
    .bind(event.experiment_id,event.researcher_id).first("kind");
  const record = {event_id:event.event_id,experiment_id:event.experiment_id,state:event.state,result_ref:event.result_ref,research_kind:kind,project_id:origin.project_id};
  await workspace.arm();
  const submission = await conversation.submit({requestId:event.event_id,type:"input",whenBusy:"followUp",
    content:JSON.stringify({type:"experiment.finished",...record}),entry:{kind:"research.finished",data:{...record,session_id:origin.session_id}}},context);
  await conversation.commit(async tx=>{
    const request=await tx.doc(originDoc,event.request_id,{});
    request.finished=true;
    request.result_ref=event.result_ref;
    request.research_kind=kind;
    const pending = await tx.doc(pendingExperiments,conversation.id);
    pending.ids=pending.ids.filter(id=>id!==event.request_id);
    await workspace.conversations.recordExperiment(tx,origin.project_id,record);
  },context);
  workspace.state.waitUntil(conversation.waitForIdle(context));
  return {event_id:event.event_id,submission_id:submission.id};
}
