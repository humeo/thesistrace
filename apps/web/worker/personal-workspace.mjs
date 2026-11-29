import {capturePiPage,captureOrigin,eventProof,repairCompletion} from "./pi-recovery.mjs";
import {restoreControl} from "./recovery-records.mjs";
import {requireOpen} from "./recovery-records.mjs";
import { BACKGROUND_CONTEXT as context } from "@earendil-works/chord/context";
import { createModels } from "@earendil-works/pi-ai/models";
import { openaiProvider } from "@earendil-works/pi-ai/providers/openai";
import { ConversationBusy, ConversationIdle, createRegistry, Harness } from "@earendil-works/pi-durable";
import { openDurableObjectSqliteStorage } from "@earendil-works/pi-durable/storage/sqlite/cloudflare";
import {WorkOS} from "@workos-inc/node";
import { Hono } from "hono";
import { z } from "zod/v3";
import { Conversations, projectInstructions } from "./conversations.mjs";
import { chatResearch, receiveCompletion } from "./chat-research.mjs";
import { callChatTool } from "./research-mcp.mjs";
import { ResearchError } from "./errors.mjs";
import { bootstrap, readResult, reportReferences } from "./reports.mjs";
import {factorBacktestSource} from "./factor-backtest.mjs";
import {answerQuestion} from "./user-questions.mjs";
import {sha256} from "./sha256.mjs";

const title = z.object({title:z.string().trim().min(1).max(160)}).strict();
const input = z.object({request_id:z.string().uuid(),text:z.string().trim().min(1).max(32000),
  delivery:z.enum(["message","followUp","steer"]).optional()}).strict();
const requestId = z.object({request_id:z.string().uuid()}).strict();
const instructions = z.object({instructions:z.string().trim().max(16000)}).strict();
const queueItem = z.object({id:z.number().int().positive().safe()}).strict();
const resultRef = z.string().min(1).max(128).regex(/^[a-zA-Z0-9][a-zA-Z0-9._~-]*$/);
const attach = z.object({result_ref:resultRef}).strict();
const card = attach.extend({experiment_id:resultRef,research_kind:z.enum(["factor_evaluation","strategy_backtest"])});
const prepare = attach.extend({request_id:z.string().uuid()});
const questionAnswer=z.object({option_ids:z.array(z.string().min(1).max(128)).max(8).optional(),text:z.string().max(4096).optional()}).strict();
const prefix = "/api/workspace";
async function body(c,schema) {
  const parsed = schema.safeParse(await c.req.json().catch(() => null));
  if (!parsed.success) throw new ResearchError("INVALID_INPUT","Invalid workspace input");
  return parsed.data;
}

export function mountWorkspace(app) {
  app.get(prefix+"/report-references",async c=>c.json(await reportReferences(c.env,c.get("actor"),c.req.query("cursor"))));
  app.get(prefix+"/recovery/inputs/:id",async c=>{
    const actor=c.get("actor");
    if(!actor.owner || !actor.sessionId)throw new ResearchError("FORBIDDEN","Only the owner can inspect chat inputs");
    const inputId=c.req.param("id");
    const {results}=await c.env.DB.prepare(`SELECT c.call_id,c.request_id,c.operation,c.response FROM restored_chat_inputs c JOIN researchers u ON u.id=c.researcher_id
      WHERE u.workos_subject=? AND c.input_id=? ORDER BY c.conversation_id,c.call_id`).bind(actor.subject,inputId).all();
    if(!results.length)throw new ResearchError("NOT_FOUND","Recovered chat input was not found");
    return c.json({input_id:inputId,calls:results.map(({response,...call})=>({...call,status:response?"confirmed":"awaiting_reconciliation",
      receipt:response?JSON.parse(response).structuredContent:null}))});
  });
  app.get(prefix+"/recovery/requests/:id",async c=>{
    const actor=c.get("actor");if(!actor.owner || !actor.sessionId)throw new ResearchError("FORBIDDEN","Only the research owner can inspect a chat receipt");
    const requestId=c.req.param("id");
    const row=await c.env.DB.prepare(`SELECT c.operation,c.response FROM restored_chat_inputs c JOIN researchers u ON u.id=c.researcher_id
      WHERE u.workos_subject=? AND c.request_id=?`).bind(actor.subject,requestId).first();
    if(!row)throw new ResearchError("NOT_FOUND","Recovered tool call was not found");
    return c.json({request_id:requestId,operation:row.operation,status:row.response?"confirmed":"awaiting_reconciliation",
      receipt:row.response?JSON.parse(row.response).structuredContent:null});
  });
  app.all(prefix + "/*",async c => {
    if (!/^\/api\/workspace\/(?:projects(?:\/|$)|conversations$)/.test(c.req.path)) return c.body(null,404);
    const actor = c.get("actor");
    const known = await c.env.DB.prepare("SELECT id FROM researchers WHERE workos_subject=?").bind(actor.subject).first("id");
    const researcher = known ?? (await bootstrap(c.env,actor.subject)).researcher_id;
    const stub = c.env.WORKSPACES.get(c.env.WORKSPACES.idFromName(researcher));
    const url = new URL(c.req.url);
    url.pathname = url.pathname.slice(prefix.length);
    if(!actor.sessionId)return c.body(null,401);
    const options = {method:c.req.method,headers:{"x-workspace-researcher":researcher,"x-workspace-session":actor.sessionId}};
    if (url.pathname.endsWith("/live")) {
      if (c.req.header("Upgrade")?.toLowerCase() !== "websocket") return c.body(null,426);
      if (c.req.header("Origin") !== c.env.THESISTRACE_PUBLIC_ORIGIN) return c.body(null,403);
      options.headers.Upgrade = "websocket";
      options.headers["x-workspace-expires"] = String(actor.expiresAt);
    }
    if(c.req.method==="POST" && url.pathname.endsWith("/factor-backtests")){
      const {request_id,result_ref}=await body(c,prepare);
      const source=await factorBacktestSource(c.env,actor,result_ref);
      options.body=JSON.stringify({request_id,source});
    }else if (c.req.method === "POST" && url.pathname.endsWith("/reports")) {
      const {result_ref} = await body(c,attach);
      const report = await readResult(c.env,actor,{result_ref});
      if (report.owner.kind !== "experiment") throw new ResearchError("INVALID_INPUT","Choose an experiment report");
      options.body = JSON.stringify({result_ref,experiment_id:report.owner.experiment_id,research_kind:report.kind});
    } else if (c.req.method === "POST") {
      options.body = await c.req.text();
    }
    return stub.fetch(new Request(url,options));
  });
}

const api = new Hono();
const service = c => c.env.workspace.conversations;
const thread = "/projects/:project/conversations/:id";
async function measureOpenAIRegion() {
  const measured_at_utc = new Date().toISOString();
  try {
    const response = await fetch("https://api.openai.com/cdn-cgi/trace", {
      method: "GET", redirect: "manual", signal: AbortSignal.timeout(15000),
    });
    if (!response.ok) return {state:"failed", http:response.status};
    const trace = Object.fromEntries((await response.text()).trim().split(/\r?\n/).map(line => line.split("=",2)));
    if (trace.h !== "api.openai.com" || !/^(?:[A-Z]{2}|T1)$/.test(trace.loc) || !/^[A-Z]{3}$/.test(trace.colo)) {
      return {state:"invalid_trace", http:response.status};
    }
    return {state:"complete", http:response.status, host:trace.h, country:trace.loc, colo:trace.colo, measured_at_utc,
      shared_worker_address:trace.ip === "2a06:98c0:3600::103"};
  } catch {
    return {state:"fetch_failed", measured_at_utc};
  }
}
api.on(["GET","POST"],"/projects/standalone/diagnostics/openai-region-recheck",async c => {
  const workspace = c.env.workspace;
  const researcher = c.req.header("x-workspace-researcher");
  if (!researcher || !c.req.header("x-workspace-session") ||
    await sha256(new TextEncoder().encode(researcher)) !== "71979c9d7bc664cf695cfda0396d32e5260cb329041972bccc2cf5532674a455") return c.notFound();
  c.header("Cache-Control","no-store");
  if (c.req.method === "POST") workspace.openaiRegionSample ??= measureOpenAIRegion();
  const result = workspace.openaiRegionSample ? await workspace.openaiRegionSample : {state:"ready"};
  return c.json({object_id:workspace.state.id.toString(), ...result});
});
api.post("/events",async c=>c.json(await receiveCompletion(c.env.workspace,await c.req.json(),context),202));
api.get("/projects",async c => c.json({items:await service(c).list()}));
api.get("/conversations",async c => c.json({items:await service(c).allConversations()}));
api.post("/projects",async c => c.json(await service(c).createProject((await body(c,title)).title),201));
api.get("/projects/:project",async c => c.json(await service(c).project(c.req.param("project"))));
api.post("/projects/:project/instructions",async c => c.json(await service(c).setInstructions(c.req.param("project"),(await body(c,instructions)).instructions)));
api.post("/projects/:project/conversations",async c => {
  const input=await body(c,title.partial().extend({request_id:z.string().uuid().optional()}));
  return c.json(await service(c).createConversation(c.req.param("project"),input.title,undefined,input.request_id),201);
});
api.get(thread,async c => {
  const before = c.req.query("before");
  if (before !== undefined && (!/^[1-9][0-9]*$/.test(before) || !Number.isSafeInteger(Number(before)))) {
    throw new ResearchError("INVALID_INPUT","Invalid message boundary");
  }
  return c.json(await service(c).history(c.req.param("project"),c.req.param("id"),Number(before)));
});
api.post(thread + "/messages",async c => {
  const value = await body(c,input);
  const workspace = c.env.workspace;
  await workspace.arm();
  const receipt = await service(c).submit(c.req.param("project"),c.req.param("id"),value,c.req.header("x-workspace-session"));
  workspace.state.waitUntil(workspace.harness.waitForIdle(context));
  return c.json(receipt,202);
});
api.get(thread + "/live",async c => {
  const workspace = c.env.workspace;
  const expiresAt = Number(c.req.header("x-workspace-expires")) * 1000;
  if (c.req.header("Upgrade")?.toLowerCase() !== "websocket") return c.body(null,426);
  if (!Number.isFinite(expiresAt) || expiresAt <= Date.now()) return c.body(null,401);
  return workspace.watchConversation(c.req.param("project"),c.req.param("id"),expiresAt);
});
api.post(thread + "/title",async c => c.json(await service(c).rename(c.req.param("project"),c.req.param("id"),(await body(c,title)).title)));
api.delete(thread,async c=>{
  await service(c).remove(c.req.param("project"),c.req.param("id"));
  return c.body(null,204);
});
api.post(thread + "/read",async c => {
  const {id:entry}=await body(c,queueItem);
  await service(c).markRead(c.req.param("project"),c.req.param("id"),entry);
  return c.body(null,204);
});
api.post(thread + "/stop",async c => {
  await c.env.workspace.arm();
  return c.json(await service(c).stop(c.req.param("project"),c.req.param("id")));
});
api.post(thread + "/continue",async c => {
  const {request_id} = await body(c,requestId);
  await c.env.workspace.arm();
  return c.json(await service(c).continue(c.req.param("project"),c.req.param("id"),request_id),202);
});
api.post(thread + "/queue/:action",async c => {
  const action = c.req.param("action");
  if (action !== "steer" && action !== "withdraw") return c.body(null,404);
  const {id} = await body(c,queueItem);
  const operation = action === "steer" ? "steerQueued" : "withdraw";
  await service(c)[operation](c.req.param("project"),c.req.param("id"),id);
  return c.body(null,204);
});
api.post(thread + "/reports",async c => c.json(await service(c).reference(c.req.param("project"),c.req.param("id"),await body(c,card)),201));
api.post(thread+"/questions/:question/answer",async c=>{
  const input=await body(c,questionAnswer);
  return c.json(await answerQuestion(c.env.workspace,c.req.param("project"),c.req.param("id"),c.req.param("question"),input,c.req.header("x-workspace-session")),202);
});
for(const route of ["/projects/:project/factor-backtests",thread+"/factor-backtests"]){
  api.post(route,async c=>{
    const {request_id,source}=await c.req.json();
    return c.json(await service(c).prepareBacktest(c.req.param("project"),c.req.param("id")??null,request_id,source),201);
  });
}
api.onError((error,c) => {
  if (error instanceof ConversationIdle || error instanceof ConversationBusy) {
    error = new ResearchError("STATE_CONFLICT",error instanceof ConversationIdle ?
      "The current task has already ended" : "Choose Follow Up or Steer while the conversation is running");
  }
  if (error instanceof ResearchError) return c.json(error.body,error.status);
  return c.json({error:{code:"TEMPORARILY_UNAVAILABLE",message:"Conversation unavailable",retryable:true}},503);
});

export class PersonalWorkspace {
  constructor(state,env) {
    this.state = state;
    this.env = env;
    this.ready = state.blockConcurrencyWhile(async () => {
      await this.arm();
      const storage = await openDurableObjectSqliteStorage(state.storage);
      this.piStorage=storage;
      const {models,model} = this.agent(env);
      const registry = createRegistry();
      const research = chatResearch(this);
      registry.install({...research,sections:[projectInstructions]});
      const onWake=wake=>void this.schedule(wake).catch(()=>state.abort("Unable to persist Pi wake time"));
      this.harness = await Harness.open(storage,{models,registry,onWake},context);
      this.conversations = new Conversations(this.harness,model);
      await this.schedule(this.harness.wake());
      await this.resumeIfOpen();
    });
  }
  agent(env) {
    const models = createModels({authContext:{
      env:async name => name === "OPENAI_API_KEY" ? env.THESISTRACE_AGENT_OPENAI_API_KEY : undefined,
      fileExists:async () => false,
    }});
    models.setProvider(openaiProvider());
    return {models,model:{provider:"openai",modelId:env.THESISTRACE_CHAT_MODEL}};
  }
  listSessions(subject,options){
    this.workos??=new WorkOS({apiKey:this.env.WORKOS_API_KEY,clientId:this.env.WORKOS_CLIENT_ID});
    return this.workos.userManagement.listSessions(subject,options);
  }
  callResearch(actor,name,args) {
    return callChatTool(this.env,actor,name,args);
  }
  async arm() {
    const at = Date.now()+60_000;
    const scheduled = await this.state.storage.getAlarm();
    if (scheduled === null || scheduled > at) await this.state.storage.setAlarm(at);
  }
  async schedule(wake){
    const heartbeat=wake.active?Date.now()+60_000:Infinity;
    const at=Math.min(heartbeat,wake.at??Infinity);
    if(Number.isFinite(at))await this.state.storage.setAlarm(at);
    else await this.state.storage.deleteAlarm();
  }
  async resumeIfOpen(){
    try{await requireOpen(this.env);}catch(error){
      if(!(error instanceof ResearchError))throw error;
      await this.arm();return false;
    }
    const owner=await this.state.storage.get("researcher");
    if(owner && await this.env.DB.prepare("SELECT 1 FROM recovery_pi_holds WHERE researcher_id=?").bind(owner).first()){await this.arm();return false;}
    this.harness.resume();return true;
  }
  async alarm() {
    await this.ready;
    await this.arm();
    if(!await this.resumeIfOpen())return;
    await this.schedule(this.harness.wake());
  }
  async watchConversation(project,id,expiresAt) {
    const chat = await this.conversations.find(project,id);
    const watch = await chat.watch(context);
    const [client,server] = Object.values(new WebSocketPair());
    server.accept();
    let previous;
    const timer = setTimeout(()=>server.close(1008,"Session expired"),Math.max(0,expiresAt-Date.now()));
    const cleanup = () => {
      clearTimeout(timer);
      void watch.stop();
    };
    server.addEventListener("close",cleanup);
    server.addEventListener("error",cleanup);
    const publish = async () => {
      if (server.readyState !== WebSocket.OPEN) return;
      if (Date.now() >= expiresAt) {
        server.close(1008,"Session expired");
        return;
      }
      // Project the watch through the same public view as the history endpoint.
      // Pi's raw documents also contain private tool and provider state.
      const next = JSON.stringify(await this.conversations.history(project,id));
      if (next !== previous && server.readyState === WebSocket.OPEN) server.send(next);
      previous = next;
    };
    try {
      await publish();
      watch.start(async change => {
        if (change.kind === "value") await publish();
      });
    } catch (error) {
      cleanup();
      server.close(1011,"Conversation unavailable");
      throw error;
    }
    void watch.closed.then(reason => {
      if (reason.kind !== "stopped" && server.readyState === WebSocket.OPEN) {
        server.close(1011,"Conversation unavailable");
      }
    });
    return new Response(null,{status:101,webSocket:client});
  }
  async fetch(request) {
    await this.ready;
    const researcher = request.headers.get("x-workspace-researcher");
    if (!researcher || !this.env.WORKSPACES.idFromName(researcher).equals(this.state.id)) return new Response(null,{status:403});
    this.researcher ??= await this.state.storage.get("researcher");
    if (!this.researcher) {
      await this.state.storage.put("researcher",researcher);
      this.researcher = researcher;
    }
    const path=new URL(request.url).pathname;
    if(path.startsWith("/maintenance/")){
      const marker=await this.env.RECOVERY.get(restoreControl),phase=marker && (await marker.json()).phase;
      const input=await request.json();
      if(phase==="capture" && path==="/maintenance/calls")return Response.json(await capturePiPage(this,researcher,input.cursor));
      if(phase==="capture" && path==="/maintenance/origin")return Response.json(await captureOrigin(this,input.request_id));
      if(phase==="capture" && path==="/maintenance/event")return Response.json(await eventProof(this,input.event));
      if(["verify_pages","verify_facts"].includes(phase) && path==="/maintenance/complete"){
        return Response.json(await repairCompletion(this,input));
      }
      return new Response(null,{status:403});
    }
    if(await this.env.DB.prepare("SELECT 1 FROM recovery_pi_holds WHERE researcher_id=?").bind(researcher).first())
      return Response.json({error:{code:"TEMPORARILY_UNAVAILABLE",message:"Restored conversation tasks require reconciliation",retryable:true}},{status:503});
    return api.fetch(request,{workspace:this});
  }
}
