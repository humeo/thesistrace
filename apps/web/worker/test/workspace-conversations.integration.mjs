import assert from "node:assert/strict";
import { test } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { createTestHarness } from "wrangler";
import { Hono } from "hono";
import { mountLogin } from "../identity.mjs";
import { workspaceClient } from "./workspace-client.mjs";
import { loadMomentumReport, publishMomentumFixture } from "./momentum-fixture.mjs";

test("a researcher's projects, independent Pi transcripts and report references survive a new device and object eviction",async t => {
  const root = fileURLToPath(new URL("../../",import.meta.url));
  const harness = createTestHarness({root,workers:[{config:{
    name:"pi-workspace-acceptance",main:"worker/test/pi-worker-fixture.mjs",compatibility_date:"2026-11-19",
    compatibility_flags:["nodejs_compat"],durable_objects:{bindings:[{name:"WORKSPACES",class_name:"TestWorkspace"}]},
    migrations:[{tag:"v1",new_sqlite_classes:["TestWorkspace"]}],
  }}]});
  await harness.listen();
  t.after(() => harness.close());
  const runtime = harness.getWorker();
  const {env,rest,restFor,subject,account} = await workspaceClient(t);
  let dispatchError;
  env.WORKSPACES = { idFromName:name => name, get:name => ({async fetch(request) {
    const headers = new Headers(request.headers);
    headers.set("x-fixture-object",name);
    try {
      return await runtime.fetch(request.url,{method:request.method,headers:Object.fromEntries(headers),
        ...(request.body && {body:await request.text()})});
    } catch (error) {
      dispatchError = error;
      throw error;
    }
  }}) };
  const device = await restFor(subject);
  const other = await restFor("user_unrelated");
  const fixture = await loadMomentumReport();
  await publishMomentumFixture(env,account.researcher_id,fixture);
  const {result_ref,owner:{experiment_id}} = fixture.manifest;
  const endpoint = "/api/workspace/projects";
  const send = async (browser,path,value) => {
    const response = await browser(path,value === undefined ? {} : {method:"POST",body:JSON.stringify(value)});
    const entity = await response.json();
    assert.ok(response.ok,dispatchError?.stack ?? JSON.stringify(entity));
    return entity;
  };
  const a = await send(rest,endpoint,{title:"动量"});
  const b = await send(rest,endpoint,{title:"低波"});
  const threads = project => endpoint + "/" + project.id + "/conversations";
  const one = await send(rest,threads(a),{title:"全期评估"});
  const two = await send(rest,threads(a),{title:"上半年"});
  const three = await send(rest,threads(b),{title:"交叉引用"});
  const first = threads(a) + "/" + one.id, second = threads(a) + "/" + two.id;
  const input = {request_id:crypto.randomUUID(),text:"给我解释动量"};
  const accepted = await send(rest, first + "/messages",input);
  assert.deepEqual(await send(device, first + "/messages",input),accepted);
  await send(rest, second + "/messages",{request_id:crypto.randomUUID(),text:"讨论半年度评估"});
  for (const thread of [first,first,second,threads(b) + "/" + three.id]) {
    assert.equal((await send(rest,thread + "/reports",{result_ref})).result_ref,result_ref);
  }
  const projects = await send(device,endpoint);
  assert.deepEqual(projects.items.map(p=>p.id),[a.id,b.id]);
  for (const project of [a,b]) {
    assert.deepEqual((await send(device,endpoint + "/" + project.id)).reports,[{experiment_id,result_ref}]);
  }
  for (const path of [first,second]) {
    const deadline = Date.now()+15_000;
    let history;
    do {
      history = await send(device,path);
      if (!history.running && history.messages.some(m=>m.kind==="assistant")) break;
      await delay(25);
    } while (Date.now()<deadline);
    assert.ok(history.messages.some(m=>m.kind==="assistant" && m.text.trim()),JSON.stringify(history));
  }
  const control = path => runtime.fetch("https://fixture.invalid/fixture/" + path,
    {headers:{"x-fixture-object":account.researcher_id}});
  async function until(path,condition) {
    const deadline = Date.now()+10_000;
    let history;
    do {
      history = await send(device,path);
      if (condition(history)) return history;
      await delay(30);
    } while (Date.now()<deadline);
    assert.fail("Expected conversation transition, last history: " + JSON.stringify(history).slice(0,800));
  }
  const makeInput = text => ({request_id:crypto.randomUUID(),text});
  await control("hold-failure");
  await send(rest,second + "/messages",makeInput("第一次回答会失败"));
  await until(second,h=>h.running);
  await send(device,second + "/messages",makeInput("仍然排队的问题"));
  assert.equal((await send(device,second)).queued?.[0]?.text,"仍然排队的问题");
  await control("release");
  const failed = await until(second,h => !h.running);
  assert.equal(failed.messages.find(item=>item.text==="第一次回答会失败")?.failure,"model_error");
  assert.equal(failed.queued[0].text,"仍然排队的问题");
  await send(rest,second + "/messages",makeInput("继续讨论"));
  await until(second,h=>!h.running && !h.queued.length);
  await control("slow-reply");
  await send(rest,first + "/messages",makeInput("中途重连"));
  const interruptedReply = await until(first,h=>h.running && h.partial.length>0);
  const instance = await (await control("instance")).json();
  const interrupted = await control("restart").then(response => !response.ok,() => true);
  assert.equal(interrupted,true);
  assert.notEqual(await (await control("instance")).json(),instance);
  const history = await until(first,h=>!h.running);
  assert.deepEqual(history.messages.filter(m=>m.kind==="user").map(m=>m.text),[input.text,"中途重连"]);
  assert.equal(history.messages.filter(m=>m.kind==="assistant").length,2);
  assert.ok(!history.messages.some(m=>m.text===interruptedReply.partial));
  assert.deepEqual(history.messages.filter(m=>m.kind==="report").map(m=>m.result_ref),[result_ref,result_ref]);
  assert.equal((await send(device,second)).messages.filter(m=>m.kind==="user")[0].text,"讨论半年度评估");
  assert.deepEqual((await send(other,endpoint)).items,[]);
  assert.equal((await other(first)).status,404);
  assert.equal((await other("/api/results/" + result_ref)).status,404);
  assert.equal((await device("/api/results/" + result_ref)).status,200);
  assert.equal((await runtime.listDurableObjectIds("TestWorkspace")).length,2);
  const followupVersion = structuredClone(fixture);
  const newer = "R2";
  for (const document of [followupVersion.manifest,followupVersion.daily,followupVersion.summary]) document.result_ref = newer;
  await publishMomentumFixture(env,account.researcher_id,followupVersion);
  if (process.env.THESISTRACE_TEST_DESKTOP === "1") {
    const {checkWorkspaceDesktop} = await import("./workspace-desktop.mjs");
    await checkWorkspaceDesktop(t,rest,device,result_ref,newer);
  }
  await send(rest,second + "/reports",{result_ref:newer});
  assert.deepEqual((await send(device,endpoint + "/" + a.id)).reports,[{experiment_id,result_ref:newer}]);
  assert.ok((await send(device,first)).messages.filter(m=>m.kind==="report").every(m=>m.result_ref===result_ref));
  assert.equal((await device("/api/results/" + result_ref)).status,200);
  await env.DB.prepare("DELETE FROM published_results WHERE result_ref=?").bind(result_ref).run();
  assert.equal((await device("/api/results/" + result_ref)).status,404);
  assert.equal((await device("/api/results/" + newer)).status,200);
});

test("AuthKit receives the original workspace path for a returning device",async () => {
  const app = new Hono();
  let requested;
  mountLogin(app,()=>({async createSignIn(_context,{returnPathname}) {
    requested = returnPathname;
    return {url:"https://tenant.authkit.app/",headers:{}};
  }}));
  const response = await app.request("/auth/login?page=workspace&project=P1&chat=C2&attach=R1");
  assert.equal(response.status,302);
  assert.equal(requested,"/workspace?project=P1&chat=C2&attach=R1");
});
