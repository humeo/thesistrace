import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {setTimeout as delay} from "node:timers/promises";
import {test} from "node:test";
import app from "../index.mjs";
import {deliverDue} from "../completion-events.mjs";
import {personalWorkspaceClient} from "./personal-workspace-client.mjs";
import {publishRunFixture} from "./admission-fixture.mjs";
import {stageMomentumAttempt} from "./momentum-fixture.mjs";

test("a Pi research tool returns its receipt immediately and admits each terminal event to its originating conversation once",async t=>{
  const {env,rest,restFor,subject,clientFor,runtime,account}=await personalWorkspaceClient(t);
  const {input}=await publishRunFixture(env);
  const {request_id,...args}=input;
  const browser=await restFor(subject);
  const outsider=await restFor("user_other");
  async function api(device,path,value) {
    const response=await device(path,value===undefined?{}:{method:"POST",body:JSON.stringify(value)});
    const object=await response.json();
    assert.ok(response.ok,JSON.stringify(object));
    return object;
  }
  const projects="/api/workspace/projects";
  const project=await api(rest,projects,{title:"动量"});
  const chats=projects+"/"+project.id+"/conversations";
  const origin=chats+"/"+(await api(rest,chats,{title:"原始讨论"})).id;
  const elsewhere=chats+"/"+(await api(rest,chats,{title:"参考讨论"})).id;
  const scripts=async steps=>{
    const reply=await runtime.fetch("https://fixture.invalid/fixture/responses",{method:"POST",body:JSON.stringify(steps),
      headers:{"x-fixture-object":account.researcher_id}});
    assert.equal(reply.status,204);
  };
  const send=text=>api(rest,origin+"/messages",{request_id:crypto.randomUUID(),text});
  async function after(condition) {
    const deadline=Date.now()+15000;
    let history;
    do {
      history=await api(browser,origin);
      if(condition(history)) return history;
      await delay(30);
    } while(Date.now()<deadline);
    assert.fail("Conversation did not advance: "+JSON.stringify(history).slice(-2000));
  }
  const count=()=>env.DB.prepare("SELECT count(*) AS n FROM experiments").first("n");
  const control=path=>runtime.fetch("https://fixture.invalid/fixture/"+path,{headers:{"x-fixture-object":account.researcher_id}});
  const receipts=h=>h.messages.filter(m=>m.kind==="experiment" && m.state==="queued");
  await scripts([{text:"按日对股票排序后检验与后续收益的相关性。"}]);
  await send("解释一下因子研究方法");
  await after(h=>!h.running && h.messages.some(m=>m.kind==="assistant"));
  assert.equal(await count(),0);
  async function experiment(peers=[]) {
    const before=receipts(await api(browser,origin)).length;
    const total=await count();
    const calls=await (await control("model-count")).json();
    await scripts([{tools:[...peers,{tool:"run_experiment",args}]}]);
    await send("请运行这次动量评估。");
    const history=await after(h=>!h.running && receipts(h).length===before+1);
    assert.equal(await count(),total+1);
    assert.equal(await (await control("model-count")).json(),calls+1);
    const row=receipts(history).at(-1);
    assert.equal(row.surface.elements[row.surface.root].type,"Experiment");
    return row.experiment_id;
  }
  const machineToken=crypto.randomUUID();
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256) VALUES(?,?)")
    .bind("test-node",createHash("sha256").update(machineToken).digest("hex")).run();
  const machine=(path,value)=>app.fetch(new Request("https://product.example/internal/compute/"+path,{
    method:"POST",headers:{Authorization:"Bearer "+machineToken},...(value && {body:JSON.stringify(value)})}),env);
  const id=await experiment();
  const claim=await (await machine("claim")).json();
  assert.equal(claim.experiment_id,id);
  const watch=process.env.THESISTRACE_TEST_DESKTOP==="1" ?
    await (await import("./workspace-desktop.mjs")).watchCompletionDesktop(t,browser,project.id,origin.split("/").at(-1),id,input,claim.frozen.run.data_ref) : null;
  assert.equal((await api(rest,"/api/experiments/"+id)).state,"running");
  const resultRef=await stageMomentumAttempt(env.REPORTS,claim);
  await scripts([{text:"实验已经完成，可以打开报告。"}]);
  const objects=env.WORKSPACES;
  let deliveries=0;
  env.WORKSPACES={idFromName:name=>objects.idFromName(name),get:key=>({async fetch(req) {
    if(new URL(req.url).pathname!=="/events") return objects.get(key).fetch(req);
    deliveries++;
    if(deliveries===1) throw new Error("Dropped before delivery");
    const accepted=await objects.get(key).fetch(req);
    if(deliveries===2) throw new Error("Dropped after durable acceptance");
    return accepted;
  }})};
  const publish=await machine("experiments/"+id+"/leases/"+claim.lease_id+"/publish");
  assert.equal(publish.status,200,await publish.clone().text());
  const eventId="experiment.finished."+id;
  const delivery=()=>env.DB.prepare("SELECT * FROM research_events WHERE event_id=?").bind(eventId).first();
  assert.equal((await delivery()).delivered_at,null);
  for(const n of [2,3]) {
    await env.DB.prepare("UPDATE research_events SET next_delivery=0 WHERE event_id=?").bind(eventId).run();
    await deliverDue(env);
    assert.equal(deliveries,n);
  }
  assert.ok((await delivery()).delivered_at);
  const success=await after(h=>!h.running && h.messages.some(m=>m.kind==="experiment" && m.state==="succeeded"));
  assert.deepEqual(success.messages.filter(m=>m.state==="succeeded").map(m=>m.result_ref),[resultRef]);
  assert.equal(receipts(success).find(row=>row.experiment_id===id).result_ref,resultRef);
  assert.equal((await api(browser,elsewhere)).messages.length,0);
  await api(browser,elsewhere+"/reports",{result_ref:resultRef});
  if(watch) await watch(resultRef);
  assert.equal((await outsider(origin)).status,404);
  const client=await clientFor(subject,"research:read research:execute research:cancel");
  const call=async(name,args)=>(await client.callTool({name,arguments:args})).structuredContent;
  assert.equal((await call("read_result",{result_ref:resultRef,table:"factor_summary"})).rows[0].values.value,
    (await api(browser,"/api/results/"+resultRef+"/tables/factor_summary")).rows[0].values.value);
  const failId=await experiment();
  const failLease=await(await machine("claim")).json();
  await scripts([{text:"它衡量因子排序与后续收益排序之间的关系。"}]);
  await send("Rank IC 是什么？");
  await after(h=>!h.running && h.messages.some(m=>m.text==="它衡量因子排序与后续收益排序之间的关系。"));
  assert.equal((await api(rest,"/api/experiments/"+failId)).state,"running");
  await scripts([{text:"执行器报告了失败。"}]);
  assert.equal((await machine("experiments/"+failId+"/leases/"+failLease.lease_id+"/fail",{reason:"CALCULATION_FAILED"})).status,204);
  await after(h=>!h.running && h.messages.some(m=>m.experiment_id===failId && m.state==="failed"));
  const cancelId=await experiment();
  await scripts([{text:"取消已生效。"}]);
  const cancelKey=crypto.randomUUID();
  const cancelled=await api(browser,"/api/experiments/"+cancelId+"/cancel",{request_id:cancelKey});
  assert.equal(cancelled.state,"cancelling");
  assert.deepEqual(await call("cancel_experiment",{id:cancelId,request_id:cancelKey}),{...cancelled,replayed:true});
  await after(h=>!h.running && h.messages.some(m=>m.experiment_id===cancelId && m.state==="cancelled"));
  const external=await call("run_experiment",{...args,request_id:crypto.randomUUID()});
  await call("cancel_experiment",{id:external.experiment_id,request_id:crypto.randomUUID()});
  assert.equal(await env.DB.prepare("SELECT COUNT(*) n FROM research_events").first("n"),3);
  assert.equal((await rest("/api/workspace/events",{method:"POST",body:"{}"})).status,404);
  await control("hold-receipt");
  await scripts([{tool:"run_experiment",args},{text:"收到完成事件。"}]);
  await send("再评估一次");
  const deadline=Date.now()+12_000;
  let early;
  do {
    early=await env.DB.prepare("SELECT experiment_id FROM experiments WHERE notify_chat=1 AND state='queued'").first("experiment_id");
    if(!early) await delay(25);
  } while(!early && Date.now()<deadline);
  assert.ok(early);
  await api(browser,"/api/experiments/"+early+"/cancel",{request_id:crypto.randomUUID()});
  const waiting=await api(browser,origin);
  assert.ok(!waiting.messages.some(m=>m.experiment_id===early));
  assert.equal(waiting.queued.length,1);
  await control("release-receipt");
  await after(h=>!h.running && h.messages.filter(m=>m.experiment_id===early).length===2);
  const interrupted=await experiment();
  await control("hold-failure");
  await scripts([{gatedError:true}]);
  await send("问一个独立的问题");
  await after(h=>h.running);
  await api(browser,"/api/experiments/"+interrupted+"/cancel",{request_id:crypto.randomUUID()});
  await control("release");
  const paused=await after(h=>!h.running && h.queued.some(item=>item.experiment_id===interrupted));
  assert.equal(paused.queued[0].surface.elements[paused.queued[0].surface.root].type,"Experiment");
  await scripts([{text:"已看到先前排队的取消通知。"}]);
  await send("继续讨论");
  await after(h=>!h.running && h.messages.filter(m=>m.experiment_id===interrupted).length===2);
  assert.ok(!(await api(browser,elsewhere)).messages.some(m=>m.kind==="experiment"));
  await experiment([{tool:"get_experiment",args:{id}}]);
});

test("a reviewed Pi tool executes only its own allowed call after the original researcher answers",async t=>{
  const {env,rest,restFor,runtime,account}=await personalWorkspaceClient(t);
  const {input}=await publishRunFixture(env);
  const {request_id,...args}=input;
  const base="/api/workspace/projects/standalone/conversations";
  const post=(device,url,body)=>device(url,{method:"POST",body:JSON.stringify(body)});
  const created=await post(rest,base,{title:"复核后提交"});
  assert.equal(created.status,201);
  const id=(await created.json()).id,path=base+"/"+id;
  const outsider=await restFor("user_other");
  const count=()=>env.DB.prepare("SELECT COUNT(*) n FROM experiments").first("n");
  for(const choice of ["deny","allow"]){
    const steps=[{tools:[{tool:"run_experiment",args:{...args,name:"复核 · "+choice,review_before_execution:true}}]},
      {text:"本次请求已处理。"}];
    const setup=await runtime.fetch("https://fixture.invalid/fixture/responses",{method:"POST",body:JSON.stringify(steps),headers:{"x-fixture-object":account.researcher_id}});
    assert.equal(setup.status,204);
    const submit=await post(rest,path+"/messages",{request_id:crypto.randomUUID(),text:"先给我确认这次研究再提交"});
    assert.equal(submit.status,202);
    const deadline=Date.now()+12000;
    let question;
    while(Date.now()<deadline && !question){
      const history=await (await rest(path)).json();
      question=history.messages.find(m=>m.mode==="approval" && !m.answer && !m.closed);
      if(!question)await delay(30);
    }
    assert.ok(question,"the tool must expose an actionable confirmation");
    assert.ok(question.target.includes("复核 · "+choice));
    assert.equal(await count(),0);
    const decisions=path+"/questions/"+question.question_id+"/answer";
    assert.equal((await post(outsider,decisions,{option_ids:[choice]})).status,404);
    assert.equal((await post(rest,decisions,{option_ids:["allow","deny"]})).status,422);
    if(process.env.THESISTRACE_TEST_DESKTOP==="1"){
      const {answerOperationDesktop}=await import("./workspace-desktop.mjs");
      await answerOperationDesktop(t,rest,id,choice);
    }else assert.equal((await post(rest,decisions,{option_ids:[choice]})).status,202);
    assert.equal((await post(rest,decisions,{option_ids:[choice]})).status,202);
    assert.equal((await post(rest,decisions,{option_ids:[choice==="allow"?"deny":"allow"]})).status,409);
    let history;
    const until=Date.now()+12000;
    do{
      history=await (await rest(path)).json();
      if(!history.running)break;
      await delay(30);
    }while(Date.now()<until);
    assert.equal(history.running,false);
    assert.equal(await count(),choice==="allow"?1:0);
  }
});
