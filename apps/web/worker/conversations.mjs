import { BACKGROUND_CONTEXT as context } from "@earendil-works/chord/context";
import { defineDoc, defineDocFamily, InboxDoc, LiveDoc } from "@earendil-works/pi-durable";
import { ResearchError } from "./errors.mjs";
import { messageSessionTitle } from "@thesistrace/contracts/chat-title";
import { experimentSurface } from "@thesistrace/contracts/research-a2ui";
import { originDoc, pendingExperiments } from "./chat-research.mjs";

const directory = defineDoc({kind:"workspace.projects",version:1,scope:"session",initial:() => ({items:[]})});
const projectDoc = defineDocFamily({kind:"workspace.project",version:1,scope:"session",family:true,
  initial:title => ({title, conversations:[], reports:[]})});
const notFound = () => new ResearchError("NOT_FOUND","Workspace item was not found");

function visibleText(content) {
  if (typeof content === "string") return content;
  return (content ?? []).filter(part => part.type === "text").map(part => part.text).join("");
}
async function message(entry,chat,tx) {
  if (entry.kind==="research.receipt") {
    const origin=await tx.doc(originDoc,entry.data.request_id,{});
    return experimentCard(entry.id,{...entry.data,result_ref:origin.result_ref ?? null});
  }
  if (entry.kind==="research.finished") {
    return {...experimentCard(entry.id,entry.data),starts_turn:true};
  }
  if (entry.kind === "research.report") return {id:entry.id,kind:"report",...entry.data};
  if (!["research.input","pi.user","pi.assistant"].includes(entry.kind)) return null;
  const contribution = entry.model?.find(item => item.role === (entry.kind === "pi.assistant" ? "assistant" : "user"));
  if (!contribution) return null;
  if (["aborted","error"].includes(contribution.stopReason)) return null;
  const text = visibleText(contribution.content);
  if (!text) return null;
  const input = entry.kind === "research.input" && await tx.submissionByRequest(chat.id,entry.data.request_id);
  return {id:entry.id,kind:contribution.role,text,...(input?.status === "unanswered" && {failure:input.reason})};
}

function experimentCard(id,{experiment_id,state,result_ref}) {
  return {id,kind:"experiment",experiment_id,state,result_ref,
    surface:experimentSurface({experiment_id,state,result_ref},"experiment-"+id)};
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
    if (!project) throw notFound();
    const conversations = project.conversations.map(({id,title}) => ({id,title}));
    return {id,title:project.title,conversations,reports:project.reports};
  }
  async createConversation(projectId,title = null) {
    const project = await this.project(projectId);
    const conversation = {id:crypto.randomUUID(),title};
    await this.harness.createConversation({
      ownership:{kind:"ownerless"}, agent:{model:this.model},
      init:async (tx,piId) => { (await tx.doc(projectDoc,projectId,project.title)).conversations.push({...conversation,piId}); },
    },context);
    return conversation;
  }
  async find(projectId,id) {
    const project = await this.harness.snapshot(projectDoc,projectId,context);
    const ref = project?.conversations.find(item => item.id === id);
    if (!ref) throw notFound();
    const chat = await this.harness.conversation(ref.piId,context);
    if (!chat) throw notFound();
    return chat;
  }
  async history(projectId,id,before) {
    const chat = await this.find(projectId,id);
    const activity = await chat.commit(async tx=>{
      const live=await tx.doc(LiveDoc,chat.id);
      const pending=before ? null : await tx.doc(pendingExperiments,chat.id);
      return {running:!!live.run,partial:visibleText(live.generation?.message?.content),awaiting_completion:!!pending?.ids.length};
    },context);
    // If a reply settles during the read, this page includes it or the client polls again.
    const page = await chat.entries(before ? {maxEntryId:before-1} : {},50,undefined,context);
    const rows = await chat.commit(tx=>Promise.all(page.items.map(entry => message(entry,chat,tx))),context);
    const inbox = before ? null : await this.harness.snapshot(InboxDoc,chat.id,context);
    const queued = (inbox?.items ?? []).filter(item=>item.mode !== "write")
      .map(item=>item.entry?.kind==="research.finished" ? experimentCard(item.id,item.entry.data) :
        {id:item.id,kind:"user",text:visibleText(item.content)});
    return {id,messages:rows.filter(Boolean).reverse(),queued,...activity,before:page.next ? page.items.at(-1).id : null};
  }
  async submit(projectId,id,input) {
    const chat = await this.find(projectId,id);
    const submission = await chat.submit({type:"input",content:input.text,requestId:input.request_id,whenBusy:"followUp",
      entry:{kind:"research.input",data:{request_id:input.request_id,project_id:projectId}}},context);
    const project = await this.harness.snapshot(projectDoc,projectId,context);
    if (project.conversations.find(item=>item.id===id)?.title === null) {
      await this.harness.commit(async tx => {
        const row = (await tx.doc(projectDoc,projectId,project.title)).conversations.find(item=>item.id===id);
        row.title ??= messageSessionTitle(input.text);
      },context);
    }
    return {submission_id:submission.id};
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
