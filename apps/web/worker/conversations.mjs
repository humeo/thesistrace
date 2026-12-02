import {sha256} from "./sha256.mjs";
import {findingsSpec} from "./present-findings.mjs";
import {checkpointWhen} from "./pi-documents.mjs";
import { BACKGROUND_CONTEXT as context } from "@earendil-works/chord/context";
import { defineDoc, defineDocFamily, InboxDoc, LiveDoc } from "@earendil-works/pi-durable";
import { ResearchError } from "./errors.mjs";
import { messageSessionTitle } from "@thesistrace/contracts/chat-title";
import { originDoc, pendingExperiments } from "./chat-research.mjs";
import {factorSourceEntry} from "./factor-backtest.mjs";
import {questionDoc} from "./user-questions.mjs";
import { releaseChatMaterials, retainChatMaterials } from "./chat-materials.mjs";

const directory = defineDoc({kind:"workspace.projects",version:1,checkpointWhen,scope:"session",initial:() => ({items:[]})});
const standalone = "standalone";
const projectDoc = defineDocFamily({kind:"workspace.project",version:1,checkpointWhen,scope:"session",family:true,
  initial:title => ({title, conversations:[], reports:[]})});
const belongsTo = defineDoc({kind:"workspace.project-membership",version:1,checkpointWhen,scope:"conversation",
  initial:() => ({id:standalone})});
const readPosition = defineDoc({kind:"workspace.chat-read",version:1,checkpointWhen,scope:"conversation",initial:()=>({entry:0})});
const deletedChat = defineDocFamily({kind:"workspace.deleted-chat",version:1,checkpointWhen,scope:"session",family:true,
  initial:()=>({project:null,piId:null})});
export const projectInstructions = {
  key:"project_instructions",
  async render({conversationId,read}, context) {
    const membership = await read.snapshot(belongsTo,conversationId,context);
    if (!membership || membership.id === standalone) return undefined;
    return (await read.snapshot(projectDoc,membership.id,context))?.instructions || undefined;
  },
};
const notFound = () => new ResearchError("NOT_FOUND","Workspace item was not found");
const prepared = defineDocFamily({kind:"workspace.factor-backtest",version:1,checkpointWhen,scope:"session",family:true,
  initial:()=>({conversation_id:null})});

function visibleText(content) {
  if (typeof content === "string") return content;
  return (content ?? []).filter(part => part.type === "text").map(part => part.text).join("");
}
async function message(entry,chat,tx) {
  if (entry.kind === "pi.tool-result") {
    const result = entry.model?.find(part => part.role === "toolResult");
    if (!result || result.toolName === "ask_user") return null;
    if (result.toolName==="present_findings" && !result.isError && result.details) {
      return {id:entry.id,kind:"findings",surface:findingsSpec(result.details)};
    }
    return {id:entry.id,kind:"activity",timestamp:result.timestamp,name:result.toolName,call_id:result.toolCallId,
      status:result.isError ? "failed" : "done",output:visibleText(result.content),duration_ms:result.durationMs,
      truncated:entry.data?.diagnostics?.some(d=>d.code?.includes("truncat"))??false};
  }
  if(entry.kind==="research.question"){
    const id=entry.data.question_id;
    const {question,options,answer,mode,task_id,target}=await tx.doc(questionDoc,id,null);
    const task=await tx.task(task_id);
    const choices=options.map(({id,label,experiment_id,result_ref,period})=>({
      id,label,...(experiment_id && {experiment_id,result_ref,period:{decision_from:period.decision_from,decision_to:period.decision_to}})
    }));
    return {id:entry.id,kind:"question",question_id:id,question,mode,options:choices,...(mode==="approval" && {target}),
      closed:!answer && task?.state.status==="terminal",answer:answer?{option_ids:[...answer.option_ids],text:answer.text}:null};
  }
  if(entry.kind==="research.factor-backtest")return {id:entry.id,kind:"factor-backtest",...entry.data};
  if(entry.data?.batch_id && ["research.control","research.receipt","research.finished"].includes(entry.kind))return researchCard(entry.id,entry.data,entry.kind==="research.finished");
  if (entry.kind==="research.control")return experimentCard(entry.id,entry.data);
  if (entry.kind==="research.receipt") {
    const origin=await tx.doc(originDoc,entry.data.request_id,{});
    return experimentCard(entry.id,{...entry.data,result_ref:origin.result_ref ?? null,research_kind:origin.research_kind});
  }
  if (entry.kind==="research.finished") {
    return {...experimentCard(entry.id,entry.data),starts_turn:true};
  }
  if (entry.kind === "research.report") return {id:entry.id,kind:"report",...entry.data};
  if (!["research.input","pi.user","pi.assistant"].includes(entry.kind)) return null;
  const contribution = entry.model?.find(item => item.role === (entry.kind === "pi.assistant" ? "assistant" : "user"));
  if (!contribution) return null;
  if (["aborted","error"].includes(contribution.stopReason)) return null;
  const text = entry.data?.materials ? entry.data.text : visibleText(contribution.content);
  if (!text && !entry.data?.materials?.length) return null;
  const input = entry.kind === "research.input" && await tx.submissionByRequest(chat.id,entry.data.request_id);
  return {id:entry.id,kind:contribution.role,text,timestamp:contribution.timestamp,...(entry.kind==="research.input" && {can_edit:true}),
    ...(entry.data?.materials && {materials:entry.data.materials}),...(entry.data?.steered && {steered:true}),...(entry.data?.revision_of && {revision_of:entry.data.revision_of}),...(input?.status === "unanswered" && {failure:input.reason})};
}

function researchCard(id,data,starts=false){
  if(data.batch_id)return {id,kind:"batch",batch_id:data.batch_id,state:data.state,...(data.counts && {counts:data.counts}),starts_turn:starts,
    surface:{root:"batch",elements:{batch:{type:"ResearchBatch",props:{batch_id:data.batch_id}}}}};
  return experimentCard(id,data);
}

function experimentCard(id,{experiment_id,state,result_ref,research_kind}) {
  return {id,kind:"experiment",experiment_id,state,result_ref,research_kind,
    surface:{root:"experiment",elements:{experiment:{type:"Experiment",props:{experiment_id,state,result_ref:result_ref ?? null}}}}};
}

export class Conversations {
  constructor(harness, model) {
    this.harness = harness;
    this.model = model;
  }
  async list() {
    return (await this.harness.snapshot(directory,context))?.items ?? [];
  }
  async createProject(title) {
    const project = {id:crypto.randomUUID(),title};
    await this.harness.commit(async tx => {
      (await tx.doc(directory)).items.push(project);
      await tx.doc(projectDoc,project.id,title);
    },context);
    return project;
  }
  async project(id) {
    const project = await this.harness.snapshot(projectDoc,id,context);
    if (!project && id === standalone) return {id,title:"",conversations:[],reports:[]};
    if (!project) throw notFound();
    const visible=project.conversations.filter(row=>!row.preparing);
    const conversations = await this.harness.commit(async tx => Promise.all(visible.map(async ({id,title,piId,updated_at}) => {
      const head=await tx.latestEntryId(piId);
      const entry=head && await tx.entry(head);
      const live=await tx.doc(LiveDoc,piId);
      const seen=await tx.doc(readPosition,piId);
      const timestamp=entry?.model?.at(-1)?.timestamp ?? 0;
      const needsAnswer=live.tools?.some(t=>t.name==="ask_user" && ["waiting","sleeping"].includes(t.status));
      const unread=head>seen.entry && ["pi.assistant","pi.tool-result","research.finished","research.receipt"].includes(entry?.kind);
      const needsApproval=live.tools?.some(t=>t.details?.waiting_for==="approval" && ["waiting","sleeping"].includes(t.status));
      const status=needsApproval?"approval":needsAnswer?"question":live.runFailure && live.runFailure.reason!=="aborted"?"failed":
        live.run?"running":unread?"unread":"idle";
      return {id,title,status,updated_at:Math.max(updated_at ?? 0,timestamp)};
    })),context);
    const families = new Map();
    for (const [index,chat] of conversations.entries()) {
      const family = visible[index].family ?? chat.id;
      const latest = families.get(family);
      if (!latest || chat.updated_at >= latest.updated_at) families.set(family,{...chat,family});
    }
    return {id,title:project.title,instructions:project.instructions ?? "",conversations:[...families.values()],reports:project.reports};
  }
  async setInstructions(id, instructions) {
    if (id === standalone) throw notFound();
    const project = await this.project(id);
    await this.harness.commit(async tx => {
      const record = await tx.doc(projectDoc, id, project.title);
      record.instructions = instructions;
      for (const chat of record.conversations) {
        (await tx.doc(belongsTo,chat.piId)).id = id;
      }
    }, context);
    return this.project(id);
  }
  async allConversations() {
    const projects = await this.list();
    const groups = await Promise.all([standalone, ...projects.map(project => project.id)].map(id => this.project(id)));
    return groups.flatMap(project => project.conversations.map(chat => ({...chat, project:project.id})))
      .sort((a,b)=>b.updated_at-a.updated_at);
  }
  async markRead(project,id,position) {
    const chat=await this.find(project,id);
    await chat.commit(async tx=>{
      const found=await tx.entry(position);
      if (found?.conversationId!==chat.id) throw notFound();
      const seen=await tx.doc(readPosition,chat.id);
      seen.entry=Math.max(seen.entry,position);
    },context);
  }
  async remove(projectId,id) {
    const project=await this.harness.snapshot(projectDoc,projectId,context);
    const record=project?.conversations.find(chat=>chat.id===id);
    const removed=await this.harness.snapshot(deletedChat,id,context);
    if (!record && (!removed?.piId || removed.project!==projectId)) throw notFound();
    const piIds = record ? await this.harness.commit(async tx=>{
      const group = await tx.doc(projectDoc,projectId,project.title);
      const family = record.family ?? record.id;
      const members = group.conversations.filter(row=>(row.family ?? row.id)===family);
      const ids = members.map(row=>row.piId);
      const materials = new Set(members.flatMap(row => row.materialIds ?? []));
      await releaseChatMaterials(tx,projectId,family,materials);
      for (const row of members) Object.assign(await tx.doc(deletedChat,row.id,null),{project:projectId,piId:row.piId,piIds:ids});
      group.conversations = group.conversations.filter(row=>(row.family ?? row.id)!==family);
      return ids;
    },context) : removed.piIds ?? [removed.piId];
    for (const piId of piIds) await (await this.harness.conversation(piId,context))?.abort(context);
  }
  async includes(projectId,piId) {
    const group=await this.harness.snapshot(projectDoc,projectId,context);
    return group?.conversations.some(c=>c.piId===piId) ?? false;
  }
  async submitIfPresent(chat, projectId, submission) {
    return chat.commit(async tx=>{
      const group=await tx.doc(projectDoc,projectId,"");
      const row = group.conversations.find(c => c.piId === chat.id);
      if (!row) return null;
      const materials = submission.entry?.data?.materials;
      if (materials?.length && !await tx.submissionByRequest(chat.id,submission.requestId)) {
        const ids = materials.map(material => material.id);
        await retainChatMaterials(tx,projectId,row.family ?? row.id,ids);
        row.materialIds = [...new Set([...(row.materialIds ?? []),...ids])];
      }
      return chat.submit(tx,submission);
    },context);
  }
  async rename(projectId,id,title) {
    const project = await this.project(projectId);
    return this.harness.commit(async tx => {
      const rows = (await tx.doc(projectDoc,projectId,project.title)).conversations;
      const row = rows.find(item=>item.id===id);
      if (!row) throw notFound();
      for (const member of rows) if ((member.family ?? member.id)===(row.family ?? row.id)) member.title=title;
      return {id,title};
    },context);
  }
  async stop(projectId,id) {
    const chat = await this.find(projectId,id);
    const inbox = await this.harness.snapshot(InboxDoc,chat.id,context);
    const queued = (inbox?.items ?? []).filter(item=>item.entry?.kind==="research.input");
    await chat.abort(context);
    const withdrawn = await chat.commit(async tx => {
      const drafts=[],materials=[];
      for (const item of queued) {
        const record=await tx.submission(item.id);
        if (record?.reason==="aborted" && !record.entry) {
          drafts.push(item.entry.data.materials ? item.entry.data.text : visibleText(item.content));
          materials.push(...(item.entry.data.materials ?? []));
        }
      }
      return {withdrawn:drafts,...(materials.length && {materials})};
    },context);
    return withdrawn;
  }
  async withdraw(projectId,id,submissionId) {
    const chat = await this.find(projectId,id);
    const result = await this.harness.abortSubmission(submissionId,context,chat.id);
    if (result === "not_found") throw notFound();
    if (result !== "aborted") throw new ResearchError("STATE_CONFLICT","This message has already left the queue");
  }
  async steerQueued(projectId,id,submissionId) {
    const chat = await this.find(projectId,id);
    await chat.commit(async tx => {
      if (!(await tx.doc(LiveDoc,chat.id)).run) {
        throw new ResearchError("STATE_CONFLICT","The current task has already ended");
      }
      const inbox = await tx.doc(InboxDoc,chat.id);
      const item = inbox.items.find(item=>item.id===submissionId && item.entry?.kind==="research.input");
      if (!item || item.mode !== "followUp") {
        throw new ResearchError("STATE_CONFLICT","This message is no longer waiting for the next turn");
      }
      item.mode = "steer";
      item.entry.data.steered = true;
    },context);
  }
  async continue(projectId,id,requestId) {
    const chat = await this.find(projectId,id);
    const submission = await this.submitIfPresent(chat,projectId,{type:"continue",requestId});
    if (submission===null) throw notFound();
    return {submission_id:submission};
  }
  async createConversation(projectId,title = null,init,requestedId) {
    const project = await this.harness.snapshot(projectDoc,projectId,context);
    if (!project && projectId!==standalone) throw notFound();
    const conversation = {id:requestedId ?? crypto.randomUUID(),title};
    const created = record=>record?.conversations.find(chat=>chat.id===requestedId && !chat.source);
    const known = requestedId && created(project);
    if (known) return {id:known.id,title:known.title};
    try { await this.harness.createConversation({
      ownership:{kind:"ownerless"}, agent:{model:this.model},
      init:async (tx,piId) => {
        if (requestedId && (await tx.doc(deletedChat,requestedId,null)).piId) throw notFound();
        const record=await tx.doc(projectDoc,projectId,project?.title ?? "");
        if (record.conversations.some(chat=>chat.id===conversation.id)) throw new ResearchError("STATE_CONFLICT","Conversation already exists");
        record.conversations.push({...conversation,piId,updated_at:Date.now()});
        if (projectId !== standalone) (await tx.doc(belongsTo,piId)).id = projectId;
        if(init)await init(tx,piId,conversation.id);
      },
    },context); } catch (error) {
      const saved = requestedId && created(await this.harness.snapshot(projectDoc,projectId,context));
      if (!saved) throw error;
      return {id:saved.id,title:saved.title};
    }
    return conversation;
  }
  async prepareBacktest(projectId,chatId,requestId,source){
    const read=async()=>{
      const saved=await this.harness.snapshot(prepared,requestId,context);
      if(!saved?.conversation_id)return null;
      if(saved.project_id!==projectId || saved.target!==chatId || saved.result_ref!==source.result_ref)
        throw new ResearchError("IDEMPOTENCY_CONFLICT","Request already belongs to another factor selection");
      return {id:saved.conversation_id,entry_id:saved.entry_id};
    };
    const replay=await read();
    if(replay)return replay;
    const write=async(tx,piId,id)=>{
      const receipt=await tx.doc(prepared,requestId,null);
      if(receipt.conversation_id)throw new ResearchError("STATE_CONFLICT","Factor selection already prepared");
      const entry=await tx.appendEntry(piId,factorSourceEntry(source));
      await this.recordExperiment(tx,projectId,source);
      Object.assign(receipt,{conversation_id:id,target:chatId,project_id:projectId,result_ref:source.result_ref,entry_id:entry.id});
      return {id,entry_id:entry.id};
    };
    try{
      if(chatId){
        const chat=await this.find(projectId,chatId);
        return await chat.commit(tx=>write(tx,chat.id,chatId),context);
      }
      await this.createConversation(projectId,null,write);
      return await read();
    }catch(error){
      const completed=await read();
      if(completed)return completed;
      throw error;
    }
  }
  async find(projectId,id) {
    const project = await this.harness.snapshot(projectDoc,projectId,context);
    const ref = project?.conversations.find(item => item.id === id);
    if (!ref) throw notFound();
    const chat = await this.harness.conversation(ref.piId,context);
    if (!chat) throw notFound();
    return chat;
  }
  async revise(projectId,id,entryId,input) {
    const group=await this.harness.snapshot(projectDoc,projectId,context);
    const source=group?.conversations.find(row=>row.id===id);
    if(!source) throw notFound();
    const parent=await this.find(projectId,id);
    const page=await parent.entries({maxEntryId:entryId},2,undefined,context);
    const [entry,previous]=page.items;
    if(entry?.id!==entryId || entry.kind!=="research.input") throw notFound();
    const original=entry.data.revision_of ?? entry.id;
    const family=source.family ?? id;
    const branch=input.request_id;
    const digest=await sha256(new TextEncoder().encode(input.text));
    const materialIds=entry.data.materials?.map(material=>material.id) ?? [];
    const ensure=async()=>{
      const existing=(await this.harness.snapshot(projectDoc,projectId,context)).conversations.find(row=>row.id===branch);
      if(existing && (existing.source!==id || existing.editEntry!==entryId || existing.editDigest!==digest))
        throw new ResearchError("IDEMPOTENCY_CONFLICT","This edit belongs to a different message");
      return existing;
    };
    if(!await ensure()) {
      const options={ownership:{kind:"ownerless"},agent:{model:this.model},init:async(tx,piId)=>{
        const directory=await tx.doc(projectDoc,projectId,group.title);
        if(!directory.conversations.some(row=>row.id===id) || (await tx.doc(deletedChat,branch,null)).piId) throw notFound();
        if(directory.conversations.some(row=>row.id===branch) || (await tx.doc(LiveDoc,parent.id)).run)
          throw new ResearchError("STATE_CONFLICT","Conversation is busy");
        directory.conversations.push({id:branch,piId,title:source.title,family,source:id,editEntry:entryId,original,
          originalChat:source.original===original ? source.originalChat : id,editDigest:digest,preparing:true,updated_at:Date.now()});
        if(projectId!==standalone) (await tx.doc(belongsTo,piId)).id=projectId;
      }};
      try {
        if(previous) await parent.fork(previous.id,options,context);
        else await this.harness.createConversation(options,context);
      } catch(error) { if(!await ensure()) throw error; }
    }
    return {id:branch,original,materialIds};
  }
  async history(projectId,id,before) {
    const chat = await this.find(projectId,id);
    const activity = await chat.commit(async tx=>{
      const live=await tx.doc(LiveDoc,chat.id);
      const first=live.run?.first ? await tx.entry(live.run.first) : null;
      const pending=before ? null : await tx.doc(pendingExperiments,chat.id);
      return {
        last_entry:await tx.latestEntryId(chat.id) ?? 0,
        running:!!live.run,started_at:first?.model?.[0]?.timestamp ?? null, partial:visibleText(live.generation?.message?.content),
        failure:live.runFailure?.reason ?? null, can_continue:!!live.runFailure?.inputs.length && !live.run,
        activities:(live.tools ?? []).filter(slot=>slot.name!=="ask_user" && slot.status!=="done").map(slot=>({
          name:slot.name,call_id:slot.callId,status:slot.status,output:slot.output ?? "",truncated:!!slot.droppedBytes})),
        awaiting_completion:!!pending?.ids.length,
      };
    },context);
    const page = await chat.entries(before ? {maxEntryId:before-1} : {},50,undefined,context);
    const rows = await chat.commit(tx=>Promise.all(page.items.map(entry => message(entry,chat,tx))),context);
    const inbox = before ? null : await this.harness.snapshot(InboxDoc,chat.id,context);
    const queued = (inbox?.items ?? []).filter(item=>item.mode !== "write")
      .map(item=>item.entry?.kind==="research.finished" ? researchCard(item.id,item.entry.data) :
        {id:item.id,kind:"user",text:item.entry?.data?.materials ? item.entry.data.text : visibleText(item.content),...(item.entry?.data?.materials && {materials:item.entry.data.materials}),mode:item.mode});
    const group=await this.harness.snapshot(projectDoc,projectId,context);
    const row=group?.conversations.find(row=>row.id===id);
    const family=row?.family ?? id;
    const members=group?.conversations.filter(member=>(member.family ?? member.id)===family) ?? [];
    for (const item of rows) {
      if (item?.kind!=="user") continue;
      const original=item.revision_of ?? item.id;
      const revisions=members.filter(member=>member.original===original && !member.preparing);
      if(revisions.length) {
        item.versions=[revisions[0].originalChat,...revisions.map(member=>member.id)];
        const owner=page.items.find(entry=>entry.id===item.id)?.conversationId;
        const version=members.find(member=>member.piId===owner)?.id;
        item.version=item.versions.includes(version) ? version : revisions[0].originalChat;
      }
    }
    return {id,title:row?.title,family,messages:rows.filter(Boolean).reverse(),queued,...activity,before:page.next ? page.items.at(-1).id : null};
  }
  async submit(projectId,id,input,sessionId) {
    const chat = await this.find(projectId,id);
    const whenBusy = input.delivery === "steer" ? "steer" : input.delivery === "followUp" ? "followUp" : "reject";
    const submission = await this.submitIfPresent(chat,projectId,{type:"input",content:input.content ?? input.text,requestId:input.request_id,whenBusy,
      ...(whenBusy === "steer" && {whenIdle:"reject"}),
      entry:{kind:"research.input",data:{request_id:input.request_id,project_id:projectId,session_id:sessionId,...(input.revision_of && {revision_of:input.revision_of}),...(input.materials && {materials:input.materials,text:input.text})}}});
    if (submission===null) throw notFound();
    const project = await this.harness.snapshot(projectDoc,projectId,context);
    await this.harness.commit(async tx => {
        const row = (await tx.doc(projectDoc,projectId,project.title)).conversations.find(item=>item.id===id);
        if (row) { if(input.revision_of)delete row.preparing; row.title ??= messageSessionTitle(input.text || input.materials[0].name); row.updated_at=Date.now(); }
    },context);
    return {submission_id:submission};
  }
  async recordExperiment(tx,projectId,{experiment_id,result_ref}) {
    const project = await tx.doc(projectDoc,projectId,"");
    const row = project.reports.find(item=>item.experiment_id===experiment_id);
    if (!row) project.reports.push({experiment_id,result_ref});
    else if (result_ref) row.result_ref = result_ref;
  }
  async reference(projectId,id,report) {
    const chat = await this.find(projectId,id);
    return chat.commit(async tx => {
      await this.recordExperiment(tx,projectId,report);
      const card = await tx.appendEntry(chat.id,{kind:"research.report",data:report,model:[{
        role:"user",content:"引用研究实验 " + report.experiment_id + " 的报告版本 " + report.result_ref,
        timestamp:Date.now(),
      }]});
      return {id:card.id,kind:"report",...report};
    },context);
  }
}
