export {RestoreCoordinator} from "../storage-restore.mjs";
import {backupPi,restorePi} from "./restore-fixture.mjs";
import { createModels } from "@earendil-works/pi-ai/models";
import { fauxAssistantMessage, fauxProvider, fauxToolCall } from "@earendil-works/pi-ai/providers/faux";
import {followUpModel} from "./follow-up-model.mjs";
import { PersonalWorkspace } from "../personal-workspace.mjs";
import {fixtureDatasetBinding} from "./dataset-fixture-binding.mjs";

export class TestWorkspace extends PersonalWorkspace {
  constructor(state,env) {
    super(state,{...env,DATASETS:fixtureDatasetBinding(env.REPORTS)});
  }
  instance = crypto.randomUUID();
  async listSessions(subject){
    const data=[...await this.state.storage.list({prefix:"fixture-session:"})].map(([,s])=>({...s,expiresAt:new Date(s.expiresAt)}));
    return {data:data.filter(s=>s.userId===subject),listMetadata:{}};
  }
  async callResearch(actor,name,args) {
    if(this.dropWrite && name==="run_experiment"){
      this.dropWrite=false;
      return {isError:true,content:[{type:"text",text:"Commit unconfirmed"}],structuredContent:{error:{retryable:true}}};
    }
    const result = await super.callResearch(actor,name,args);
    if(this.loseReply && name==="run_experiment"){
      this.loseReply=false;return {isError:true,content:[{type:"text",text:"Missing reply"}],structuredContent:{error:{retryable:true}}};
    }
    if(name==="cancel_experiment" && !result.isError && this.revokeAfterCancel){
      const key="fixture-session:"+this.revokeAfterCancel;
      const session=await this.state.storage.get(key);
      await this.state.storage.put(key,{...session,status:"revoked"});
      this.revokeAfterCancel=null;
    }
    if (name==="run_experiment" && this.receiptGate) await this.receiptGate.promise;
    return result;
  }
  async fetch(request) {
    const path = new URL(request.url).pathname;
    if(path==="/fixture/lose-reply"){this.loseReply=true;return new Response(null,{status:204});}
    if(path==="/fixture/drop-write"){this.dropWrite=true;return new Response(null,{status:204});}
    if(path==="/fixture/backup" || path==="/fixture/restore"){
      await this.ready;
      const key="fixture/pi/"+this.state.id.toString()+"/"+(new URL(request.url).searchParams.get("point")??"initial");
      if(path.endsWith("/backup"))await this.env.RECOVERY.put(key,JSON.stringify(await backupPi(this.state.storage)));
      else {
        restorePi(this.state.storage,await (await this.env.RECOVERY.get(key)).json());
        await this.state.storage.sync();
        this.state.abort("Restore isolated Pi history");
      }
      return new Response(null,{status:204});
    }
    if(path==="/fixture/tool-observations")return Response.json(this.observations??[]);
    if(path==="/fixture/pause-decision"){
      this.decision=Promise.withResolvers();
      return new Response(null,{status:204});
    }
    if(path==="/fixture/decision-ready")return Response.json(!!this.decision?.ready);
    if(path==="/fixture/continue-decision"){
      this.decision.resolve();
      this.decision=undefined;
      return new Response(null,{status:204});
    }
    if(path==="/fixture/revoke-after-cancel"){
      this.revokeAfterCancel=(await request.json()).sessionId;
      return new Response(null,{status:204});
    }
    if(path==="/fixture/revoke-session"){
      const {sessionId}=await request.json();
      const key="fixture-session:"+sessionId;
      const session=await this.state.storage.get(key);
      if(!session)return new Response(null,{status:404});
      await this.state.storage.put(key,{...session,status:"revoked"});
      return new Response(null,{status:204});
    }
    if (path==="/fixture/model-count") return Response.json(this.faux.state.callCount);
    if (path==="/fixture/responses") {
      await this.ready;
      const steps=await request.json();
      this.faux.setResponses(steps.map(step=>step.followUp ? transcript=>followUpModel(transcript,this.decision,item=>(this.observations??=[]).push(item)) : step.verifyMaterials ? transcript=>{
        const content=transcript.messages.filter(m=>m.role==="user").at(-1)?.content;
        const match=Array.isArray(content) && content.some(p=>p.type==="text" && p.text.includes(step.verifyMaterials.text)) &&
          content.some(p=>p.type==="image" && p.data===step.verifyMaterials.png && p.mimeType==="image/png");
        return fauxAssistantMessage(match?"收到文件内容与原图":"附件内容缺失");
      } : step.verifyToolAnswer ? transcript=>{
        const result=transcript.messages.filter(m=>m.role==="toolResult" && m.toolName==="ask_user");
        const valid=result.length===1 && result[0].toolCallId===step.callId && result[0].content.some(p=>p.type==="text" && p.text.includes(step.verifyToolAnswer));
        return fauxAssistantMessage(valid?"Received the original tool result":"Missing original tool result");
      } : step.tool || step.tools ?
        fauxAssistantMessage((step.tools ?? [step]).map(call=>fauxToolCall(call.tool,call.args,{id:call.callId})),{stopReason:"toolUse"}) :
        step.gatedText ? async ()=>{await this.hold.promise;return fauxAssistantMessage(step.gatedText);} :
        step.gatedError ? async ()=>{await this.hold.promise; return fauxAssistantMessage("",{stopReason:"error",errorMessage:"Fixture provider declined"});} :
        step.error ? fauxAssistantMessage("",{stopReason:"error",errorMessage:"Fixture provider declined"}) : fauxAssistantMessage(step.text)));
      return new Response(null,{status:204});
    }
    if (path==="/fixture/hold-receipt") {
      this.receiptGate=Promise.withResolvers();
      return new Response(null,{status:204});
    }
    if (path==="/fixture/release-receipt") {
      this.receiptGate.resolve();
      this.receiptGate=undefined;
      return new Response(null,{status:204});
    }
    if (path === "/fixture/instance") return Response.json(this.instance);
    if (path === "/fixture/hold-failure") {
      this.hold = Promise.withResolvers();
      return new Response(null,{status:204});
    }
    if (path === "/fixture/release") {
      this.hold.resolve();
      return new Response(null,{status:204});
    }
    if (path === "/fixture/slow-reply") {
      this.slow = true;
      return new Response(null,{status:204});
    }
    if (path === "/fixture/restart") {
      await this.state.storage.sync();
      this.state.abort("Acceptance restart");
    }
    if (path === "/fixture/expire-draft-materials") {
      const clock = Date.now;
      const expiry = clock() + 25 * 60 * 60 * 1000;
      try {
        Date.now = () => expiry;
        await this.alarm();
      } finally {
        Date.now = clock;
      }
      return new Response(null,{status:204});
    }
    const sid=request.headers.get("x-workspace-session"),researcher=request.headers.get("x-workspace-researcher");
    if(sid && researcher && !await this.state.storage.get("fixture-session:"+sid)){
      const userId=await this.env.DB.prepare("SELECT workos_subject FROM researchers WHERE id=?").bind(researcher).first("workos_subject");
      await this.state.storage.put("fixture-session:"+sid,{id:sid,userId,status:"active",endedAt:null,expiresAt:Date.now()+600000});
    }
    return super.fetch(request);
  }
  agent() {
    const model = fauxProvider(this.env.SIMULATE_STREAMING===false?{tokenSize:{min:128,max:128}}:{tokensPerSecond:48,tokenSize:{min:1,max:1}});
    this.faux = model;
    model.setResponses(Array.from({length:24},() => async () => {
      if (this.hold) {
        await this.hold.promise;
        this.hold = undefined;
        return fauxAssistantMessage("",{stopReason:"error",errorMessage:"Fixture provider declined"});
      }
      return fauxAssistantMessage(this.slow ? "A streamed response for restart verification. ".repeat(45) : "回复已保存。");
    }));
    const models = createModels();
    models.setProvider(model.provider);
    return {models,model:{provider:"faux",modelId:"faux-1"}};
  }
}
export default {fetch(request,env) {
  const name = request.headers.get("x-fixture-object");
  return env.WORKSPACES.get(env.WORKSPACES.idFromName(name)).fetch(request);
}};
