import assert from "node:assert/strict";
import {test} from "node:test";
import {setTimeout as delay} from "node:timers/promises";
import {createHash} from "node:crypto";
import app from "../index.mjs";
import {deliverDue} from "../completion-events.mjs";
import {restoreControl} from "../recovery-records.mjs";
import {workspaceClient} from "./workspace-client.mjs";
import {personalWorkspaceClient} from "./personal-workspace-client.mjs";
import {prepareComputeMarket} from "./compute-market.mjs";
import {nodeBridge} from "./cloud-node-bridge.mjs";
import {backupD1,restoreD1} from "./restore-fixture.mjs";
import {publishRunFixture} from "./admission-fixture.mjs";
import {stageMomentumAttempt} from "./momentum-fixture.mjs";

async function api(rest,path,body){
  const res=await rest(path,body===undefined?{}:{method:"POST",body:JSON.stringify(body)});
  const data=await res.json();
  assert.ok(res.ok,path+" "+JSON.stringify(data));return data;
}
async function tool(client,name,args){
  const result=await client.callTool({name,arguments:args});
  assert.ok(!result.isError,JSON.stringify(result.structuredContent));return result.structuredContent;
}
async function control(env,id,phase){
  await env.RECOVERY.put(restoreControl,JSON.stringify({id,phase}));
}
async function advance(env,phase){
  for(let i=0;i<100;i++){
    const state=await (await env.RECOVERY.get(restoreControl)).json();
    if(state.phase===phase)return state;
    const work=[];
    app.scheduled({},env,{waitUntil:p=>work.push(p)});
    if(state.phase==="verify_facts")app.scheduled({},env,{waitUntil:p=>work.push(p)});
    await Promise.all(work);
  }
  assert.fail("Recovery did not reach "+phase);
}
async function cycle(env,id,restore){
  await control(env,id,"capture");await advance(env,"paused");
  await restore();
  await control(env,id,"verify");const result=await advance(env,"verified");
  assert.deepEqual(await (await env.RECOVERY.get("cycles/"+id+"/verified.json")).json(),result);
  await control(env,id,"open");return result;
}
test("independent D1 and report-object rollbacks preserve deletion, registration, revocation and evidence deadlines",async t=>{
  const {env,restFor,subject,clientFor,revoke}=await workspaceClient(t);
  const market=await prepareComputeMarket(t,env,{benchmark:true});
  const poll=market.pollFrom(await nodeBridge(t,env));
  t.mock.timers.enable({apis:["Date"],now:new Date("2025-09-01T09:00:00+08:00")});
  let rest=await restFor(subject);
  const registration={request_id:"track-before-restore",data_source_ref:"cn_a_daily",initial_state:{kind:"cash",amount:"5000.00",currency:"CNY"},
    plan:{catalog_ref:market.manifest.catalog_ref,language_version:1,task:{kind:"strategy_backtest",strategy:{
      schedule:{at:"after_close",rule:"every_session"},policy:{kind:"buy_notional",asset:"000001.SZ",amount:"1000.00",currency:"CNY",fee_budget:"in_addition"},
      execution:{at:"next_close",market_rules_ref:"cn_a_daily_lots_v1",cost_model_ref:"cn_a_commission_3bp_v1"}}}}};
  const track=await api(rest,"/api/forward-tests",registration),trackPath="/api/forward-tests/"+track.forward_test_id;
  t.mock.timers.setTime(new Date("2025-09-01T16:00:00+08:00").valueOf());rest=await restFor(subject);
  await api(rest,trackPath+"/refresh",{request_id:"monday"});await poll();
  const trackingReport=(await api(rest,trackPath)).result_ref;
  assert.ok(trackingReport);
  t.mock.timers.reset();rest=await restFor(subject);
  async function run(name){
    const input=structuredClone(market.input);input.request_id=name;input.run.evidence_level="detailed";
    const receipt=await api(rest,"/api/experiments",input);const node=await poll();
    const row=await api(rest,"/api/experiments/"+receipt.experiment_id);
    assert.equal(row.state,"succeeded",node.stderr+JSON.stringify(row.error));return row;
  }
  const healthy=await run("healthy"),damaged=await run("missing-file"),removed=await run("deleted");
  const portfolio=await api(rest,"/api/experiments",{request_id:"opening",plan:registration.plan,run:{data_ref:market.manifest.data_ref,
    initial_state:registration.initial_state,period:{decision_from:"2025-09-01",decision_to:"2025-09-02"}}});
  await poll();
  const portfolioRef=(await api(rest,"/api/experiments/"+portfolio.experiment_id)).result_ref;
  const trades=await env.DB.prepare("SELECT evidence_ref FROM report_evidence WHERE result_ref=? AND table_name='execution_events'").bind(trackingReport).first("evidence_ref");
  // Give the first checkpoint a shorter, still valid retention interval. A subsequent read renews this ledger.
  await env.DB.prepare("UPDATE report_evidence SET expires_at=strftime('%Y-%m-%dT%H:%M:%fZ','now','+2 days') WHERE evidence_ref=?").bind(trades).run();
  const pending=await api(rest,"/api/experiments",{...market.input,request_id:"old-queued"});
  const evidence=await env.DB.prepare("SELECT * FROM report_evidence WHERE result_ref=? AND table_name='execution_events'").bind(portfolioRef).first();
  const deadline=Date.parse(evidence.expires_at),bytes=await (await env.REPORTS.get(evidence.object_key)).arrayBuffer();
  const realNow=Date.now();
  t.mock.timers.enable({apis:["Date"],now:deadline-60000});rest=await restFor(subject);
  const reader=await clientFor(subject,"research:read"),revoked=await clientFor(subject,"research:read");
  const args={evidence_ref:evidence.evidence_ref,limit:1};
  const first=await tool(revoked,"read_evidence",args);
  assert.ok(first.next_cursor);
  const folder=await api(rest,"/api/research-folders",{name:"remove-on-restore",request_id:"make-folder"});
  const image=await backupD1(env.DB);
  t.mock.timers.setTime(realNow);rest=await restFor(subject);
  const readDeadline=()=>env.DB.prepare("SELECT expires_at FROM report_evidence WHERE evidence_ref=?").bind(trades).first("expires_at");
  const oldDeadline=await readDeadline();
  assert.equal((await api(rest,"/api/evidence/"+trades)).availability,"available");
  const renewed=await readDeadline();assert.ok(Date.parse(renewed)>Date.parse(oldDeadline));
  t.mock.timers.setTime(deadline-60000);rest=await restFor(subject);
  const remove=(path,id)=>rest(path,{method:"DELETE",headers:{"Idempotency-Key":id}});
  assert.equal((await remove("/api/research-folders/"+folder.folder_id,"remove-folder")).status,204);
  await api(rest,trackPath+"/stop",{request_id:"stop"});
  assert.equal((await remove(trackPath,"delete-track")).status,204);
  assert.equal((await remove("/api/experiments/"+removed.experiment_id,"delete-experiment")).status,204);
  revoke(revoked);
  await poll();assert.equal((await api(rest,"/api/experiments/"+pending.experiment_id)).state,"succeeded");
  const checked=await cycle(env,"database",async()=>{
    await restoreD1(env.DB,image);
    assert.equal(await env.DB.prepare("SELECT state FROM forward_tests WHERE id=?").bind(track.forward_test_id).first("state"),"active");
    assert.equal((await rest(trackPath)).status,503);
    assert.equal((await rest("/api/experiments",{method:"POST",body:JSON.stringify(market.input)})).status,503);
  });
  assert.equal(checked.held_reports,0);
  const cancel=await rest("/api/experiments/"+pending.experiment_id+"/cancel",{method:"POST",body:JSON.stringify({request_id:"stale-cancel"})});
  assert.equal(cancel.status,503);
  assert.ok(!(await api(rest,"/api/research-folders")).items.some(f=>f.folder_id===folder.folder_id));
  for(const path of [trackPath,"/api/results/"+trackingReport,"/api/experiments/"+removed.experiment_id,"/api/results/"+removed.result_ref])
    assert.equal((await rest(path)).status,404,path);
  assert.deepEqual(await api(rest,"/api/forward-tests",registration),{...track,replayed:true});
  assert.equal(await env.DB.prepare("SELECT count(*) n FROM forward_tests").first("n"),1);
  await assert.rejects(revoked.callTool({name:"read_evidence",arguments:{...args,cursor:first.next_cursor}}));
  assert.ok((await tool(reader,"read_evidence",{...args,cursor:first.next_cursor})).rows.length);
  t.mock.timers.reset();rest=await restFor(subject);
  assert.equal(await readDeadline(),renewed);
  t.mock.timers.enable({apis:["Date"],now:deadline+1000});rest=await restFor(subject);
  await env.REPORTS.delete(evidence.object_key); // Private object lifecycle has already removed the expired rows.
  const broken=await env.DB.prepare("SELECT manifest_key FROM published_results WHERE result_ref=?").bind(damaged.result_ref).first("manifest_key");
  const shard=(await (await env.REPORTS.get(broken)).json()).table_files.factor_summary;
  const audited=await cycle(env,"objects",async()=>{
    await env.REPORTS.put(evidence.object_key,bytes);await env.REPORTS.delete(shard);
    assert.equal((await rest("/api/results/"+healthy.result_ref)).status,503);
  });
  assert.equal(audited.held_reports,1,JSON.stringify(audited));
  assert.equal(await readDeadline(),renewed);
  assert.ok(await env.REPORTS.head(evidence.object_key));
  const expired=await tool(reader,"read_evidence",{...args,cursor:first.next_cursor});
  assert.deepEqual([expired.availability,expired.rows,expired.next_cursor],["expired",[],null]);
  assert.equal((await api(rest,"/api/evidence/"+evidence.evidence_ref)).availability,"expired");
  assert.equal((await rest("/api/results/"+damaged.result_ref)).status,503);
  const rows=await tool(reader,"read_result",{result_ref:healthy.result_ref,table:"factor_daily_stats"});
  assert.deepEqual(rows,await api(rest,"/api/results/"+healthy.result_ref+"/tables/factor_daily_stats"));
  assert.ok(rows.rows.length);
});

test("restoring a Pi object before admission resolves old receipts, preserves uncertainty and deduplicates terminal events",async t=>{
  const {env,rest,runtime,account}=await personalWorkspaceClient(t,{simulateStreaming:false});
  const {input}=await publishRunFixture(env),{request_id,...args}=input;
  const project=await api(rest,"/api/workspace/projects",{title:"Restore"});
  const threads="/api/workspace/projects/"+project.id+"/conversations";
  const thread=threads+"/"+(await api(rest,threads,{title:"Checkpoint"})).id;
  const fixture=(path,value)=>runtime.fetch("https://fixture.invalid/fixture/"+path,{method:"POST",headers:{"x-fixture-object":account.researcher_id},
    ...(value&&{body:JSON.stringify(value)})});
  const model=async steps=>assert.equal((await fixture("responses",steps)).status,204);
  async function idle(){
    const until=Date.now()+15000;
    while(Date.now()<until){
      const history=await api(rest,thread);
      if(!history.running)return history;
      await delay(30);
    }
    assert.fail("Pi did not finish before the deadline");
  }
  const send=async inputId=>{await api(rest,thread+"/messages",{request_id:inputId,text:"Run the factor."});return idle();};
  const count=()=>env.DB.prepare("SELECT count(*) n FROM experiments").first("n");
  assert.equal((await fixture("backup")).status,204);
  const submitted=crypto.randomUUID(),uncertain=crypto.randomUUID();
  const script=callId=>[{tool:"run_experiment",callId,args},{text:"Done"}];
  await model(script("commit"));const history=await send(submitted);
  const receipt=history.messages.find(m=>m.kind==="experiment");
  assert.ok(receipt?.experiment_id,JSON.stringify(history));
  await fixture("drop-write");await model(script("uncertain"));await send(uncertain);
  assert.equal(await count(),1);
  const token=crypto.randomUUID();
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256,role) VALUES(?,?,'research')").bind("restore-test",createHash("sha256").update(token).digest("hex")).run();
  const machine=(path)=>app.fetch(new Request("https://product.example/internal/compute/"+path,{method:"POST",headers:{Authorization:"Bearer "+token}}),env);
  const claim=await (await machine("claim")).json();assert.equal(claim.experiment_id,receipt.experiment_id);
  const result=await stageMomentumAttempt(env.REPORTS,claim);
  await model([{text:"Report completed."}]);
  const published=await machine("experiments/"+claim.experiment_id+"/leases/"+claim.lease_id+"/publish");
  assert.equal(published.status,200,await published.clone().text());await idle();
  const lost=crypto.randomUUID();
  await fixture("lose-reply");await model(script("lost-response"));await send(lost);
  assert.equal(await count(),2);
  const second=await env.DB.prepare("SELECT experiment_id,request_id FROM experiments WHERE experiment_id<>?").bind(claim.experiment_id).first();
  const events=await env.RECOVERY.list({prefix:"facts/events/"});assert.equal(events.objects.length,1);
  const event=await (await env.RECOVERY.get(events.objects[0].key)).json();
  assert.equal(event.event.result_ref,result);
  const deliver=()=>env.WORKSPACES.get(env.WORKSPACES.idFromName(account.researcher_id)).fetch(
    new Request("https://workspace.internal/events",{method:"POST",headers:{"x-workspace-researcher":account.researcher_id},body:JSON.stringify(event.event)}));
  // Lose the last Pi-side acknowledgement after the business transaction was committed.
  const writes=await env.RECOVERY.list({prefix:"facts/chat/"});
  const removed=new Set();
  for(const {key} of writes.objects){
    const record=await (await env.RECOVERY.get(key)).json();
    if(record.input===submitted || record.input===lost){await env.RECOVERY.delete(key);removed.add(record.input);}
  }
  assert.deepEqual(removed,new Set([submitted,lost]));
  await env.RECOVERY.delete(events.objects[0].key);
  await env.DB.prepare("UPDATE research_events SET delivered_at=NULL,next_delivery=0 WHERE event_id=?").bind(event.event.event_id).run();
  const check=await cycle(env,"personal-object",async()=>{
    await assert.rejects(fixture("restore"));
    assert.equal((await deliver()).status,503);
  });
  assert.equal(check.unconfirmed_calls,1,JSON.stringify({calls:(await env.DB.prepare("SELECT conversation_id,input_id,operation,request_id,response IS NULL unknown FROM restored_chat_inputs").all()).results,
    origins:(await env.DB.prepare("SELECT * FROM recovery_request_origins").all()).results,second}));
  const status=async id=>{
    const {calls}=await api(rest,"/api/workspace/recovery/inputs/"+id);assert.equal(calls.length,1);
    return api(rest,"/api/workspace/recovery/requests/"+calls[0].request_id);
  };
  assert.equal((await status(submitted)).receipt.experiment_id,claim.experiment_id);
  const reconciled=await status(lost);assert.equal(reconciled.request_id,second.request_id);assert.equal(reconciled.receipt.experiment_id,second.experiment_id);
  assert.deepEqual([(await status(uncertain)).status,(await status(uncertain)).receipt],["awaiting_reconciliation",null]);
  const restored=await api(rest,thread);
  assert.deepEqual(restored.messages.filter(m=>m.state==="succeeded").map(m=>m.result_ref),[result]);
  assert.equal(restored.awaiting_completion,false);
  const unknown=await status(uncertain);
  const retry=await rest("/api/experiments",{method:"POST",body:JSON.stringify({...args,request_id:unknown.request_id})});
  assert.equal(retry.status,503,await retry.clone().text());
  const before=await (await fixture("model-count")).json();
  assert.deepEqual(await (await deliver()).json(),event.receipt);
  assert.equal(await (await fixture("model-count")).json(),before);
  await model(script("commit"));const recovered=await send(submitted);
  assert.ok(recovered.messages.some(m=>m.kind==="experiment" && m.experiment_id===claim.experiment_id),JSON.stringify(recovered));
  await model(script("uncertain"));await send(uncertain);
  assert.equal(await count(),2);
});

test("a queued completion stays deliverable, a completed model turn stays stopped, and an absent conversation cannot block other researchers",async t=>{
  const {env,rest,restFor,runtime,account}=await personalWorkspaceClient(t,{simulateStreaming:false});
  const {input}=await publishRunFixture(env),{request_id,...args}=input;
  const fx=(path,steps)=>runtime.fetch("https://fixture.invalid/fixture/"+path,{method:"POST",headers:{"x-fixture-object":account.researcher_id},...(steps && {body:JSON.stringify(steps)})});
  await api(rest,"/api/workspace/projects");await fx("backup?point=before-project");
  const project=await api(rest,"/api/workspace/projects",{title:"Events"}),chats="/api/workspace/projects/"+project.id+"/conversations";
  const thread=chats+"/"+(await api(rest,chats,{})).id;
  const send=text=>api(rest,thread+"/messages",{request_id:crypto.randomUUID(),text});
  async function wait(check){
    const until=Date.now()+10000;
    while(Date.now()<until){const h=await api(rest,thread);if(check(h))return h;await delay(25);}
    assert.fail("Timed out waiting for conversation checkpoint");
  }
  await fx("responses",[{tool:"run_experiment",args}]);await send("Run this experiment");
  const id=(await wait(h=>!h.running && h.messages.some(m=>m.experiment_id))).messages.find(m=>m.experiment_id).experiment_id;
  await fx("backup?point=idle");
  await fx("hold-failure");await fx("responses",[{gatedText:"An unrelated response"}]);await send("Explain the methodology");
  await wait(h=>h.running);
  const token=crypto.randomUUID();
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256,role) VALUES(?,?,'research')").bind("queue-node",createHash("sha256").update(token).digest("hex")).run();
  const machine=path=>app.fetch(new Request("https://product.example/internal/compute/"+path,{method:"POST",headers:{Authorization:"Bearer "+token}}),env);
  const claim=await (await machine("claim")).json();const result=await stageMomentumAttempt(env.REPORTS,claim);
  assert.ok((await machine("experiments/"+id+"/leases/"+claim.lease_id+"/publish")).ok);
  const [saved]=(await env.RECOVERY.list({prefix:"facts/events/"})).objects;
  assert.ok(saved);await env.RECOVERY.delete(saved.key);
  await env.DB.prepare("UPDATE research_events SET delivered_at=NULL,next_delivery=0").run();
  await cycle(env,"queued-completion",()=>assert.rejects(fx("restore?point=idle")));
  const decision=()=>env.DB.prepare("SELECT action FROM recovery_event_decisions WHERE event_id=?").bind("experiment.finished."+id).first("action");
  assert.equal(await decision(),"redeliver");
  await fx("hold-failure");await fx("responses",[{gatedText:"Completed report"}]);
  await deliverDue(env);
  await wait(h=>h.running && h.messages.some(m=>m.result_ref===result));
  await fx("backup?point=placed");
  await fx("release");await wait(h=>!h.running && h.messages.some(m=>m.text==="Completed report"));
  const complete=await cycle(env,"older-active-run",()=>assert.rejects(fx("restore?point=placed")));
  assert.equal(complete.held_events,1);assert.equal(await decision(),"hold_workspace");
  assert.equal((await rest(thread)).status,503);
  const peer=await restFor("other-researcher");await api(peer,"/api/researcher/bootstrap",{});
  assert.deepEqual((await api(peer,"/api/workspace/projects")).items,[]);
  assert.equal((await rest("/api/results/"+result)).status,200);
  const unrelated=await cycle(env,"r2-only",async()=>{});
  assert.equal(unrelated.held_events,1);assert.equal(await decision(),"hold_workspace");
  assert.equal((await rest(thread)).status,503);
  const one=await cycle(env,"missing-conversation",()=>assert.rejects(fx("restore?point=before-project")));
  assert.equal(one.held_events,1);assert.equal(await decision(),"held");
  assert.equal((await rest("/api/results/"+result)).status,200);
  assert.equal((await api(rest,"/api/workspace/projects")).items.length,0);
});
