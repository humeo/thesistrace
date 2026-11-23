import assert from "node:assert/strict";
import {test} from "node:test";
import {workspaceClient} from "./workspace-client.mjs";
import {publishRunFixture} from "./admission-fixture.mjs";
import {prepareComputeMarket} from "./compute-market.mjs";
import {nodeBridge} from "./cloud-node-bridge.mjs";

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
    {kind:"market_rules",id:"cn_a_daily_lots_v1"},{kind:"cost_model",id:"cn_a_commission_3bp_v1"}]}));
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
});

test("cash settlement and consecutive strategy handover on the real research node",async t=>{
  const {env,rest,subject,clientFor}=await workspaceClient(t);
  const market=await prepareComputeMarket(t,env,{benchmark:true});
  const poll=market.pollFrom(await nodeBridge(t,env));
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
  const equity=await table(a.result_ref,"portfolio_daily_account",["session","cash","net_asset_value","benchmark_return"]);
  assert.deepEqual(equity.rows.at(-1).values,{session:days[21],cash:"3999.70",net_asset_value:"4999.70",benchmark_return:0.01});
  const holdings=await table(a.result_ref,"terminal_holdings",["asset","shares","sellable_shares"]);
  assert.deepEqual(holdings.rows[0].values,{asset:"000001.SZ",shares:100,sellable_shares:0});
  const evidence=a.tables.find(t=>t.name==="execution_events").evidence_ref;
  const events=await call("read_evidence",{evidence_ref:evidence,select:["event_kind","filled_shares"]});
  assert.deepEqual(events.rows.map(r=>r.values.event_kind).sort(),["filled","pending_at_cutoff"]);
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
    program:{runtime_ref:"python.daily.v5",source:"def decide(data, account, state):\n    return None\n"}};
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
});

test("same-stage sales finance whole-lot purchases under either execution time",async t=>{
  const {env,rest,subject,clientFor}=await workspaceClient(t);
  const market=await prepareComputeMarket(t,env,{benchmark:true,rotation:true});
  const poll=market.pollFrom(await nodeBridge(t,env));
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
