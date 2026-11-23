import { BACKGROUND_CONTEXT as context } from "@earendil-works/chord/context";
import { defineDoc, defineDocFamily, LiveDoc } from "@earendil-works/pi-durable";
import { ResearchError } from "./errors.mjs";

const directory = defineDoc({kind:"workspace.projects",version:1,scope:"session",initial:() => ({items:[]})});
const projectDoc = defineDocFamily({kind:"workspace.project",version:1,scope:"session",family:true,
  initial:title => ({title, conversations:[], reports:[]})});
const notFound = () => new ResearchError("NOT_FOUND","Workspace item was not found");

function visibleText(content) {
  if (typeof content === "string") return content;
  return (content ?? []).filter(part => part.type === "text").map(part => part.text).join("");
}
function message(entry) {
  if (entry.kind === "research.report") return {id:entry.id,kind:"report",...entry.data};
  if (!["pi.user","pi.assistant"].includes(entry.kind)) return null;
  const contribution = entry.model?.find(item => item.role === (entry.kind === "pi.user" ? "user" : "assistant"));
  if (!contribution) return null;
  const text = visibleText(contribution.content);
  return text ? {id:entry.id,kind:contribution.role,text} : null;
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
  async createConversation(projectId,title) {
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
    const live = await this.harness.snapshot(LiveDoc,chat.id,context);
    // If a reply settles during the read, this page includes it or the client polls again.
    const page = await chat.entries(before ? {maxEntryId:before-1} : {},50,undefined,context);
    return {id,messages:page.items.map(message).filter(Boolean).reverse(),
      before:page.next ? page.items.at(-1).id : null,
      running:!!live?.run,partial:visibleText(live?.generation?.message?.content)};
  }
  async submit(projectId,id,input) {
    const chat = await this.find(projectId,id);
    const submission = await chat.submit({type:"input",content:input.text,requestId:input.request_id,whenBusy:"followUp"},context);
    return {submission_id:submission.id};
  }
  async reference(projectId,id,report) {
    const chat = await this.find(projectId,id);
    return chat.commit(async tx => {
      const project = await tx.doc(projectDoc,projectId,"");
      const row = project.reports.find(item => item.experiment_id === report.experiment_id);
      if (row) row.result_ref = report.result_ref;
      else project.reports.push(report);
      const card = await tx.appendEntry(chat.id,{kind:"research.report",data:report,model:[{
        role:"user",content:"引用研究实验 " + report.experiment_id + " 的报告版本 " + report.result_ref,
        timestamp:Date.now(),
      }]});
      return {id:card.id,kind:"report",...report};
    },context);
  }
}
