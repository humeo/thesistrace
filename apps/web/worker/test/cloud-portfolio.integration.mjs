import assert from "node:assert/strict";
import {test} from "node:test";
import {workspaceClient} from "./workspace-client.mjs";
import {publishRunFixture} from "./admission-fixture.mjs";
import {prepareComputeMarket} from "./compute-market.mjs";
import {nodeBridge} from "./cloud-node-bridge.mjs";
import {purgeExpiredSamples} from "../reports.mjs";

function cashBacktest(catalog,data,first,last){
  return {request_id:"cash-policy",plan:{language_version:1,catalog_ref:catalog,task:{kind:"strategy_backtest",
    strategy:{schedule:{at:"after_close",rule:"first_session_of_month"},
      policy:{kind:"buy_notional",asset:"000001.SZ",amount:"1000.00",currency:"CNY",fee_budget:"in_addition"},
      execution:{at:"next_open",market_rules_ref:"cn_a_daily_lots_v1",cost_model_ref:"cn_a_commission_3bp_v1"}}}},
    run:{data_ref:data,period:{decision_from:first,decision_to:last},initial_state:{kind:"cash",currency:"CNY",amount:"5000.00"}}};
}

test("cash strategy is admitted offline through MCP and retrieved unchanged through REST",async t=>{
  const {env,rest,subject,clientFor}=await workspaceClient(t);
  const {manifest}=await publishRunFixture(env);
  await env.REPORTS.put("data/catalogs/"+manifest.catalog_ref+".json",JSON.stringify({catalog_ref:manifest.catalog_ref,entries:[
    {kind:"market_rules",id:"market",detail:{definition_ref:"cn_a_daily_lots_v1"}},
    {kind:"cost_model",id:"commission",detail:{definition_ref:"cn_a_commission_3bp_v1"}}]}));
  const args=cashBacktest(manifest.catalog_ref,manifest.data_ref,"2025-09-01","2025-09-02");
  const actor=await clientFor(subject,"research:execute research:read");
  const preview=(await actor.callTool({name:"validate_plan",arguments:{plan:args.plan,context:{mode:"historical",run:args.run}}})).structuredContent;
  assert.equal(preview.valid,true,JSON.stringify(preview));
  assert.ok(preview.compile_hash);
  args.expected_compile_hash=preview.compile_hash;
  const accepted=await actor.callTool({name:"run_experiment",arguments:args});
  assert.equal(accepted.isError,false,JSON.stringify(accepted.structuredContent));
  const id=accepted.structuredContent.experiment_id;
  const detail=await (await rest("/api/experiments/"+id+"?include_plan=true")).json();
  assert.equal(detail.state,"queued");
  assert.equal(detail.kind,"strategy_backtest");
  assert.deepEqual(detail.run.initial_state,args.run.initial_state);
  assert.deepEqual(detail.signals,{});
  args.plan.task.strategy.execution.unfilled="cancel_remainder";
  const replay=(await actor.callTool({name:"run_experiment",arguments:args})).structuredContent;
  assert.equal(replay.experiment_id,id);
  assert.equal(replay.replayed,true);
  const invalid=structuredClone(args);
  invalid.plan.task.strategy.policy={kind:"direct_python",universe_ref:"top3000",
    program:{runtime_ref:"python.daily.v5",source:"def missing(:"}};
  const canonical=await (await env.REPORTS.get("data/catalogs/"+manifest.catalog_ref+".json")).json();
  canonical.entries.push({kind:"runtime",id:"python",detail:{definition_ref:"python.daily.v5"}});
  await env.REPORTS.put("data/catalogs/"+manifest.catalog_ref+".json",JSON.stringify(canonical));
  const diagnosed=(await actor.callTool({name:"validate_plan",arguments:{plan:invalid.plan,context:{mode:"historical",run:invalid.run}}})).structuredContent;
  assert.equal(diagnosed.valid,false);
  assert.equal(diagnosed.issues[0].path,"/plan/task/strategy/policy/program/source");
  for(const source of ["def decide(data: object):\n    return None",'"""Strategy documentation"""\ndef helper():\n    pass',"decide=None"]){
    invalid.plan.task.strategy.policy.program.source=source;
    const signature=(await actor.callTool({name:"validate_plan",arguments:{plan:invalid.plan,context:{mode:"historical",run:invalid.run}}})).structuredContent;
    assert.equal(signature.valid,false);
    assert.equal(signature.issues[0].path,"/plan/task/strategy/policy/program/source");
  }
});

test("cash settlement and consecutive strategy handover on the real research node",async t=>{
  const {env,rest,subject,clientFor}=await workspaceClient(t);
  const market=await prepareComputeMarket(t,env,{benchmark:true,revision:"missing-close"});
  const poll=market.pollFrom(await nodeBridge(t,env,{rejectRead:key=>key.startsWith("data/")}));
  const {catalog_ref,data_ref,research_sessions:days}=market.manifest;
  const client=await clientFor(subject,"research:execute research:read");
  const call=async(name,args)=>{
    const response=await client.callTool({name,arguments:args});
    assert.equal(response.isError,false,JSON.stringify(response.structuredContent));
    return response.structuredContent;
  };
  const post=(args)=>rest("/api/experiments",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(args)});
  const args=cashBacktest(catalog_ref,data_ref,days[20],days[21]);
  args.plan.task.strategy.schedule={at:"after_close",every_sessions:1,anchor:"first_decision"};
  async function finish(receipt){
    const {stderr}=await poll();
    const detail=await (await rest("/api/experiments/"+receipt.experiment_id)).json();
    assert.equal(detail.state,"succeeded",stderr || JSON.stringify(detail.error));
    return call("read_result",{result_ref:detail.result_ref});
  }
  const a=await finish(await call("run_experiment",args));
  assert.equal(a.account_snapshot.cash,"3999.70");
  assert.equal(a.benchmark_baseline.level,100);
  assert.equal(a.benchmark_baseline.as_of,days[20]+"T15:00:00+08:00");
  const table=(result_ref,table,select)=>call("read_result",{result_ref,table,select});
  assert.deepEqual(a.closing_valuation,{cash:"3999.70",net_asset_value:"4999.70",positions_value:"1000.00"});
  assert.ok(a.tables.every(t=>t.name!=="portfolio_daily_account"));
  const equity=await table(a.result_ref,"portfolio_return_curve",["session","strategy_return","benchmark_return"]);
  assert.deepEqual(equity.rows.at(-1).values,{session:days[21],strategy_return:-0.00006,benchmark_return:0.01});
  const holdings=await table(a.result_ref,"terminal_holdings",["asset","shares","sellable_shares"]);
  assert.deepEqual(holdings.rows[0].values,{asset:"000001.SZ",shares:100,sellable_shares:0});
  const summary=await table(a.result_ref,"portfolio_summary",["metric_id","value","reason"]);
  const annual=summary.rows.find(row=>row.values.metric_id==="net_cagr")?.values;
  assert.deepEqual(annual,{metric_id:"net_cagr",value:null,reason:"annualization_unavailable"});
  let checkExpired;
  if(process.env.THESISTRACE_TEST_DESKTOP==="1"){
    const {checkHistoricalStrategy}=await import("./workspace-desktop.mjs");
    checkExpired=await checkHistoricalStrategy(t,rest,a,annual.value);
  }
  const evidence=a.tables.find(t=>t.name==="execution_events").evidence_ref;
  const deadline=()=>env.DB.prepare("SELECT expires_at FROM report_evidence WHERE evidence_ref=?").bind(evidence).first("expires_at");
  const originalDeadline=await deadline();
  assert.equal(Date.parse(originalDeadline)-Date.parse(a.published_at),7*86400000);
  const events=await call("read_evidence",{evidence_ref:evidence,select:["event_kind","filled_shares"]});
  assert.deepEqual(events.rows.map(r=>r.values.event_kind).sort(),["filled","pending_at_cutoff"]);
  assert.equal(await deadline(),originalDeadline);
  const tableKey=await env.DB.prepare("SELECT object_key FROM report_evidence WHERE evidence_ref=?").bind(evidence).first("object_key");
  await env.DB.prepare("UPDATE published_results SET published_at=strftime('%Y-%m-%dT%H:%M:%fZ','now','-8 days') WHERE result_ref=?")
    .bind(a.result_ref).run();
  await env.DB.prepare("UPDATE report_evidence SET expires_at=strftime('%Y-%m-%dT%H:%M:%fZ','now','-1 day') WHERE evidence_ref=?")
    .bind(evidence).run();
  assert.ok(await env.REPORTS.head(tableKey));
  const expired=await call("read_evidence",{evidence_ref:evidence});
  assert.deepEqual([expired.availability,expired.rows,expired.next_cursor],["expired",[],null]);
  await purgeExpiredSamples(env);
  if(checkExpired)await checkExpired();
  assert.equal(await env.REPORTS.head(tableKey),null);
  assert.deepEqual(await table(a.result_ref,"portfolio_return_curve",["session","strategy_return","benchmark_return"]),equity);
  const partial=structuredClone(args);
  partial.request_id="settled-open";
  partial.run.period={decision_from:days[20],decision_to:days[20],observe_through:days[21]+"T10:30:00+08:00"};
  const intraday=await finish(await call("run_experiment",partial));
  assert.equal(intraday.last_valued_at,days[20]+"T15:00:00+08:00");
  assert.equal(intraday.account_snapshot.cash,"3999.70");
  assert.deepEqual(intraday.closing_valuation,{cash:"5000.00",net_asset_value:"5000.00",positions_value:"0.00"});
  assert.deepEqual((await table(intraday.result_ref,"portfolio_return_curve",["session","strategy_return"])).rows.map(r=>r.values),
    [{session:days[20],strategy_return:0}]);
  const unobserved=structuredClone(partial);
  unobserved.request_id="no-first-trade";
  unobserved.plan.task.strategy.policy.asset="000002.SZ";
  unobserved.plan.task.strategy.schedule={at:"after_close",rule:"every_session"};
  const missing=await call("validate_plan",{plan:unobserved.plan,context:{mode:"historical",run:unobserved.run}});
  assert.equal(missing.valid,false);
  assert.equal(missing.issues[0].code,"OPEN_TIME_UNVERIFIABLE");
  const rejectedOpen=await post(unobserved);
  assert.equal(rejectedOpen.status,422);
  const refusal=(await rejectedOpen.json()).error;
  assert.equal(refusal.code,"INVALID_PLAN");
  assert.equal(refusal.issues[0].code,"OPEN_TIME_UNVERIFIABLE");
  const batch={request_id:"unobserved-batch",batch_kind:"independent_strategies",
    scope:{data_ref:unobserved.run.data_ref,universe_ref:market.input.plan.task.signal.universe_ref,period:unobserved.run.period},
    items:[{item_key:"opening",plan:unobserved.plan,initial_state:unobserved.run.initial_state}]};
  const batchRejection=await rest("/api/research-batches",{method:"POST",body:JSON.stringify(batch)});
  const diagnostic=(await batchRejection.json()).error.issues[0];
  assert.equal(diagnostic.code,"OPEN_TIME_UNVERIFIABLE");
  assert.equal(diagnostic.item_key,"opening");
  assert.equal(diagnostic.path,"/scope/period/observe_through");
  const dynamic=structuredClone(batch);
  dynamic.request_id="dynamic-opening";
  dynamic.items[0].initial_state.amount="1000000.00";
  dynamic.items[0].plan.task.strategy.policy={kind:"top_k_equal_weight",score:market.input.plan.task.signal,k:30,tie_break:"asset_id",fee_budget:"within_target"};
  const dynamicReceipt=await call("submit_research_batch",dynamic);
  await poll();
  const failedBatch=await call("get_research_batch",{id:dynamicReceipt.batch_id});
  assert.equal(failedBatch.state,"failed");
  assert.equal(failedBatch.items[0].error.code,"EXECUTION_FAILED");
  assert.equal(failedBatch.items[0].error.issues[0].code,"OPEN_TIME_UNVERIFIABLE");
  const large=structuredClone(args);
  large.request_id="split-parent";large.plan.task.strategy.policy.amount="10001000.00";
  large.run.initial_state.amount="11000000.00";
  const big=await finish(await call("run_experiment",large));
  const bigEvidence=big.tables.find(t=>t.name==="execution_events").evidence_ref;
  const split=await call("read_evidence",{evidence_ref:bigEvidence,select:["event_id","event_kind","target_shares","filled_shares"]});
  const fills=split.rows.map(r=>r.values).filter(r=>r.event_kind==="filled");
  assert.deepEqual(fills.map(r=>r.filled_shares).sort((x,y)=>x-y),[100,1_000_000]);
  assert.ok(fills.every(r=>r.target_shares===1_000_100 && r.event_id.startsWith(days[21]+".")));
  const b=structuredClone(args);
  b.request_id="cash-takeover";
  b.run.period={decision_from:days[22],decision_to:days[22]};
  b.run.initial_state={kind:"snapshot",account_ref:a.account_snapshot.account_ref};
  const noRead=await clientFor(subject,"research:execute");
  const denied=await noRead.callTool({name:"run_experiment",arguments:b});
  assert.equal(denied.structuredContent.error.code,"FORBIDDEN");
  const gap=structuredClone(b);
  gap.request_id="direct-gap";gap.run.period={decision_from:days[23],decision_to:days[23]};
  assert.equal((await post(gap)).status,422);
  const accepted=await post(b);
  assert.equal(accepted.status,202,await accepted.clone().text());
  const result=await finish(await accepted.json());
  assert.equal(result.return_baseline.as_of,a.account_snapshot.as_of);
  assert.equal(result.return_baseline.net_asset_value,"4999.70");
  assert.equal(result.account_snapshot.cash,"3999.70");
  assert.deepEqual((await table(result.result_ref,"terminal_holdings",["asset","shares","sellable_shares"])).rows[0].values,
    {asset:"000001.SZ",shares:100,sellable_shares:100});
  const hold=structuredClone(b);
  hold.request_id="hold-through-gap";
  hold.run.period.decision_to=days[23];
  hold.plan.task.strategy.policy={kind:"direct_python",universe_ref:"top3000",
    program:{runtime_ref:"python.daily.v5",source:"def hold(data: object, account, state):\n    return None\n\ndecide = hold\n"}};
  const held=await finish(await call("run_experiment",hold));
  assert.equal(held.account_snapshot.cash,"3999.70");
  assert.equal(held.account_snapshot.as_of,days[23]+"T15:00:00+08:00");
  const takeover=structuredClone(b);
  takeover.request_id="after-explicit-hold";
  takeover.run.period={decision_from:days[24],decision_to:days[24]};
  takeover.run.initial_state.account_ref=held.account_snapshot.account_ref;
  const next=await finish(await call("run_experiment",takeover));
  assert.equal(next.return_baseline.as_of,held.account_snapshot.as_of);
  const readonly=await clientFor(subject,"research:read");
  assert.equal((await readonly.callTool({name:"run_experiment",arguments:b})).structuredContent.error.code,"FORBIDDEN");
  assert.equal((await noRead.callTool({name:"run_experiment",arguments:b})).structuredContent.error.code,"FORBIDDEN");
  await env.DB.prepare("INSERT INTO data_versions(data_ref,catalog_ref,manifest_key,published_at) VALUES(?,?,?,?)")
    .bind(market.revised,catalog_ref,"data/versions/"+market.revised+".json","2099-01-01").run();
  const revision=structuredClone(b);revision.request_id="missing-close";revision.run.data_ref=market.revised;
  const rejected=await post(revision);
  assert.equal(rejected.status,422,await rejected.clone().text());
  assert.equal((await rejected.json()).error.path,"/run/initial_state/account_ref");
  delete revision.run.data_ref;
  const compatible=await call("run_experiment",revision);
  assert.equal((await (await rest("/api/experiments/"+compatible.experiment_id)).json()).run.data_ref,data_ref);
});

test("same-stage sales finance whole-lot purchases under either execution time",async t=>{
  const {env,rest,subject,clientFor}=await workspaceClient(t);
  const market=await prepareComputeMarket(t,env,{benchmark:true,rotation:true});
  const poll=market.pollFrom(await nodeBridge(t,env,{rejectRead:key=>key.startsWith("data/")}));
  const {research_sessions:days,catalog_ref,data_ref}=market.manifest;
  const client=await clientFor(subject,"research:read research:execute");
  async function run(args,viaMcp){
    const receipt=viaMcp?(await client.callTool({name:"run_experiment",arguments:args})).structuredContent:
      await (await rest("/api/experiments",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(args)})).json();
    assert.ok(receipt.experiment_id,JSON.stringify(receipt));
    const computed=await poll();
    const detail=await (await rest("/api/experiments/"+receipt.experiment_id)).json();
    assert.equal(detail.state,"succeeded",computed.stderr || JSON.stringify(detail.error));
    return (await client.callTool({name:"read_result",arguments:{result_ref:detail.result_ref}})).structuredContent;
  }
  const seed=cashBacktest(catalog_ref,data_ref,days[17],days[19]);
  seed.run.initial_state.amount="2000.00";
  const strategy=seed.plan.task.strategy;
  strategy.schedule={at:"after_close",every_sessions:10,anchor:"first_decision"};
  strategy.policy.asset="000002.SZ";strategy.policy.amount="2000.00";
  strategy.execution.cost_model_ref="zero_costs_v1";
  const source=await run(seed,false);
  const seedMetrics=(await client.callTool({name:"read_result",arguments:{result_ref:source.result_ref,table:"portfolio_summary",
    select:["metric_id","value"],where:{metric_id:"net_cagr"}}})).structuredContent;
  assert.equal(typeof seedMetrics.rows[0]?.values.value,"number",JSON.stringify(seedMetrics));
  assert.equal(source.account_snapshot.cash,"0.00");
  const score=market.input.plan.task.signal;
  for(const [at,shares,cash] of [["next_open",100,"999.10"],["next_close",200,"198.74"]]){
    const b=structuredClone(seed);b.request_id=at;
    b.run={data_ref,period:{decision_from:days[20],decision_to:days[20],observe_through:days[21]+"T15:00:00+08:00"},
      initial_state:{kind:"snapshot",account_ref:source.account_snapshot.account_ref}};
    b.plan.task.strategy.execution={...strategy.execution,at,cost_model_ref:"cn_a_commission_3bp_v1"};
    b.plan.task.strategy.policy={kind:"top_k_equal_weight",score,k:1,tie_break:"asset_id",fee_budget:"within_target"};
    const report=await run(b,at==="next_open");
    assert.equal(report.account_snapshot.cash,cash);
    const query={result_ref:report.result_ref,table:"terminal_holdings",select:["asset","shares","sellable_shares"]};
    const positions=(await client.callTool({name:"read_result",arguments:query})).structuredContent;
    assert.deepEqual(positions.rows,[{values:{asset:"000001.SZ",shares,sellable_shares:0}}]);
    const params=new URLSearchParams(query.select.map(c=>["select",c]));
    assert.deepEqual(await (await rest("/api/results/"+report.result_ref+"/tables/terminal_holdings?"+params)).json(),positions);
  }
  const registered=(module_ref,params={})=>({kind:"registered",module_ref,params});
  const framework=structuredClone(seed);
  framework.request_id="framework";
  framework.run.period={decision_from:days[20],decision_to:days[21]};
  framework.plan.task.strategy.policy={kind:"framework",universe_ref:score.universe_ref,signals:{momentum:score},modules:{
    universe_selection:registered("universe.all.v1"),alpha:registered("alpha.named.v1",{signal:"momentum"}),
    portfolio_construction:registered("portfolio.top_k.v1",{k:1}),risk_management:registered("risk.pass.v1")}};
  const reply=await run(framework,true);
  const holdings=await (await rest("/api/results/"+reply.result_ref+"/tables/terminal_holdings?select=shares")).json();
  assert.deepEqual(holdings.rows,[{values:{shares:200}}]);
});
