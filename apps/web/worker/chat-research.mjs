import {checkpointWhen} from "./pi-documents.mjs";
import { defineDoc, defineDocFamily, LiveDoc } from "@earendil-works/pi-durable";
import { researchToolDescriptor } from "./research-mcp.mjs";
import { ResearchError } from "./errors.mjs";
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

export function chatResearch(workspace,env) {
  const tools = ["lookup_catalog","validate_plan","run_experiment","get_experiment","list_experiments",
    "list_research_folders","cancel_experiment","read_result","read_evidence"].map(name=>({
    ...modelInput(name),replay:"safe",
    async execute(args,api,context) {
      const researcher = await workspace.state.storage.get("researcher");
      const subject = await env.DB.prepare("SELECT workos_subject FROM researchers WHERE id=?").bind(researcher).first("workos_subject");
      if (!subject) throw new ResearchError("FORBIDDEN","Researcher access is unavailable");
      const write = name==="run_experiment" || name==="cancel_experiment";
      const requestId = write ? await api.memo("request_id",crypto.randomUUID(),context) : undefined;
      const live = await api.snapshot(LiveDoc,api.conversationId,context);
      if (name==="run_experiment") {
        const source = await workspace.harness.submission(live.run.inputs.at(-1),context);
        const input = await source.status(context);
        await api.commit(async tx=>{
          const entry = await tx.entry(input.entry);
          await tx.doc(originDoc,requestId,{conversation_id:api.conversationId,
            project_id:entry.data.project_id,message_id:entry.id});
        },context);
      }
      const result = await workspace.callResearch({subject,owner:true,source:"chat"},name,
        write ? {...args,request_id:requestId} : args);
      if (!result.isError && name==="run_experiment") {
        await api.commit(async tx=>{
          const origin = await tx.doc(originDoc,requestId,{});
          if (origin.receipt) return;
          origin.receipt = result.structuredContent;
          if (!origin.finished) (await tx.doc(pendingExperiments,api.conversationId)).ids.push(requestId);
          const receipt = {experiment_id:origin.receipt.experiment_id,state:origin.receipt.state,result_ref:null};
          await workspace.conversations.recordExperiment(tx,origin.project_id,receipt);
          await tx.appendEntry(api.conversationId,{kind:"research.receipt",data:{...receipt,request_id:requestId}});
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
    content:JSON.stringify({type:"experiment.finished",...record}),entry:{kind:"research.finished",data:record}},context);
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
