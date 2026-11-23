import assert from "node:assert/strict";
import {createHash,randomBytes} from "node:crypto";
import {test} from "node:test";
import {setTimeout as delay} from "node:timers/promises";
import app from "../index.mjs";
import {validateResponse} from "../contract.mjs";
import {verifyAttemptTable} from "../report-parts.mjs";
import {workspaceClient} from "./workspace-client.mjs";
import {personalWorkspaceClient} from "./personal-workspace-client.mjs";
import {prepareComputeMarket} from "./compute-market.mjs";
import {nodeBridge} from "./cloud-node-bridge.mjs";
import {stageMomentumAttempt} from "./momentum-fixture.mjs";

test("only the current compute lease publishes one readable version and one Pi completion",async t=>{
  const {env,rest,clientFor,subject,runtime,account}=await personalWorkspaceClient(t);
  const market=await prepareComputeMarket(t,env,{benchmark:true});
  const other=randomBytes(32).toString("hex");
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256,role) VALUES(?,?,'research')").bind("node-b",createHash("sha256").update(other).digest("hex")).run();
  const tokens=[market.token,other];
  const client=await clientFor(subject,"research:read research:cancel");
  const call=async(name,args,error=false)=>{
    const reply=await client.callTool({name,arguments:args});
    assert.equal(reply.isError,error,JSON.stringify(reply.structuredContent));
    return reply.structuredContent;
  };
  const api=async(path,body)=>{
    const reply=await rest(path,body?{method:"POST",body:JSON.stringify(body)}:{});
    assert.ok(reply.ok,await reply.clone().text());return reply.json();
  };
  const project=await api("/api/workspace/projects",{title:"发布验收"});
  const chats="/api/workspace/projects/"+project.id+"/conversations";
  const thread=chats+"/"+(await api(chats,{title:"核对正式版本"})).id;
  const steps=async items=>assert.equal((await runtime.fetch("https://fixture.invalid/fixture/responses",{method:"POST",
    headers:{"x-fixture-object":account.researcher_id},body:JSON.stringify(items)})).status,204);
  async function waitHistory(check){
    const end=Date.now()+15000;
    do{const h=await api(thread);if(!h.running && check(h.messages))return h.messages;await delay(30);}while(Date.now()<end);
    assert.fail("The originating conversation did not reach the expected state");
  }
  const receipts=messages=>messages.filter(m=>m.kind==="experiment" && m.state==="queued");
  const {request_id,...args}=market.input;
  async function submit(){
    const before=receipts((await api(thread)).messages).length;
    await steps([{tool:"run_experiment",args}]);
    await api(thread+"/messages",{request_id:crypto.randomUUID(),text:"运行这次因子研究。"});
    return receipts(await waitHistory(messages=>receipts(messages).length===before+1)).at(-1).experiment_id;
  }
  const machine=(token,path,body,binding=env)=>app.fetch(new Request("https://product.example/internal/compute/"+path,{
    method:"POST",headers:{Authorization:"Bearer "+token},body:JSON.stringify(body)}),binding);
  const action=(job,verb)=>"experiments/"+job.experiment_id+"/leases/"+job.lease_id+"/"+verb;
  async function counts(id){
    const row=await env.DB.prepare(`SELECT (SELECT count(*) FROM published_results WHERE owner_id=?) versions,
      (SELECT count(*) FROM report_evidence e JOIN published_results r USING(result_ref) WHERE r.owner_id=?) evidence,
      (SELECT count(*) FROM research_events WHERE experiment_id=?) events`).bind(id,id,id).first();
    return row;
  }
  async function checkState(id,expected,ref){
    const current=await call("get_experiment",{id});
    assert.deepEqual(await api("/api/experiments/"+id),current);
    assert.equal(current.state,expected);assert.equal(current.result_ref,ref);
  }
  async function hidden(ref){
    assert.equal((await call("read_result",{result_ref:ref},true)).error.code,"NOT_FOUND");
    assert.equal((await rest("/api/results/"+ref)).status,404);
  }
  async function oneCompletion(id,state){
    const messages=await waitHistory(ms=>ms.some(m=>m.experiment_id===id && m.starts_turn));
    assert.deepEqual(messages.filter(m=>m.experiment_id===id && m.starts_turn).map(m=>m.state),[state]);
  }
  const id=await submit();
  const race=await Promise.all(tokens.map(token=>machine(token,"claim")));
  assert.deepEqual(race.map(r=>r.status).sort(),[200,204]);
  const winner=race.findIndex(r=>r.status===200),active=tokens[winner],replacement=tokens[1-winner];
  const old=await race[winner].json();
  assert.equal(old.experiment_id,id);
  assert.equal((await machine(replacement,action(old,"renew"))).status,409);
  const staleRef=await stageMomentumAttempt(env.REPORTS,old,{omit:["factor_missing_counts"]});
  assert.equal((await machine(active,action(old,"publish"))).status,503);
  await checkState(id,"running",null);await hidden(staleRef);
  assert.deepEqual(await counts(id),{versions:0,evidence:0,events:0});
  await env.DB.prepare("UPDATE experiments SET lease_expires=unixepoch()-1 WHERE experiment_id=?").bind(id).run();
  for(const verb of ["renew","fail","publish"])
    assert.equal((await machine(active,action(old,verb),verb==="fail"?{reason:"CALCULATION_FAILED"}:undefined)).status,409);
  let fresh,publishedRef,publicationError;
  const origin=await nodeBridge(t,env,{async observe(path,response){
    if(path.endsWith("/claim") && response.status===200)fresh=await response.json();
    if(path.endsWith("/publish")){
      if(response.status===200)publishedRef=(await response.json()).result_ref;
      else publicationError=await response.text();
    }
  },async beforeGateway(path){
    if(!path.endsWith("/publish"))return;
    const key=fresh.publish_prefix+"factor_summary.json";
    assert.equal(await env.REPORTS.put(key,"overwritten",{onlyIf:{etagDoesNotMatch:"*"}}),null);
    const descriptor=await (await env.REPORTS.get(fresh.publish_prefix+"manifest.json")).json();
    assert.ok(validateResponse("read_result",descriptor.manifest));
    assert.deepEqual(descriptor.manifest.tables.filter(t=>t.availability==="available").map(t=>t.name).sort(),
      fresh.frozen.evidence_policy.tables.map(t=>t.table).sort());
    const summary=await env.REPORTS.get(key,{onlyIf:{etagMatches:descriptor.files.factor_summary.etag}});
    assert.equal(summary?.etag,descriptor.files.factor_summary.etag);
    assert.equal(summary?.size,descriptor.files.factor_summary.bytes);
    await checkState(id,"running",null);
    await hidden("result_"+fresh.lease_id);
    assert.equal((await machine(active,action(old,"publish"))).status,409);
  }});
  await steps([{text:"正式报告已发布。"}]);
  await market.pollFrom(origin,replacement)().catch(error=>assert.fail(publicationError??error.stderr));
  assert.equal(fresh.experiment_id,id);assert.notEqual(fresh.lease_id,old.lease_id);
  assert.equal(publishedRef,"result_"+fresh.lease_id);
  const replay=await machine(replacement,action(fresh,"publish"));
  assert.deepEqual(await replay.json(),{result_ref:publishedRef});
  await checkState(id,"succeeded",publishedRef);await hidden(staleRef);
  const report=await call("read_result",{result_ref:publishedRef,table:"factor_summary"});
  assert.equal(report.rows.find(r=>r.values.metric_id==="mean_daily_rank_ic").values.value.toFixed(6),"0.997330");
  assert.deepEqual(await api("/api/results/"+publishedRef+"/tables/factor_summary"),report);
  assert.equal((await call("cancel_experiment",{id,request_id:"after-publication"})).state,"succeeded");
  await oneCompletion(id,"succeeded");
  assert.deepEqual(await counts(id),{versions:1,evidence:1,events:1});

  const cancelId=await submit();
  const claim=await (await machine(active,"claim")).json();
  assert.equal(claim.experiment_id,cancelId);
  const ref=await stageMomentumAttempt(env.REPORTS,claim);
  await steps([{text:"实验已取消。"}]);
  // Let cancellation commit after all file checks, before the publishing transaction.
  const bucket=env.REPORTS;
  let cancelled=false;
  const intercepted={...env,REPORTS:{head:key=>bucket.head(key),async get(key,options){
    const object=await bucket.get(key,options);
    if(!cancelled && key===claim.publish_prefix+"factor_summary.json"){
      cancelled=true;
      assert.equal((await api("/api/experiments/"+cancelId+"/cancel",{request_id:"while-publishing"})).state,"cancelling");
    }
    return object;
  }}};
  assert.equal((await machine(active,action(claim,"publish"),undefined,intercepted)).status,409);
  assert.ok(cancelled);
  assert.equal((await machine(active,action(claim,"publish"))).status,409);
  assert.equal((await machine(replacement,"claim")).status,204);
  await hidden(ref);await checkState(cancelId,"cancelled",null);await oneCompletion(cancelId,"cancelled");
  assert.deepEqual(await counts(cancelId),{versions:0,evidence:0,events:1});

  const interrupted=await submit();
  const prior=await (await machine(active,"claim")).json();
  assert.equal(prior.experiment_id,interrupted);
  const defer={name:"factor_missing_counts"};
  const lostRef=await stageMomentumAttempt(bucket,prior,{rankIC:0.2,defer});
  assert.equal((await machine(active,action(prior,"publish"))).status,503);
  await hidden(lostRef);await checkState(interrupted,"running",null);
  assert.ok(await defer.write());
  let successor;
  const takeover={...env,REPORTS:{head:key=>bucket.head(key),async get(key,options){
    const object=await bucket.get(key,options);
    if(!successor && key===prior.publish_prefix+"factor_summary.json"){
      await env.DB.prepare("UPDATE experiments SET lease_expires=unixepoch()-1 WHERE experiment_id=?").bind(interrupted).run();
      successor=await (await machine(replacement,"claim")).json();
    }
    return object;
  }}};
  assert.equal((await machine(active,action(prior,"publish"),undefined,takeover)).status,409);
  assert.equal(successor.experiment_id,interrupted);
  assert.deepEqual(await counts(interrupted),{versions:0,evidence:0,events:0});
  const finalRef=await stageMomentumAttempt(bucket,successor,{rankIC:0.4});
  await steps([{text:"接手节点已发布。"}]);
  const acks=await Promise.all([machine(replacement,action(successor,"publish")),machine(replacement,action(successor,"publish"))]);
  for(const ack of acks){assert.equal(ack.status,200);assert.equal((await ack.json()).result_ref,finalRef);}
  await checkState(interrupted,"succeeded",finalRef);await hidden(lostRef);
  const rows=await call("read_result",{result_ref:finalRef,table:"factor_summary"});
  assert.equal(rows.rows[0].values.value,0.4);
  await oneCompletion(interrupted,"succeeded");
  assert.deepEqual(await counts(interrupted),{versions:1,evidence:1,events:1});

  for(const [request_id,options] of [["missing-sample-descriptor",{omit:["factor_samples"]}],["stale-table",{previousTable:"factor_daily_stats"}]]){
    const receipt=await api("/api/experiments",{...args,request_id});
    const job=await (await machine(active,"claim")).json();
    assert.equal(job.experiment_id,receipt.experiment_id);
    const broken=await stageMomentumAttempt(bucket,job,options);
    assert.equal((await machine(active,action(job,"publish"))).status,503);
    await hidden(broken);await checkState(job.experiment_id,"running",null);
    assert.deepEqual(await counts(job.experiment_id),{versions:0,evidence:0,events:0});
    await call("cancel_experiment",{id:job.experiment_id,request_id:"end-"+request_id});
  }
  const first=market.manifest.research_sessions[20],last=market.manifest.research_sessions[21];
  const strategy={schedule:{at:"after_close",rule:"every_session"},
    policy:{kind:"buy_notional",asset:"000001.SZ",amount:"1000.00",currency:"CNY",fee_budget:"in_addition"},
    execution:{at:"next_open",market_rules_ref:"cn_a_daily_lots_v1",cost_model_ref:"cn_a_commission_3bp_v1"}};
  const portfolio=await api("/api/experiments",{request_id:"stale-account",
    plan:{catalog_ref:args.plan.catalog_ref,language_version:1,task:{kind:"strategy_backtest",strategy}},
    run:{data_ref:args.run.data_ref,period:{decision_from:first,decision_to:last},initial_state:{kind:"cash",currency:"CNY",amount:"5000.00"}}});
  let badAccountRef,reason;
  const damaged=await nodeBridge(t,env,{transformUpload(key,bytes){
    if(!key.endsWith("/account.json"))return bytes;
    return Buffer.from(bytes.toString().replace(/"account_ref":"account\./,'"account_ref":"oldacct.'));
  },async observe(path,response){
    if(path.endsWith("/claim") && response.status===200)badAccountRef="result_"+(await response.json()).lease_id;
    if(path.endsWith("/publish"))reason=await response.json();
  }});
  await assert.rejects(market.pollFrom(damaged,active)());
  assert.equal(reason.error.message,"The settled account does not match the published report");
  await checkState(portfolio.experiment_id,"running",null);await hidden(badAccountRef);
  assert.deepEqual(await counts(portfolio.experiment_id),{versions:0,evidence:0,events:0});
});

test("row directories bind their table and cannot direct a later page beyond the object",async t=>{
  const {env}=await workspaceClient(t);
  const bucket=env.REPORTS,ref="result_new",table="factor_daily_stats",key="attempts/current/"+table+".json";
  const header=JSON.stringify({view:"rows",table,result_ref:ref,next_cursor:null}).slice(0,-1)+',"rows":[';
  const row=JSON.stringify({values:{rank_ic:0}});
  let data=await bucket.put(key,header+row+","+row+"]}");
  const entries=[0,1].map(i=>({first:i,rows:1,offset:header.length+i*(row.length+1),length:row.length,bounds:{}}));
  const footer={table_key:key,table_bytes:data.size,table_etag:data.etag};
  async function verify(parts,identity){
    const line=JSON.stringify(parts);
    const dir=await bucket.put(key+".index.jsonl",line+"\n"+JSON.stringify(identity));
    return verifyAttemptTable(bucket,key,{bytes:data.size,etag:data.etag,row_index:{
      key:dir.key,etag:dir.etag,bytes:dir.size,groups:[{offset:0,first:0,length:line.length,rows:parts.length,bounds:{}}]}},ref,table);
  }
  assert.equal((await verify(entries,footer)).result_ref,ref);
  await assert.rejects(verify(entries,{...footer,table_etag:"previous-object"}),/unavailable/);
  await assert.rejects(verify([entries[0],{...entries[1],offset:data.size+5}],footer),/unavailable/);
  for(const count of [128,129]){
    const blocks=Array.from({length:count},(_,i)=>({...entries[0],first:i,offset:header.length+i*(row.length+1)}));
    data=await bucket.put(key,header+Array(count).fill(row).join(",")+"]}");
    const checked=verify(blocks,{table_key:key,table_bytes:data.size,table_etag:data.etag});
    if(count===128)assert.equal((await checked).result_ref,ref);
    else await assert.rejects(checked,/unavailable/);
  }
});
