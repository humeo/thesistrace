import {personalWorkspaceClient} from "./personal-workspace-client.mjs";
import assert from "node:assert/strict";
import { test } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { loadMomentumReport, publishMomentumFixture } from "./momentum-fixture.mjs";

test("a researcher's projects, independent Pi transcripts and report references survive a new device and object eviction",async t => {
  const {runtime,env,rest,restFor,subject,account}=await personalWorkspaceClient(t);
  const device = await restFor(subject);
  const other = await restFor("user_unrelated");
  const fixture = await loadMomentumReport();
  await publishMomentumFixture(env,account.researcher_id,fixture);
  const {result_ref,owner:{experiment_id}} = fixture.manifest;
  const endpoint = "/api/workspace/projects";
  const send = async (browser,path,value) => {
    const response = await browser(path,value === undefined ? {} : {method:"POST",body:JSON.stringify(value)});
    const entity = await response.json();
    assert.ok(response.ok,JSON.stringify(entity));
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
  assert.equal((await device(second + "/messages",{method:"POST",body:JSON.stringify(makeInput("已有任务，普通消息不可直接发送"))})).status,409);
  await send(device,second + "/messages",{...makeInput("仍然排队的问题"),delivery:"followUp"});
  assert.equal((await send(device,second)).queued?.[0]?.text,"仍然排队的问题");
  await control("release");
  const failed = await until(second,h => !h.running);
  assert.equal(failed.messages.find(item=>item.text==="第一次回答会失败")?.failure,"model_error");
  assert.equal(failed.queued[0].text,"仍然排队的问题");
  await send(rest,second + "/continue",{request_id:crypto.randomUUID()});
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
  const freshId=crypto.randomUUID(),solo="/api/workspace/projects/standalone/conversations";
  const fresh=await send(rest,solo,{request_id:freshId});
  assert.equal((await send(rest,solo,{request_id:freshId})).id,fresh.id);
  const freshPath=solo+"/"+fresh.id;
  assert.equal((await control("hold-failure")).status,204);
  await send(rest,freshPath+"/messages",{...makeInput("一项可停止的研究"),delivery:"message"});
  await until(freshPath,h=>h.running);
  const follow=await send(rest,freshPath+"/messages",{...makeInput("下一轮的补充"),delivery:"followUp"});
  const next=await send(rest,freshPath+"/messages",{...makeInput("第二条问题"),delivery:"followUp"});
  assert.deepEqual((await send(device,freshPath)).queued.map(m=>m.text),["下一轮的补充","第二条问题"]);
  await sendNoContent(freshPath+"/queue/withdraw",{id:next.submission_id});
  assert.deepEqual((await send(device,freshPath)).queued.map(m=>m.id),[follow.submission_id]);
  await sendNoContent(freshPath+"/queue/steer",{id:follow.submission_id});
  assert.equal((await send(rest,freshPath)).queued[0].mode,"steer");
  const stopping=send(rest,freshPath+"/stop",{});
  try {
    await until(freshPath,h=>!h.queued.length);
  } finally {
    assert.equal((await control("release")).status,204);
  }
  const stopped=await stopping;
  assert.deepEqual(stopped.withdrawn,["下一轮的补充"]);
  assert.deepEqual((await send(rest,freshPath)).queued,[]);
  await send(rest,freshPath+"/title",{title:"更名后的独立会话"});
  assert.equal((await send(rest,"/api/workspace/conversations")).items.find(row=>row.id===fresh.id).title,"更名后的独立会话");
  assert.equal((await rest(freshPath,{method:"DELETE"})).status,204);
  assert.equal((await device(freshPath)).status,404);
  assert.equal((await rest(solo,{method:"POST",body:JSON.stringify({request_id:freshId})})).status,404);
  const display=await send(rest,solo,{title:"结构化研究结果"});
  const displayPath=solo+"/"+display.id;
  const steps=[
    {tool:"present_findings",args:{sources:["https://unread.example.test/unknown"]}},
    {tool:"read_result",args:{result_ref,table:"factor_summary"}},
    {tool:"present_findings",args:{
      summary:{title:"五日动量",description:"已读取历史报告。"},
      comparison:{caption:"预测周期比较",columns:["周期","结果"],rows:[["5 日","已评估"]]},
      sources:[result_ref]}},{text:"已完成。"}];
  const script=await runtime.fetch("https://fixture.invalid/fixture/responses",{method:"POST",
    headers:{"x-fixture-object":account.researcher_id},body:JSON.stringify(steps)});
  assert.equal(script.status,204);
  await send(rest,displayPath+"/messages",makeInput("显示研究摘要、对比表和来源"));
  const facts=await until(displayPath,h=>!h.running && h.messages.some(m=>m.kind==="findings"));
  const cards=facts.messages.find(m=>m.kind==="findings").surface.elements;
  assert.equal(cards.summary.type,"ResultSummary");
  assert.deepEqual(cards.comparison.props.rows,[["5 日","已评估"]]);
  assert.deepEqual(cards.sources.props.items,[{title:"研究报告",url:"/research?report="+result_ref}]);
  assert.ok(facts.messages.some(m=>m.kind==="activity"&&m.name==="present_findings"&&m.status==="failed"));
  if(process.env.THESISTRACE_TEST_DESKTOP==="1"){
    const {checkFindingsDesktop}=await import("./workspace-desktop.mjs");
    await checkFindingsDesktop(t,device,display.id,result_ref);
  }
  async function sendNoContent(path,body) {
    const response=await rest(path,{method:"POST",body:JSON.stringify(body)});
    assert.equal(response.status,204,await response.text());
  }
  await send(rest,second + "/reports",{result_ref:newer});
  assert.deepEqual((await send(device,endpoint + "/" + a.id)).reports,[{experiment_id,result_ref:newer}]);
  assert.ok((await send(device,first)).messages.filter(m=>m.kind==="report").every(m=>m.result_ref===result_ref));
  assert.equal((await device("/api/results/" + result_ref)).status,200);
  await env.DB.prepare("DELETE FROM published_results WHERE result_ref=?").bind(result_ref).run();
  assert.equal((await device("/api/results/" + result_ref)).status,404);
  assert.equal((await device("/api/results/" + newer)).status,200);
});

test("private chat materials and edited Pi message versions persist across devices",async t=>{
  const {runtime,account,rest,restFor,subject}=await personalWorkspaceClient(t,{simulateStreaming:false});
  const other=await restFor("user_other_materials"),device=await restFor(subject);
  const post=async(path,body)=>{
    const response=await rest(path,{method:"POST",body:JSON.stringify(body)});
    const result=await response.json();assert.ok(response.ok,JSON.stringify(result));return result;
  };
  const path="/api/workspace/chat-materials", csv="条件,要求\n环境,单机";
  const uploaded=await rest(path+"?name=conditions.csv",{method:"POST",body:csv});
  assert.equal(uploaded.status,201,uploaded.ok ? "" : await uploaded.text());const file=await uploaded.json();
  assert.equal(await (await device(path+"/"+file.id)).text(),csv);
  assert.equal((await other(path+"/"+file.id)).status,404);
  const png=Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4n2YMAAQAAZnapz5oAAAAAElFTkSuQmCC","base64");
  const picture=await rest(path+"?name=chart.png",{method:"POST",body:png});
  assert.equal(picture.status,201);const image=await picture.json();
  assert.equal(image.type,"image/png");
  const base="/api/workspace/projects/standalone/conversations";
  const requestId=crypto.randomUUID();
  const chat=await post(base,{request_id:requestId}), original=base+"/"+chat.id;
  const done=async path=>{
    const end=Date.now()+15000;
    do {
      const snapshot=await (await device(path)).json();
      if (!snapshot.running && snapshot.messages?.some(m=>m.kind==="assistant")) return snapshot;
      await delay(30);
    } while(Date.now()<end);
    assert.fail("Expected an assistant reply at "+path);
  };
  const scripted=await runtime.fetch("https://fixture.invalid/fixture/responses",{method:"POST",headers:{"x-fixture-object":account.researcher_id},
    body:JSON.stringify([{verifyMaterials:{text:csv,png:png.toString("base64")}},{text:"第二版答复"}])});
  assert.equal(scripted.status,204);
  await post(original+"/messages",{request_id:crypto.randomUUID(),text:"查看材料",material_ids:[file.id,image.id]});
  const before=await done(original), user=before.messages.find(m=>m.kind==="user");
  assert.equal(before.messages.find(m=>m.kind==="assistant").text,"收到文件内容与原图");
  assert.equal(user.text,"查看材料");assert.deepEqual(user.materials,[file,image]);
  const revision={entry_id:user.id,request_id:crypto.randomUUID(),text:"再比较备份方式"};
  const fork=await post(original+"/revisions",revision);
  assert.deepEqual(await post(original+"/revisions",revision),fork);
  const after=await done(base+"/"+fork.id),edited=after.messages.find(m=>m.kind==="user");
  assert.equal(edited.text,revision.text);assert.deepEqual(edited.materials,[file,image]);
  assert.deepEqual(edited.versions,[chat.id,fork.id]);
  assert.equal((await post(base,{request_id:requestId})).id,chat.id);
  const prior=await done(original);
  assert.deepEqual(prior.messages.find(m=>m.kind==="user").versions,edited.versions);
  assert.equal(prior.messages.find(m=>m.kind==="assistant").text,before.messages.find(m=>m.kind==="assistant").text);
  assert.equal((await (await device("/api/workspace/conversations")).json()).items.length,1);
  assert.equal((await other(base+"/"+fork.id)).status,404);
  if(process.env.THESISTRACE_TEST_DESKTOP==="1"){
    const {checkMessageVersionsDesktop}=await import("./workspace-desktop.mjs");
    await checkMessageVersionsDesktop(t,device,chat.id,fork.id);
  }
  const editedPath = base + "/" + fork.id;
  assert.equal((await rest(editedPath,{method:"DELETE"})).status,204);
  assert.equal((await device(original)).status,404);
  assert.equal((await device(editedPath)).status,404);
  assert.equal((await device(path+"/"+file.id)).status,404);
  assert.equal((await device(path+"/"+image.id)).status,404);
  assert.equal((await rest(editedPath,{method:"DELETE"})).status,204);
});

test("shared chat materials survive until the last conversation is deleted and unused drafts can be discarded",async t=>{
  const {env,runtime,account,rest,restFor} = await personalWorkspaceClient(t,{simulateStreaming:false});
  const other = await restFor("user_other_draft");
  const path = "/api/workspace/chat-materials";
  const post = async (route, body, status) => {
    const response = await rest(route,{method:"POST",body:JSON.stringify(body)});
    assert.equal(response.status,status);
    return response.json();
  };
  const upload = async name => {
    const response = await rest(path+"?name="+name,{method:"POST",body:"合成测试材料"});
    assert.equal(response.status,201);
    return path+"/"+(await response.json()).id;
  };
  const discard = route => rest(route,{method:"DELETE"});
  const draft = await upload("draft.txt");
  assert.equal((await other(draft,{method:"DELETE"})).status,204);
  assert.equal((await rest(draft)).status,200);
  assert.equal((await discard(draft)).status,204);
  assert.equal((await rest(draft)).status,404);
  assert.equal((await discard(draft)).status,204);
  const base = "/api/workspace/projects/standalone/conversations";
  const project = await post("/api/workspace/projects",{title:"材料复用"},201);
  const projectBase = "/api/workspace/projects/"+project.id+"/conversations";
  const first = base+"/"+(await post(base,{title:"独立会话"},201)).id;
  const second = projectBase+"/"+(await post(projectBase,{title:"项目会话"},201)).id;
  const shared = await upload("shared.txt"), id = shared.split("/").at(-1);
  for (const chat of [first,second]) {
    await post(chat+"/messages",{request_id:crypto.randomUUID(),text:"读材料",material_ids:[id]},202);
  }
  const abandoned = await upload("abandoned.txt");
  const elapsed = await runtime.fetch("https://fixture.invalid/fixture/expire-draft-materials",{
    headers:{"x-fixture-object":account.researcher_id},
  });
  assert.equal(elapsed.status,204);
  assert.equal((await rest(abandoned)).status,404);
  assert.equal(await env.REPORTS.head("chat-materials/"+account.researcher_id+"/"+abandoned.split("/").at(-1)),null);
  assert.equal((await discard(shared)).status,204);
  assert.equal((await discard(first)).status,204);
  assert.equal((await rest(shared)).status,200);
  assert.equal((await discard(second)).status,204);
  assert.equal((await rest(shared)).status,404);
  assert.equal(await env.REPORTS.head("chat-materials/"+account.researcher_id+"/"+id),null);
});
