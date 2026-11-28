import assert from "node:assert/strict";
import {test} from "node:test";
import {setTimeout as delay} from "node:timers/promises";
import app from "../index.mjs";
import {deliverDue} from "../completion-events.mjs";
import {validateResponse} from "../contract.mjs";
import {personalWorkspaceClient} from "./personal-workspace-client.mjs";
import {prepareComputeMarket} from "./compute-market.mjs";
import {nodeBridge} from "./cloud-node-bridge.mjs";

test("batch admission is atomic and only the completed batch notifies its Pi conversation",async t=>{
  const {env,rest,restFor,subject,clientFor,account,runtime}=await personalWorkspaceClient(t,{simulateStreaming:false});
  const market=await prepareComputeMarket(t,env,{benchmark:true,revision:"reprice"});
  const poll=market.pollFrom(await nodeBridge(t,env));
  const {plan,run}=market.input;
  const scope={universe_ref:plan.task.signal.universe_ref,period:run.period};
  const batch={batch_kind:"factor_evaluation",scope,items:Array.from({length:12},(_,i)=>({item_key:"factor-"+i,plan}))};
  const client=await clientFor(subject,"research:read research:execute research:cancel");
  const call=async(name,args,fail=false)=>{
    const result=await client.callTool({name,arguments:args});
    assert.equal(result.isError,fail,JSON.stringify(result.structuredContent));
    assert.ok(validateResponse(name,result.structuredContent),JSON.stringify(result.structuredContent));
    return result.structuredContent;
  };
  const api=async(path,value,browser=rest)=>{
    const response=await browser(path,value===undefined?{}:{method:"POST",body:JSON.stringify(value)});
    const result=await response.json();assert.ok(response.ok,JSON.stringify(result));return result;
  };
  const route="/api/research-batches";
  const count=()=>env.DB.prepare("SELECT COUNT(*) n FROM experiments").first("n");
  const pinned=await call("submit_research_batch",{...batch,scope:{...scope,data_ref:market.manifest.data_ref},request_id:"pinned"},true);
  assert.equal(pinned.error.code,"INVALID_INPUT");
  const bad=structuredClone(batch);
  bad.items[7].plan=structuredClone(plan);
  bad.items[7].plan.task.signal.expression="absent(close)";
  const rejected=await call("submit_research_batch",{...bad,request_id:"invalid"},true);
  assert.equal(rejected.error.issues[0].item_key,"factor-7");
  assert.match(rejected.error.path,/^\/items\/7\//);
  for(const [kind,member,path] of [
    ["factor_evaluation",{item_key:"wrong"},"/items/0/plan"],
    ["factor_evaluation",{item_key:"wrong",plan:{...plan,language_version:2}},"/items/0/plan/language_version"],
    ["factor_evaluation",{item_key:"wrong",plan,"wrong-name/~":1},"/items/0/wrong-name~1~0"],
    ["independent_strategies",{item_key:"wrong",plan:{plan_ref:"any"},initial_state:{kind:"cash",currency:"CNY"}},"/items/0/initial_state/amount"],
    ["independent_strategies",{item_key:"wrong",plan:{plan_ref:"any"},initial_state:{kind:"snapshot"}},"/items/0/initial_state/account_ref"],
  ]){
    const command={...batch,batch_kind:kind,items:[member],request_id:"invalid-shape"};
    const result=await call("submit_research_batch",command,true);
    assert.equal(result.error.issues[0].item_key,"wrong");
    assert.equal(result.error.path,path);
    assert.deepEqual(await (await rest(route,{method:"POST",body:JSON.stringify(command)})).json(),result);
  }
  assert.equal((await call("submit_research_batch",{...batch,request_id:"free-limit"},true)).error.code,"QUOTA_EXCEEDED");
  assert.equal(await count(),0);
  await env.DB.prepare("UPDATE researchers SET plan_tier='pro' WHERE id=?").bind(account.researcher_id).run();
  const other=await restFor("user_other");
  const project=await api("/api/workspace/projects",{title:"批量研究"});
  const chats="/api/workspace/projects/"+project.id+"/conversations",thread=chats+"/"+(await api(chats,{title:"十二个因子"})).id;
  const steps=async items=>assert.equal((await runtime.fetch("https://fixture.invalid/fixture/responses",{
    method:"POST",headers:{"x-fixture-object":account.researcher_id},body:JSON.stringify(items)})).status,204);
  async function history(condition){
    const end=Date.now()+15000;
    do{const h=await api(thread);if(!h.running && condition(h))return h;await delay(30);}while(Date.now()<end);
    const last=await api(thread);
    assert.fail(JSON.stringify({running:last.running,kinds:last.messages.map(m=>m.kind),experiments:await count()}));
  }
  const send=text=>api(thread+"/messages",{request_id:crypto.randomUUID(),text});
  await steps([{tool:"submit_research_batch",args:batch}]);
  await send("把这十二个因子作为一个批次运行。");
  const admitted=await history(h=>h.messages.some(m=>m.kind==="batch"));
  const id=admitted.messages.find(m=>m.kind==="batch").batch_id;
  const detail=()=>call("get_research_batch",{id});
  assert.equal((await other(route+"/"+id)).status,404);
  assert.equal((await detail()).items.length,12);
  assert.equal(await count(),12);
  const projectMembers=async()=>(await api("/api/workspace/projects/"+project.id)).reports;
  assert.equal((await projectMembers()).length,12);
  const failOne=async(reason)=>{
    const request=(path,value)=>app.fetch(new Request("https://product.example/internal/compute/"+path,{method:"POST",headers:{Authorization:"Bearer "+market.token},body:JSON.stringify(value)}),env);
    const job=await (await request("claim")).json();
    assert.equal((await request("experiments/"+job.experiment_id+"/leases/"+job.lease_id+"/fail",{reason})).status,204);
  };
  await failOne("SNAPSHOT_INVALID");await failOne("INSUFFICIENT_WARMUP");
  for(let i=0;i<9;i++)await poll();
  const partial=await detail();
  assert.deepEqual(partial.counts,{queued:1,running:0,cancelling:0,cancelled:0,succeeded:9,failed:2});
  assert.equal((await api(thread)).messages.filter(m=>m.starts_turn).length,0);
  assert.equal(await env.DB.prepare("SELECT COUNT(*) n FROM research_events").first("n"),0);
  // Advance the last member with no browser request; lose the first acknowledgement after durable admission.
  const objects=env.WORKSPACES;
  let dropped=false;
  env.WORKSPACES={idFromName:name=>objects.idFromName(name),get:key=>({async fetch(req){
    const response=await objects.get(key).fetch(req);
    if(!dropped && new URL(req.url).pathname==="/events"){dropped=true;throw Error("Fixture lost receipt");}
    return response;
  }})};
  await steps([{tool:"get_research_batch",args:{id}},{text:"汇总已准备好。"}]);
  await poll();
  assert.ok(dropped);
  await env.DB.prepare("UPDATE research_events SET next_delivery=0 WHERE batch_id=?").bind(id).run();
  await deliverDue(env);
  const finished=await history(h=>h.messages.filter(m=>m.kind==="batch" && m.starts_turn).length===1);
  const summary=finished.messages.find(m=>m.starts_turn);
  assert.equal(summary.state,"completed_with_failures");assert.equal(summary.counts.succeeded,10);
  assert.equal(summary.surface.elements[summary.surface.root].type,"ResearchBatch");
  const final=await detail();
  assert.deepEqual(await api(route+"/"+id),final);
  assert.equal(final.progress.completed,12);
  assert.deepEqual((await projectMembers()).sort((a,b)=>a.experiment_id.localeCompare(b.experiment_id)),
    final.items.map(({experiment_id,result_ref})=>({experiment_id,result_ref})).sort((a,b)=>a.experiment_id.localeCompare(b.experiment_id)));
  assert.deepEqual(final.items.filter(i=>i.error).map(i=>i.error.issues[0].code).sort(),["INSUFFICIENT_WARMUP","SNAPSHOT_INVALID"]);
  if(process.env.THESISTRACE_TEST_DESKTOP==="1"){
    const {checkBatchDesktop}=await import("./workspace-desktop.mjs");
    await checkBatchDesktop(t,rest,project.id,thread.split("/").at(-1),final);
  }
  assert.deepEqual(final.items.map(i=>i.item_key),batch.items.map(i=>i.item_key));
  for(const item of final.items){
    if(item.state==="failed")assert.equal(item.error.code,"EXECUTION_FAILED");
    else assert.equal((await api("/api/results/"+item.result_ref)).owner.experiment_id,item.experiment_id);
  }
  assert.equal((await call("list_research_batches",{filters:{kinds:["factor_evaluation"],states:["completed_with_failures"]}})).items[0].batch_id,id);
  const origin=final.items.find(i=>i.state==="succeeded");
  const factor=await call("get_experiment",{id:origin.experiment_id,include_plan:true});
  const source={kind:"experiment",experiment_id:origin.experiment_id,result_ref:origin.result_ref};
  const initial_state={kind:"cash",currency:"CNY",amount:"1000000.00"};
  const strategy={schedule:{at:"after_close",every_sessions:10,anchor:"first_decision"},
    policy:{kind:"top_k_equal_weight",score:{signal_ref:factor.signals.subject},k:10,tie_break:"asset_id",fee_budget:"within_target"},
    execution:{at:"next_open",market_rules_ref:"cn_a_daily_lots_v1",cost_model_ref:"cn_a_commission_3bp_v1"}};
  const item={item_key:"first",initial_state,derived_from:source,plan:{language_version:1,catalog_ref:plan.catalog_ref,task:{kind:"strategy_backtest",strategy}}};
  const second=structuredClone(item);second.item_key="second";second.plan.task.strategy.policy.k=5;
  const sweep={batch_kind:"strategy_sweep",scope,items:[item,second],request_id:"sweep"};
  const unknownScore=structuredClone(sweep);
  unknownScore.items[0].plan.task.strategy.policy.score={signal_ref:"unknown"};
  const noSignal=await call("submit_research_batch",unknownScore,true);
  assert.equal(noSignal.error.path,"/items/0/plan/task/strategy/policy/score/signal_ref");
  unknownScore.items[0].plan.task.strategy.policy.score={...plan.task.signal,expression:"missing(close)"};
  const invalidSignal=await call("submit_research_batch",unknownScore,true);
  assert.equal(invalidSignal.error.path,"/items/0/plan/task/strategy/policy/score/expression");
  const sweepReceipt=await api(route,sweep);
  assert.deepEqual(await call("submit_research_batch",sweep),{...sweepReceipt,replayed:true});
  const sameCutoff=structuredClone(sweep);
  sameCutoff.scope.period.observe_through=sameCutoff.scope.period.decision_to+"T15:00:00+08:00";
  assert.deepEqual(await call("submit_research_batch",sameCutoff),{...sweepReceipt,replayed:true});
  await poll();
  await market.publishVersion(market.revised);
  await poll();
  const swept=await call("get_research_batch",{id:sweepReceipt.batch_id});
  assert.equal(swept.state,"succeeded");
  assert.equal(swept.scope.data_ref,market.manifest.data_ref);
  const versions=[];
  for(const member of swept.items){
    const experiment=await api("/api/experiments/"+member.experiment_id);
    assert.deepEqual(experiment.derived_from,source);
    versions.push(experiment.run.data_ref);
  }
  assert.deepEqual(versions.sort(),[market.manifest.data_ref,market.revised].sort());
  const fixed=structuredClone(second);
  fixed.plan.task.strategy.policy={kind:"buy_notional",asset:"000001.SZ",amount:"1000.00",currency:"CNY",fee_budget:"in_addition"};
  const independent={...sweep,batch_kind:"independent_strategies",items:[item,fixed],request_id:"independent"};
  const outside=structuredClone(independent);outside.items[1].plan.task.strategy.policy.asset="999999.SZ";
  const denied=await call("submit_research_batch",outside,true);
  assert.equal(denied.error.issues[0].path,"/items/1/plan/task/strategy/policy/asset");
  const before=await count();
  const [one,two]=await Promise.all([api(route,independent),call("submit_research_batch",independent)]);
  assert.equal(one.batch_id,two.batch_id);assert.equal(await count(),before+2);
  await poll();
  const cancel={id:one.batch_id,request_id:"stop-pending"};
  const ack=await call("cancel_research_batch",cancel);
  assert.equal(ack.state,"cancelling");
  assert.deepEqual(await api(route+"/"+one.batch_id+"/cancel",{request_id:cancel.request_id}),{...ack,replayed:true});
  const cancelled=await api(route+"/"+one.batch_id);
  assert.equal(cancelled.state,"cancelled");
  assert.equal(cancelled.counts.succeeded,1);assert.equal(cancelled.counts.cancelled,1);
  const saved=cancelled.items.find(i=>i.state==="succeeded");
  assert.equal((await call("read_result",{result_ref:saved.result_ref})).owner.experiment_id,saved.experiment_id);
  assert.equal(await env.DB.prepare("SELECT COUNT(*) n FROM research_events").first("n"),1);
  const later={...batch,items:batch.items.slice(0,3)};
  await steps([{tool:"submit_research_batch",args:later}]);
  await send("另起一个批次运行前三个因子。");
  const newChat=await history(h=>h.messages.some(m=>m.kind==="batch" && m.batch_id!==id));
  const cancelId=newChat.messages.find(m=>m.kind==="batch" && m.batch_id!==id).batch_id;
  await poll();
  const lease=await app.fetch(new Request("https://product.example/internal/compute/claim",{method:"POST",headers:{Authorization:"Bearer "+market.token}}),env);
  assert.equal(lease.status,200);
  const live=await call("get_research_batch",{id:cancelId});
  assert.equal(live.counts.succeeded,1);assert.equal(live.counts.running,1);assert.equal(live.counts.queued,1);
  await steps([{text:"已收到整批汇总。"}]);
  await api(route+"/"+cancelId+"/cancel",{request_id:crypto.randomUUID()});
  const stopped=await history(h=>h.messages.some(m=>m.kind==="batch" && m.batch_id===cancelId && m.starts_turn));
  assert.equal(stopped.messages.filter(m=>m.batch_id===cancelId && m.starts_turn).length,1);
  const finalCancel=await call("get_research_batch",{id:cancelId});
  assert.equal(finalCancel.state,"cancelled");assert.equal(finalCancel.counts.cancelled,2);
  assert.deepEqual(finalCancel.items.filter(i=>i.state==="succeeded"),live.items.filter(i=>i.state==="succeeded"));
  const first=await call("list_research_batches",{limit:1});
  const more=await api(route+"?limit=1&cursor="+encodeURIComponent(first.next_cursor));
  assert.notEqual(more.items[0].batch_id,first.items[0].batch_id);
  const small={...batch,items:batch.items.slice(0,1)};
  const oldest=await api(route,{...small,request_id:"older-page"});
  const newest=await api(route,{...small,request_id:"newer-page"});
  const filtered=await call("list_research_batches",{filters:{states:["queued","running"]},limit:1});
  assert.equal(filtered.items[0].batch_id,newest.batch_id);
  await api(route+"/"+oldest.batch_id+"/cancel",{request_id:"changed-between-pages"});
  const frozenPage=await api(route+"?"+new URLSearchParams({filters:JSON.stringify({states:["running","queued"]}),limit:"1",cursor:filtered.next_cursor}));
  assert.equal(frozenPage.items[0].batch_id,oldest.batch_id);
  assert.equal(frozenPage.items[0].state,"queued");
  assert.equal((await api(route+"/"+oldest.batch_id)).state,"cancelled");
});
