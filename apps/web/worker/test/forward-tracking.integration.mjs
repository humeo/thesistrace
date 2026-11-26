import assert from "node:assert/strict";
import {test} from "node:test";
import {createHash} from "node:crypto";
import app from "../index.mjs";
import {workspaceClient} from "./workspace-client.mjs";
import {prepareComputeMarket} from "./compute-market.mjs";
import {nodeBridge} from "./cloud-node-bridge.mjs";
import {firstSession,readyInterval} from "../forward-inputs.mjs";

test("registration uses the first exchange close strictly after the request",()=>{
  const sessions=["2025-08-29","2025-09-01","2025-09-02"];
  for(const [time,expected] of [["2025-08-29T14:59:59","2025-08-29"],["2025-08-29T15:00:00","2025-09-01"],
    ["2025-08-29T15:01:00","2025-09-01"],["2025-08-31T09:00:00","2025-09-01"]])
    assert.equal(firstSession(sessions,new Date(time+"+08:00")),expected);
});

test("an empty cash account also requires its prior published day in the new generation",()=>{
  const days=["2025-09-01","2025-09-02","2025-09-03"];
  const result=readyInterval({first_session:days[0],decision_through:days[1]},{warmup:0},
    {research_sessions:[days[0],days[2]],data_coverage:{published_through:days[2]},data_ref:"new"},
    {days,coverage:{}},new Date(days[2]+"T16:00:00+08:00"));
  assert.equal(result.target,null);
  assert.deepEqual(result.reason.missing_input,{session:days[1],catalog_id:"close"});
});

test("manual progression keeps the closing account, historical reports and delegated visibility",async t=>{
  const {env,subject,restFor,clientFor}=await workspaceClient(t);
  const market=await prepareComputeMarket(t,env,{benchmark:true,revision:"reprice",basisGap:true,
    fieldWatermark:{family:"equity.eod_price",through:"2025-09-02"}});
  let claimed,breakCheckpoint=true;
  const poll=market.pollFrom(await nodeBridge(t,env,{async observe(route,res){
    if(route.endsWith("/claim") && res.status===200)claimed=await res.json();
  },async beforeGateway(route){
    if(!route.endsWith("/publish") || !breakCheckpoint)return;
    breakCheckpoint=false;
    const key=claimed.publish_prefix+"manifest.json",envelope=await (await env.REPORTS.get(key)).json();
    const meta=envelope.checkpoint,original=await (await env.REPORTS.get(meta.key)).text();
    const invalid=JSON.stringify({...JSON.parse(original),closing_performance:{},continuation:{}});
    const stored=await env.REPORTS.put(meta.key,invalid);
    await env.REPORTS.put(key,JSON.stringify({...envelope,checkpoint:{...meta,bytes:stored.size,etag:stored.etag,sha256:createHash("sha256").update(invalid).digest("hex")}}));
    const rejection=await app.fetch(new Request("https://product.example"+route,{method:"POST",headers:{Authorization:"Bearer "+market.token}}),env);
    assert.equal(rejection.status,503);
    assert.equal(await env.DB.prepare("SELECT count(*) AS n FROM forward_publications").first("n"),0);
    await env.REPORTS.put(meta.key,original);await env.REPORTS.put(key,JSON.stringify(envelope));
  }}));
  t.mock.timers.enable({apis:["Date"],now:new Date("2025-09-01T09:00:00+08:00")});
  const [mon,tue,wed]=market.manifest.research_sessions.slice(20,23);
  const command={request_id:"new-track",data_source_ref:"cn_a_daily",initial_state:{kind:"cash",amount:"5000.00",currency:"CNY"},
    plan:{catalog_ref:market.manifest.catalog_ref,language_version:1,task:{kind:"strategy_backtest",strategy:{
      schedule:{at:"after_close",rule:"every_session"},policy:{kind:"buy_notional",asset:"000001.SZ",amount:"1000.00",currency:"CNY",fee_budget:"in_addition"},
      execution:{at:"next_close",market_rules_ref:"cn_a_daily_lots_v1",cost_model_ref:"cn_a_commission_3bp_v1"}}}}};
  const writer=()=>clientFor(subject,"tracking:read tracking:execute tracking:stop");
  async function call(client,name,args){
    const res=await client.callTool({name,arguments:args});
    assert.equal(res.isError,false,JSON.stringify(res.structuredContent));
    return res.structuredContent;
  }
  let client=await writer(),rest=await restFor(subject);
  const accepted=await call(client,"start_forward_test",command),id=accepted.forward_test_id;
  assert.equal(accepted.first_session,mon);
  const path="/api/forward-tests/"+id;
  const post=(path,args)=>rest(path,{method:"POST",body:JSON.stringify(args)});
  const read=async path=>{
    const res=await rest(path);const body=await res.json();
    assert.equal(res.status,200,JSON.stringify(body));return body;
  };
  const start=await read(path);
  assert.equal(start.first_session,mon);assert.equal(start.result_ref,null);assert.deepEqual(start.initial_state,command.initial_state);
  assert.equal((await post("/api/forward-tests",{...command,request_id:"factor",plan:market.input.plan})).status,422);
  async function evening(day){
    t.mock.timers.setTime(new Date(day+"T16:00:00+08:00").valueOf());
    client=await writer();rest=await restFor(subject);
  }
  const refresh=key=>call(client,"refresh_forward_test",{id,request_id:key});
  async function finish(through){
    const {stderr}=await poll();
    const track=await read(path);
    assert.equal(track.decision_through,through,stderr+" "+JSON.stringify(track.last_advance)+" "+JSON.stringify(track.blocked_reason));
    return {track,report:await read("/api/results/"+track.result_ref)};
  }
  await evening(mon);
  const first=await refresh("monday");assert.equal(first.target?.through_session,mon,JSON.stringify(first));
  const monday=await finish(mon);
  const cards=async()=>read("/api/workspace/tracks");
  const metricRoute=ref=>"/api/workspace/tracks/"+id+"/reports/"+ref+"/metrics";
  const firstCard=(await cards()).items.find(r=>r.id===id);
  assert.equal(firstCard.name,"000001.SZ 定额买入策略");
  assert.equal(firstCard.result_ref,monday.track.result_ref);
  const firstMetrics=await read(metricRoute(firstCard.result_ref));
  assert.deepEqual(firstMetrics,{daily_return:0,cumulative_return:0,max_drawdown:0});
  assert.deepEqual(await read(metricRoute(firstCard.result_ref)),firstMetrics);
  assert.equal((await cards()).items[0].indexed_ref,firstCard.result_ref);

  assert.equal(monday.report.account_snapshot.cash,"5000.00");
  await evening(wed);
  const next=await (await post(path+"/refresh",{request_id:"to-tuesday"})).json();
  assert.deepEqual(next.target,{from_session:tue,through_session:tue,data_ref:market.manifest.data_ref},JSON.stringify(next));
  const tuesday=await finish(tue);
  assert.equal(tuesday.report.account_snapshot.cash,"3999.70");
  const secondMetrics=await read(metricRoute(tuesday.track.result_ref));
  assert.ok(secondMetrics.daily_return<0);
  assert.equal(secondMetrics.cumulative_return,secondMetrics.daily_return);
  assert.ok(Math.abs(secondMetrics.max_drawdown+secondMetrics.daily_return)<1e-10);
  const another=await restFor("other-owner");
  assert.deepEqual((await (await another("/api/workspace/tracks")).json()).items,[]);
  assert.equal((await another(metricRoute(tuesday.track.result_ref))).status,404);

  const wait=await refresh("still-waiting");
  assert.equal(wait.outcome,"waiting_for_data");assert.equal(wait.reason.missing_input.session,wed);
  assert.ok(["open","close"].includes(wait.reason.missing_input.catalog_id));
  await env.DB.prepare("INSERT INTO data_versions VALUES(?,?,?,?)").bind(market.gap,market.manifest.catalog_ref,"data/versions/"+market.gap+".json","2098-01-01T00:00:00Z").run();
  await market.certifyForward(market.gap);
  const missingBasis=await refresh("missing-settlement-basis");
  assert.equal(missingBasis.outcome,"waiting_for_data",JSON.stringify(missingBasis));
  assert.deepEqual(missingBasis.reason.missing_input,{session:tue,catalog_id:"equity.adjustment_factor"});
  await env.DB.prepare("INSERT INTO data_versions VALUES(?,?,?,?)").bind(market.revised,market.manifest.catalog_ref,"data/versions/"+market.revised+".json","2099-01-01T00:00:00Z").run();
  await market.certifyForward(market.revised);
  for(let i=0;i<2;i++)assert.equal((await read(path)).decision_through,tue);
  if(process.env.THESISTRACE_TEST_DESKTOP==="1"){
    const {checkTrackingDesktop}=await import("./workspace-desktop.mjs");
    await checkTrackingDesktop(t,rest,id,tue);
  }
  assert.equal((await read(path)).decision_through,tue);
  assert.equal((await refresh("to-wednesday")).target.from_session,wed);
  const wednesday=await finish(wed);
  // Tuesday costs 100 × 10.00 + 0.30, Wednesday costs 100 × 9.90 + 0.30.
  assert.equal(wednesday.report.account_snapshot.cash,"3009.40");
  assert.deepEqual(wednesday.report.return_baseline,monday.report.return_baseline);
  assert.deepEqual(wednesday.report.benchmark_baseline,monday.report.benchmark_baseline);
  const history=await call(client,"get_forward_test",{id,view:"publications",limit:2});
  assert.deepEqual(history.items.map(x=>x.result_ref),[wednesday.track.result_ref,tuesday.track.result_ref]);
  assert.equal((await read(path+"?view=publications&limit=2&cursor="+encodeURIComponent(history.next_cursor))).items[0].result_ref,monday.track.result_ref);
  assert.deepEqual((await call(client,"list_forward_tests",{})).items.map(r=>r.forward_test_id),[id]);
  const readOnly=await clientFor(subject,"tracking:read"),historical=await clientFor(subject,"research:read"),other=await clientFor("user_other_owner","tracking:read");
  const query={result_ref:wednesday.track.result_ref,table:"input_versions",select:["session","data_ref"],limit:2};
  const sources=await call(readOnly,"read_result",query);
  assert.deepEqual(sources.rows.map(r=>r.values),[mon,tue].map(session=>({session,data_ref:market.manifest.data_ref})));
  assert.deepEqual((await call(readOnly,"read_result",{...query,cursor:sources.next_cursor})).rows[0].values,{session:wed,data_ref:market.revised});
  const ref=tuesday.track.result_ref;
  // A long report can seek by date without opening an unrelated, temporarily unavailable segment.
  const mondayKey=await env.DB.prepare("SELECT manifest_key FROM published_results WHERE result_ref=?").bind(monday.track.result_ref).first("manifest_key");
  const mondayBytes=await (await env.REPORTS.get(mondayKey)).arrayBuffer();await env.REPORTS.delete(mondayKey);
  assert.equal((await call(readOnly,"read_result",{result_ref:wednesday.track.result_ref,table:"portfolio_daily_account",where:{session:wed},select:["session"]})).rows[0].values.session,wed);
  await env.REPORTS.put(mondayKey,mondayBytes);
  const midKey=await env.DB.prepare("SELECT manifest_key FROM published_results WHERE result_ref=?").bind(ref).first("manifest_key");
  const midBytes=await (await env.REPORTS.get(midKey)).arrayBuffer();await env.REPORTS.delete(midKey);
  const disjoint=await call(readOnly,"read_result",{result_ref:wednesday.track.result_ref,table:"portfolio_daily_account",where:{session:{in:[mon,wed]}},select:["session"]});
  assert.deepEqual(disjoint.rows.map(r=>r.values.session),[mon,wed]);
  await env.REPORTS.put(midKey,midBytes);
  const daily=await call(readOnly,"read_result",{result_ref:ref,table:"portfolio_daily_account",select:["session","cash"],limit:5});
  assert.deepEqual(daily.rows.map(r=>r.values),[{session:mon,cash:"5000.00"},{session:tue,cash:"3999.70"}]);
  const retainedRef="retained-track-report",storedKey="retained/complete-manifest.json",dailyKey="retained/daily-table.json";
  const retainedPage={...daily,result_ref:retainedRef},raw=await env.REPORTS.put(dailyKey,JSON.stringify(retainedPage));
  const name="portfolio_daily_account";
  const retained={...tuesday.report,result_ref:retainedRef,owner:{kind:"forward_test",forward_test_id:"prior-tracker"},tables:tuesday.report.tables.filter(t=>t.name===name)};
  await env.REPORTS.put(storedKey,JSON.stringify({manifest:retained,table_files:{[name]:dailyKey},files:{[name]:{etag:raw.etag,bytes:raw.size}}}));
  await env.DB.prepare("INSERT INTO published_results(result_ref,researcher_id,owner_kind,owner_id,name,published_at,manifest_key) SELECT ?,id,'forward_test','prior-tracker','Retained','2025-01-01',? FROM researchers WHERE workos_subject=?")
    .bind(retainedRef,storedKey,subject).run();
  assert.deepEqual((await call(readOnly,"read_result",{result_ref:retainedRef,table:name,select:["session","cash"]})).rows,daily.rows);
  const holding=await call(readOnly,"read_result",{result_ref:wednesday.track.result_ref,table:"terminal_holdings",select:["shares","sellable_shares"]});
  assert.deepEqual(holding.rows[0].values,{shares:200,sellable_shares:100});
  const event=tuesday.report.tables.find(t=>t.name==="execution_events").evidence_ref;
  // Use the database clock for a retention boundary independent of the simulated trading dates.
  await env.DB.prepare("UPDATE report_evidence SET expires_at=strftime('%Y-%m-%dT%H:%M:%fZ','now','+1 day') WHERE evidence_ref=?").bind(event).run();
  const expiry=()=>env.DB.prepare("SELECT expires_at FROM report_evidence WHERE evidence_ref=?").bind(event).first("expires_at");
  const original=await expiry();
  await error(historical,{result_ref:ref},"FORBIDDEN");await read("/api/results/"+ref);
  assert.equal(await expiry(),original);
  assert.equal((await call(readOnly,"read_evidence",{evidence_ref:event})).availability,"available");
  assert.ok(await expiry()>original);
  async function error(client,query,code){assert.equal((await client.callTool({name:"read_result",arguments:query})).structuredContent.error.code,code);}
  await error(historical,{...query,cursor:sources.next_cursor},"FORBIDDEN");
  await error(other,{result_ref:ref},"NOT_FOUND");
  await env.DB.prepare("INSERT INTO published_results(result_ref,researcher_id,owner_kind,owner_id,name,published_at,manifest_key) SELECT 'private-history',id,'experiment','old-exp','old','2025-09-01','artifact' FROM researchers WHERE workos_subject=?").bind(subject).run();
  await error(readOnly,{result_ref:"private-history"},"FORBIDDEN");
  assert.equal((await call(client,"stop_forward_test",{id,request_id:"stop"})).state,"stopped");
  assert.equal((await read("/api/results/"+ref)).result_ref,ref);
  for(let i=0;i<2;i++)assert.equal((await rest(path,{method:"DELETE",headers:{"Idempotency-Key":"delete"}})).status,204);
  const explicit=structuredClone(command);explicit.plan.task.strategy.execution.unfilled="cancel_remainder";
  const replay=await call(client,"start_forward_test",explicit);
  assert.equal(replay.forward_test_id,id);assert.ok(replay.replayed);
  assert.equal((await rest(path)).status,404);
  await error(readOnly,{...query,cursor:sources.next_cursor},"NOT_FOUND");
  assert.deepEqual((await call(client,"list_forward_tests",{})).items,[]);

  // Downgrade retains the chosen slot until stopping finishes, including with both nodes offline.
  const tier=value=>env.DB.prepare("UPDATE researchers SET plan_tier=? WHERE workos_subject=?").bind(value,subject).run();
  await tier("pro");
  const a=(await call(client,"start_forward_test",{...command,request_id:"slot-a"})).forward_test_id;
  const b=(await call(client,"start_forward_test",{...command,request_id:"slot-b"})).forward_test_id;
  await tier("free");await evening(market.manifest.research_sessions[23]);
  const runSlot=(id,key,selected_ids)=>post("/api/forward-tests/"+id+"/refresh",{request_id:key,...(selected_ids&&{selected_ids})});
  assert.equal((await runSlot(a,"choose")).status,409);
  assert.equal((await runSlot(a,"keep-a",[a])).status,200);
  assert.equal((await runSlot(b,"swap-b",[b])).status,422);
  const machine=route=>app.fetch(new Request("https://product.example/internal/compute/"+route,{method:"POST",headers:{Authorization:"Bearer "+market.token}}),env);
  const lease=await (await machine("claim")).json();assert.equal(lease.forward_test_id,a);
  assert.equal((await call(client,"stop_forward_test",{id:a,request_id:"stop-running"})).state,"stopping");
  assert.equal((await runSlot(b,"early-b",[b])).status,422);
  await env.DB.prepare("UPDATE forward_advances SET lease_expires=unixepoch()-1 WHERE id=?").bind(lease.advance_id).run();
  const tasks=[];app.scheduled({},env,{waitUntil:task=>tasks.push(task)});await Promise.all(tasks);
  assert.equal((await read("/api/forward-tests/"+a)).state,"stopped");assert.equal((await runSlot(b,"now-b")).status,200);
});
