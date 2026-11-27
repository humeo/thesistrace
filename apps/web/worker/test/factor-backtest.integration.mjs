import assert from "node:assert/strict";
import {test} from "node:test";
import {setTimeout as delay} from "node:timers/promises";
import {personalWorkspaceClient} from "./personal-workspace-client.mjs";
import {prepareComputeMarket} from "./compute-market.mjs";
import {nodeBridge} from "./cloud-node-bridge.mjs";

test("a chosen factor report prepares a Pi conversation and recomputes portfolios from the selected prices",async t=>{
  const {env,runtime,account,subject,clientFor,rest,restFor}=await personalWorkspaceClient(t);
  const market=await prepareComputeMarket(t,env,{benchmark:true,revision:"reprice"});
  const poll=market.pollFrom(await nodeBridge(t,env,{rejectRead:key=>key.startsWith("data/")}));
  const client=await clientFor(subject,"research:read research:execute");
  async function tool(name,args){
    const response=await client.callTool({name,arguments:args});
    assert.equal(response.isError,false,JSON.stringify(response.structuredContent));
    return response.structuredContent;
  }
  async function api(path,value,device=rest){
    const response=await device(path,value===undefined?{}:{method:"POST",body:JSON.stringify(value)});
    const result=await response.json();
    assert.ok(response.ok,JSON.stringify(result));
    return result;
  }
  const count=()=>env.DB.prepare("SELECT count(*) AS n FROM experiments").first("n");
  async function completed(receipt){
    const computed=await poll();
    const detail=await tool("get_experiment",{id:receipt.experiment_id,include_plan:true});
    assert.equal(detail.state,"succeeded",computed.stderr||JSON.stringify(detail.error));
    return detail;
  }
  const factor=await completed(await tool("run_experiment",{...market.input,name:"动量因子"}));
  const another=await completed(await tool("run_experiment",{...market.input,name:"动量因子",request_id:"second"}));
  const source={experiment_id:factor.experiment_id,result_ref:factor.result_ref};
  const origin={kind:"experiment",...source};
  const summary=()=>tool("read_result",{result_ref:factor.result_ref,table:"factor_summary"});
  const originalReport=await summary();
  const p=await api("/api/workspace/projects",{title:"因子研究"});
  const base="/api/workspace/projects/"+p.id;
  const existing=await api(base+"/conversations",{title:"动量研究"});
  const thread=base+"/conversations/"+existing.id;
  const choice={request_id:crypto.randomUUID(),result_ref:factor.result_ref};
  const initial=await count();
  assert.equal((await api(thread+"/factor-backtests",choice)).id,existing.id);
  const nextChoice={...choice,request_id:crypto.randomUUID()};
  const fresh=await api(base+"/factor-backtests",nextChoice);
  assert.notEqual(fresh.id,existing.id);
  assert.deepEqual(await api(base+"/factor-backtests",nextChoice),fresh);
  assert.deepEqual((await api(base)).conversations.map(c=>c.id).sort(),[existing.id,fresh.id].sort());
  const freshChat=base+"/conversations/"+fresh.id;
  const prep=(await api(freshChat)).messages[0];
  assert.equal(prep.kind,"factor-backtest");
  assert.equal(prep.signal_ref,factor.signals.subject);
  assert.deepEqual(prep.derived_from,origin);
  assert.deepEqual(prep.run,{data_ref:factor.run.data_ref,period:{
    decision_from:factor.run.period.decision_from,decision_to:factor.run.period.decision_to}});
  assert.equal(await count(),initial);
  const outside=await restFor("foreign-user");
  const outsideRef=await outside(base+"/factor-backtests",{method:"POST",body:JSON.stringify(nextChoice)});
  assert.equal(outsideRef.status,404);
  async function steps(items){
    const response=await runtime.fetch("https://fixture.invalid/fixture/responses",{method:"POST",body:JSON.stringify(items),
      headers:{"x-fixture-object":account.researcher_id}});
    assert.ok(response.ok);
  }
  async function waitFor(path,predicate){
    const deadline=Date.now()+15000;
    while(Date.now()<deadline){
      const history=await api(path);
      const item=predicate(history);if(item)return item;
      await delay(30);
    }
    assert.fail("Expected Pi conversation event in "+path);
  }
  const candidates=[source,{experiment_id:another.experiment_id,result_ref:another.result_ref}];
  const callId=crypto.randomUUID();
  await steps([{callId,tool:"ask_user",args:{question:"选择哪次动量实验？",selection_mode:"single_select",options:candidates}}]);
  await api(thread+"/messages",{text:"用动量因子做回测",request_id:crypto.randomUUID()});
  const question=await waitFor(thread,h=>h.messages.find(m=>m.kind==="question"));
  const control=path=>runtime.fetch("https://fixture.invalid/fixture/"+path,{headers:{"x-fixture-object":account.researcher_id}});
  const instance=await (await control("instance")).json();
  assert.ok(await control("restart").then(res=>!res.ok,()=>true));
  assert.notEqual(await (await control("instance")).json(),instance);
  const device=await restFor(subject);
  assert.deepEqual((await api(thread,undefined,device)).messages.find(m=>m.kind==="question"),question);
  assert.deepEqual(question.options.map(o=>o.experiment_id),candidates.map(o=>o.experiment_id));
  const answerPath=thread+"/questions/"+question.question_id+"/answer";
  const submit=(browser,path,result_ref)=>browser(path,{method:"POST",body:JSON.stringify({option_ids:[result_ref]})});
  assert.equal((await submit(outside,answerPath,factor.result_ref)).status,404);
  assert.equal((await submit(rest,answerPath,"not-offered")).status,422);
  await steps([{verifyToolAnswer:factor.result_ref,callId}]);
  const answer=await api(answerPath,{option_ids:[factor.result_ref]},device);
  assert.deepEqual(await api(answerPath,{option_ids:[factor.result_ref]},device),answer);
  assert.equal((await submit(rest,answerPath,another.result_ref)).status,409);
  await waitFor(thread,h=>!h.running && h.messages.find(m=>m.kind==="assistant" && m.text==="Received the original tool result"));
  assert.deepEqual((await api(thread)).messages.find(m=>m.kind==="question").answer.option_ids,[factor.result_ref]);
  assert.equal(await count(),initial);

  for(const [mode,options,invalid,valid,expected] of [
    ["free_text",[],{text:" "},{text:"  使用流通市值  "},{option_ids:[],text:"使用流通市值"}],
    ["multi_select",[{id:"开盘",label:"次日开盘"},{id:"收盘",label:"次日收盘"}],
      {option_ids:["开盘","开盘"]},{option_ids:["收盘","开盘"]},{option_ids:["开盘","收盘"],text:""}],
  ]){
    const chat=base+"/conversations/"+(await api(base+"/conversations",{title:mode})).id;
    const callId=crypto.randomUUID();
    await steps([{tool:"ask_user",callId,args:{question:"如何设置？",selection_mode:mode,options}}]);
    await api(chat+"/messages",{text:"请确认研究条件",request_id:crypto.randomUUID()});
    const q=await waitFor(chat,h=>h.messages.find(m=>m.kind==="question"));
    assert.equal(q.mode,mode);
    const path=chat+"/questions/"+q.question_id+"/answer";
    assert.equal((await device(path,{method:"POST",body:JSON.stringify(invalid)})).status,422);
    await steps([{callId,verifyToolAnswer:q.question_id}]);
    assert.deepEqual((await api(path,valid,device)).answer,expected);
    await waitFor(chat,h=>!h.running && h.messages.find(m=>m.text==="Received the original tool result"));
    assert.deepEqual((await api(chat)).messages.filter(m=>m.kind==="user").map(m=>m.text),["请确认研究条件"]);
  }

  const plan={language_version:1,catalog_ref:prep.catalog_ref,task:{kind:"strategy_backtest",strategy:{
    schedule:{at:"after_close",every_sessions:10,anchor:"first_decision"},policy:{kind:"top_k_equal_weight",
      score:{signal_ref:prep.signal_ref},k:10,tie_break:"asset_id",fee_budget:"within_target"},
    execution:{at:"next_open",market_rules_ref:"cn_a_daily_lots_v1",cost_model_ref:"cn_a_commission_3bp_v1"}}}};
  const run={...prep.run,initial_state:{kind:"cash",currency:"CNY",amount:"1000000.00"}};
  const args={plan,run,derived_from:origin};
  await steps([{tool:"run_experiment",args}]);
  await api(freshChat+"/messages",{text:"100万元，前十等权，下个开盘成交，按原区间运行。",request_id:crypto.randomUUID()});
  const receipt=await waitFor(freshChat,h=>h.messages.find(m=>m.kind==="experiment"));
  const derived=await completed(receipt);
  assert.deepEqual(derived.derived_from,origin);
  assert.equal(derived.signals.selection,prep.signal_ref);
  async function nav(record){
    const manifest=await api("/api/results/"+record.result_ref);
    return manifest.closing_valuation.net_asset_value;
  }
  assert.equal(await nav(derived),"1000722.70");
  const short=structuredClone(args);short.run.period.decision_to=market.manifest.research_sessions[21];
  const clipped=await completed(await api("/api/experiments",{...short,request_id:"shorter"}));
  assert.equal(await nav(clipped),"999732.70");
  const automatic=structuredClone(run);
  delete automatic.data_ref;
  const queued=await tool("run_experiment",{...args,request_id:"reprice-at-execution",run:automatic});
  if(process.env.THESISTRACE_TEST_DESKTOP==="1"){
    const {checkQueuedExperimentData}=await import("./workspace-desktop.mjs");
    await checkQueuedExperimentData(t,rest,queued.experiment_id);
  }
  await market.publishVersion(market.revised,"2099-01-01");
  const current=await completed(queued);
  assert.equal(current.run.data_ref,market.revised);
  assert.equal(await nav(current),"998742.70");
  const repriced=await completed(await tool("run_experiment",{...args,request_id:"repriced",run:{...run,data_ref:market.revised}}));
  assert.equal(await nav(repriced),"998742.70");
  assert.equal(repriced.signals.selection,prep.signal_ref);
  assert.deepEqual(await summary(),originalReport);
  const cross=await rest("/api/experiments",{method:"POST",body:JSON.stringify({...args,request_id:"forged-source",
    derived_from:{...origin,result_ref:another.result_ref}})});
  assert.equal(cross.status,404);
  if(process.env.THESISTRACE_TEST_DESKTOP==="1"){
    await api(thread+"/reports",{result_ref:factor.result_ref});
    await api(thread+"/reports",{result_ref:another.result_ref});
    const before=await count();
    const {checkFactorBacktestDesktop}=await import("./workspace-desktop.mjs");
    await checkFactorBacktestDesktop(t,rest,factor.result_ref,another.result_ref,derived.experiment_id,{project:p.id,chat:existing.id});
    assert.equal(await count(),before);
  }
});
