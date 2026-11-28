import assert from "node:assert/strict";
import {createHash,randomBytes} from "node:crypto";
import {unlink} from "node:fs/promises";
import {join} from "node:path";
import {test} from "node:test";
import app from "../index.mjs";
import {workspaceClient} from "./workspace-client.mjs";
import {nodeBridge} from "./cloud-node-bridge.mjs";
import {prepareComputeMarket} from "./compute-market.mjs";

test("a cold replacement publishes the queued Tuesday account on current data once, including after a lost acknowledgment",async t=>{
  const {env,subject,restFor,clientFor}=await workspaceClient(t);
  const market=await prepareComputeMarket(t,env,{benchmark:true,revision:"reprice"});
  const nodeB=randomBytes(32).toString("hex");
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256) VALUES(?,?)").bind("replacement",createHash("sha256").update(nodeB).digest("hex")).run();
  const [fri,mon,tue,wed]=market.manifest.research_sessions.slice(19,23);
  t.mock.timers.enable({apis:["Date"],now:new Date(fri+"T14:00:00+08:00")});
  let rest,client;
  async function at(day){
    if(day)t.mock.timers.setTime(new Date(day+"T16:00:00+08:00").valueOf());
    rest=await restFor(subject);client=await clientFor(subject,"tracking:read tracking:execute tracking:stop");
  }
  await at();
  const account=await (await rest("/api/researcher/bootstrap",{method:"POST"})).json();
  await env.DB.prepare("UPDATE researchers SET plan_tier='pro' WHERE id=?").bind(account.researcher_id).run();
  // Friday targets 25%, Monday 45%, Tuesday zero. Wednesday liquidates only if decision state continued from Monday.
  const source=["from quantgrove import target_weights","def decide(data, account, state):",
    "    state['count'] = state.get('count', 0) + 1","    weight = {1: 0.25, 2: 0.45}.get(state['count'], 0)",
    "    return target_weights({'equity:000001.SZ': weight} if weight else {})"].join("\n");
  const input={data_source_ref:"cn_a_daily",initial_state:{kind:"cash",amount:"5000.00",currency:"CNY"},
    plan:{catalog_ref:market.manifest.catalog_ref,language_version:1,task:{kind:"strategy_backtest",strategy:{
      schedule:{at:"after_close",rule:"every_session"},policy:{kind:"direct_python",universe_ref:"top3000",program:{runtime_ref:"python.daily.v5",source}},
      execution:{at:"next_close",market_rules_ref:"cn_a_daily_lots_v1",cost_model_ref:"cn_a_commission_3bp_v1"}}}}};
  async function tool(name,args){
    const response=await client.callTool({name,arguments:args});assert.equal(response.isError,false,JSON.stringify(response.structuredContent));
    return response.structuredContent;
  }
  const start=async key=>(await tool("start_forward_test",{...input,request_id:key})).forward_test_id;
  const advance=(id,request_id)=>tool("refresh_forward_test",{id,request_id});
  const get=async path=>{const r=await rest(path);assert.equal(r.status,200,await r.clone().text());return r.json();};
  const track=id=>get("/api/forward-tests/"+id);
  const versions=id=>tool("get_forward_test",{id,view:"publications"});
  const ref=async id=>(await track(id)).result_ref;
  const report=result_ref=>tool("read_result",{result_ref});
  const table=async(result_ref,table,select)=>(await tool("read_result",{result_ref,table,select})).rows.map(r=>r.values);
  const events=async result_ref=>(await tool("read_evidence",{evidence_ref:"execution_events."+result_ref,
    select:["session","asset","event_kind","filled_shares","target_shares"]})).rows.map(r=>r.values);
  let loss,claim,path;
  const bridge=await nodeBridge(t,env,{rejectRead:key=>key.startsWith("data/"),async beforeGateway(route){
    if(loss==="before" && route.endsWith("/publish")){path=route;throw new Error("Injected transport loss before commit");}
    if(loss==="switch" && route.endsWith("/publish")){
      await market.publishVersion(market.revised,"2099-01-01");
      loss=null;
    }
  },async observe(route,res){
    if(route.endsWith("/claim") && res.status===200)claim=await res.json();
    if(loss==="after" && route.endsWith("/publish") && res.status===200){path=route;throw new Error("Injected transport loss after commit");}
  }});
  const poll=market.pollFrom(bridge),replacement=market.pollFrom(bridge,nodeB);
  const machine=(route,token)=>app.fetch(new Request("https://product.example"+route,{method:"POST",headers:{Authorization:"Bearer "+token}}),env);
  const normal=await start("uninterrupted"),recovery=await start("interrupted");
  await at(mon);
  for(const id of [normal,recovery]){await advance(id,"mon-"+id);await poll();}
  const monday=await ref(recovery),baseline=(await versions(recovery)).items.length;
  assert.deepEqual(await table(monday,"terminal_holdings",["asset","shares","sellable_shares"]),[{asset:"000001.SZ",shares:100,sellable_shares:0}]);
  assert.ok((await events(monday)).some(e=>e.event_kind==="pending_at_cutoff"));
  assert.equal((await report(monday)).account_snapshot.cash,"3999.70");
  await at(tue);
  await advance(normal,"tuesday-oracle");await poll();const oracle=await ref(normal);
  const receipt=await advance(recovery,"tuesday-fault");
  assert.deepEqual(receipt.target,{from_session:tue,through_session:tue,data_ref:market.manifest.data_ref});
  loss="before";
  await assert.rejects(poll,/500/);const oldPath=path,oldClaim=claim;
  assert.ok(await env.REPORTS.head(oldClaim.publish_prefix+"checkpoint.json"));
  const attempted=await (await env.REPORTS.get(oldClaim.publish_prefix+"account.json")).json();
  assert.equal(attempted.account.cash,"2999.40");
  assert.equal(await ref(recovery),monday);assert.equal((await versions(recovery)).items.length,baseline);
  assert.equal((await report(monday)).account_snapshot.cash,"3999.70");
  assert.deepEqual(await table(monday,"terminal_holdings",["shares","sellable_shares"]),[{shares:100,sellable_shares:0}]);
  await at(wed);
  await advance(normal,"older-input-still-running");
  loss="switch";
  await poll();
  assert.equal((await report(await ref(normal))).data_ref,market.manifest.data_ref);
  assert.equal((await get("/api/data")).data_ref,market.revised);
  const original=market.manifest.generation_sha256;
  await unlink(join(market.dataMount,"manifests","sha256",original.slice(0,2),original+".json"));
  await unlink(join(market.dataMount,"versions",market.manifest.data_ref+".json"));
  await env.DB.prepare("UPDATE forward_advances SET lease_expires=unixepoch()-1 WHERE id=?").bind(oldClaim.advance_id).run();
  loss="after";
  await assert.rejects(replacement,/500/);
  assert.equal(claim.advance_id,oldClaim.advance_id);assert.notEqual(claim.lease_id,oldClaim.lease_id);
  assert.equal(claim.checkpoint.result_ref,monday);assert.deepEqual(claim.frozen.run,{...oldClaim.frozen.run,data_ref:market.revised});
  const accepted=await ref(recovery);
  assert.equal(accepted,"result_"+claim.lease_id);
  const restDetail=await track(recovery),mcpDetail=await tool("get_forward_test",{id:recovery});
  for(const detail of [restDetail,mcpDetail]){assert.equal(detail.decision_through,tue);assert.equal(detail.result_ref,accepted);}
  assert.equal((await report(accepted)).data_ref,market.revised);
  loss=null;
  assert.equal((await machine(oldPath,market.token)).status,409);
  for(let i=0;i<2;i++)assert.deepEqual(await (await machine(path,nodeB)).json(),{result_ref:accepted});
  const history=await versions(recovery);
  assert.equal(history.items.length,baseline+1);
  assert.deepEqual(history.items.map(p=>p.result_ref),[accepted,monday]);
  assert.deepEqual(await events(accepted),await events(oracle));
  assert.deepEqual(await table(accepted,"terminal_holdings",["asset","shares","sellable_shares"]),
    [{asset:"000001.SZ",shares:200,sellable_shares:100}]);
  assert.deepEqual(await table(accepted,"portfolio_daily_account",["session","cash","net_asset_value"]),await table(oracle,"portfolio_daily_account",["session","cash","net_asset_value"]));
  const booked=(await events(accepted)).filter(e=>e.event_kind==="filled");
  assert.equal(booked.length,1);assert.equal(booked[0].session,tue);assert.equal(booked[0].filled_shares,100);
  const next=await advance(recovery,"wednesday");
  assert.deepEqual(next.target,{from_session:wed,through_session:wed,data_ref:market.revised});
  await replacement();
  assert.equal((await track(recovery)).decision_through,wed);
  const wednesday=await ref(recovery);
  assert.equal((await report(wednesday)).data_ref,market.revised);
  assert.deepEqual(await table(wednesday,"terminal_holdings",["asset","shares"]),[]);
  assert.deepEqual((await events(wednesday)).filter(e=>e.event_kind==="filled").map(e=>Math.abs(e.filled_shares)),[200]);
  assert.equal((await report(accepted)).account_snapshot.cash,"2999.40");

  const handover=await rest("/api/experiments",{method:"POST",body:JSON.stringify({
    request_id:"reuse-settled-monday",plan:input.plan,run:{period:{decision_from:tue,decision_to:tue},
      initial_state:{kind:"snapshot",account_ref:(await report(monday)).account_snapshot.account_ref}},
  })});
  assert.equal(handover.status,202,await handover.clone().text());
  const {experiment_id}=await handover.json();
  await replacement();
  const run=await get("/api/experiments/"+experiment_id);
  assert.equal(run.state,"succeeded",JSON.stringify(run.error));
  assert.equal((await get("/api/results/"+run.result_ref)).data_ref,market.revised);
});
