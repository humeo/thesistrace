import assert from "node:assert/strict";
import {test} from "node:test";
import {setTimeout as delay} from "node:timers/promises";
import app from "../index.mjs";
import {callChatTool} from "../research-mcp.mjs";
import {deliverDue} from "../completion-events.mjs";
import {personalWorkspaceClient} from "./personal-workspace-client.mjs";
import {prepareComputeMarket} from "./compute-market.mjs";
import {nodeBridge} from "./cloud-node-bridge.mjs";
import {loadMomentumReport} from "./momentum-fixture.mjs";

async function until(check,label){
  const deadline=Date.now()+20000;
  do{const found=await check();if(found)return found;await delay(35);}while(Date.now()<deadline);
  assert.fail(label);
}

async function publishZero(env,token,id){
  const machine=path=>app.fetch(new Request("https://product.example/internal/compute/"+path,{method:"POST",headers:{Authorization:"Bearer "+token}}),env);
  const lease=await (await machine("claim")).json();
  assert.equal(lease.experiment_id,id);
  const report=await loadMomentumReport(),ref="result_"+lease.lease_id,owner={kind:"experiment",experiment_id:id};
  Object.assign(report.manifest,{result_ref:ref,owner,plan_ref:lease.frozen.plan_ref,data_ref:lease.frozen.run.data_ref});
  report.summary.rows[0].values.value=0;
  report.daily.rows[0].values.rank_ic=0;
  const files={},table_files={};
  for(const page of [report.summary,report.daily]){
    Object.assign(page,{result_ref:ref,owner});
    const key=lease.publish_prefix+page.table+".json";
    const object=await env.REPORTS.put(key,JSON.stringify(page));
    files[page.table]={etag:object.etag,bytes:object.size};
    table_files[page.table]=key;
  }
  await env.REPORTS.put(lease.publish_prefix+"manifest.json",JSON.stringify({manifest:report.manifest,files,table_files}));
  const reply=await machine("experiments/"+id+"/leases/"+lease.lease_id+"/publish");
  assert.equal(reply.status,200,await reply.text());
}

test("Pi reads the published five-day metric, latest request and current grant before following up",async t=>{
  const {env,runtime,account,restFor,subject,clientFor,revoke}=await personalWorkspaceClient(t);
  const market=await prepareComputeMarket(t,env,{benchmark:true});
  const poll=market.pollFrom(await nodeBridge(t,env));
  const {request_id,...factorArgs}=market.input;
  const viewer=await restFor(subject);
  const mcp=await clientFor(subject,"research:read research:execute");
  const read=async(name,args)=>{
    const result=await mcp.callTool({name,arguments:args});
    assert.ok(!result.isError,JSON.stringify(result.structuredContent));return result.structuredContent;
  };
  const api=async(path,body,browser=viewer)=>{
    const response=await browser(path,body===undefined?{}:{method:"POST",body:JSON.stringify(body)});
    const entity=await response.json();assert.ok(response.ok,JSON.stringify(entity));return entity;
  };
  const control=(path,value)=>runtime.fetch("https://fixture.invalid/fixture/"+path,{method:"POST",
    headers:{"x-fixture-object":account.researcher_id},...(value!==undefined && {body:JSON.stringify(value)})});
  const script=async items=>assert.equal((await control("responses",items)).status,204);
  const project=await api("/api/workspace/projects",{title:"带条件的因子研究"});
  const chats="/api/workspace/projects/"+project.id+"/conversations";
  const send=(path,text,device)=>api(path+"/messages",{text,request_id:crypto.randomUUID()},device);
  const after=(path,test)=>until(async()=>{const h=await api(path);return !h.running && test(h) && h;},"Expected conversation result");
  const strategies=async()=>await env.DB.prepare("SELECT experiment_id FROM experiments WHERE kind='strategy_backtest'").all().then(r=>r.results);
  const follow=()=>script(Array.from({length:6},()=>({followUp:true})));
  for(const scenario of ["revoked","zero","changed","positive"]){
    const sid=crypto.randomUUID(),author=await restFor(subject,{sid});
    const chat=chats+"/"+(await api(chats,{title:scenario})).id;
    await script([{tool:"run_experiment",args:factorArgs}]);
    await send(chat,"先测五日 Rank IC，大于零再回测。",author);
    const accepted=await after(chat,h=>h.messages.some(m=>m.kind==="experiment"));
    const id=accepted.messages.find(m=>m.kind==="experiment").experiment_id;
    if(scenario==="changed"){
      await script([{text:"后续只读取指标。"}]);
      await send(chat,"只看指标，取消后续回测。",viewer);
      await after(chat,h=>h.messages.at(-1)?.kind==="assistant");
      assert.equal((await read("get_experiment",{id})).state,"queued");
    }
    const baseline=(await strategies()).length;
    if(scenario==="revoked")await control("pause-decision");
    await follow();
    if(scenario==="zero")await publishZero(env,market.token,id);
    else await poll();
    if(scenario==="positive"){
      // No active browser request, including polling history, until D1 has accepted the derived experiment.
      await until(async()=>(await strategies()).length===baseline+1,"Closed page should not stop a valid session");
      const [{experiment_id}]=await strategies();
      const detail=await read("get_experiment",{id:experiment_id,include_plan:true});
      const source=await read("get_experiment",{id,include_plan:true});
      assert.deepEqual(detail.derived_from,{kind:"experiment",experiment_id:id,result_ref:source.result_ref});
      assert.equal(detail.signals.selection,source.signals.subject);
      await poll();
      await after(chat,h=>h.messages.some(m=>m.experiment_id===experiment_id && m.state==="succeeded"));
    }else{
      if(scenario==="revoked"){
        await until(async()=>await (await control("decision-ready")).json(),"Expected model to read the metric and origin");
        // A different authenticated device remains open. Its session cannot authorize the delayed tool.
        await api(chat);
        assert.equal((await control("revoke-session",{sessionId:sid})).status,204);
        await control("continue-decision");
      }
      const done=await after(chat,h=>{
        const inputs=h.messages.filter(m=>m.experiment_id===id && m.state==="succeeded");
        return inputs.length===1 && h.messages.some(m=>m.kind==="assistant" && m.id>inputs[0].id);
      });
      assert.ok(!done.messages.some(m=>m.kind==="experiment" && m.experiment_id!==id));
      const observed=(await (await control("tool-observations")).json()).filter(row=>row.event==="experiment.finished."+id);
      assert.ok(observed.some(row=>row.tool==="read_result" && row.code===null));
      if(scenario==="revoked")assert.ok(observed.some(row=>row.tool==="run_experiment" && row.code==="FORBIDDEN"));
    }
    const source=await read("get_experiment",{id});
    assert.equal(source.state,"succeeded");
    const report=await read("read_result",{result_ref:source.result_ref,table:"factor_summary"});
    const metric=report.rows.find(r=>r.values.horizon_sessions===5 && r.values.metric_id==="mean_daily_rank_ic").values.value;
    if(scenario==="zero")assert.equal(metric,0);else assert.equal(metric.toFixed(6),"0.997330");
    const event="experiment.finished."+id;
    await env.DB.prepare("UPDATE research_events SET next_delivery=0,delivered_at=NULL WHERE event_id=?").bind(event).run();
    await deliverDue(env);
    const replay=await after(chat,h=>h.messages.some(m=>m.experiment_id===id && m.state==="succeeded"));
    assert.equal(replay.messages.filter(m=>m.experiment_id===id && m.state==="succeeded").length,1);
    assert.equal((await strategies()).length,baseline+(scenario==="positive"?1:0));
    assert.ok(!JSON.stringify(replay).includes(sid));
  }
  const target=await read("run_experiment",{...factorArgs,request_id:crypto.randomUUID()});
  const chat=chats+"/"+(await api(chats,{title:"取消已受理实验"})).id;
  await script([{tool:"cancel_experiment",args:{id:target.experiment_id}},{text:"已提交取消请求。"}]);
  const cancelSession=crypto.randomUUID(),canceller=await restFor(subject,{sid:cancelSession});
  await control("revoke-after-cancel",{sessionId:cancelSession});
  await send(chat,"取消实验 "+target.experiment_id,canceller);
  const cancelled=await after(chat,h=>h.messages.some(m=>m.kind==="experiment" && m.state==="cancelled"));
  assert.equal(cancelled.messages.find(m=>m.kind==="experiment").experiment_id,target.experiment_id);
  assert.equal((await read("get_experiment",{id:target.experiment_id})).state,"cancelled");
  revoke();
  await assert.rejects(()=>mcp.callTool({name:"get_experiment",arguments:{id:target.experiment_id}}));
  assert.equal((await api("/api/experiments/"+target.experiment_id)).state,"cancelled");
  const key=await env.DB.prepare("SELECT request_id FROM experiment_cancellations WHERE experiment_id=?").bind(target.experiment_id).first("request_id");
  assert.equal((await viewer("/api/experiments/"+target.experiment_id,{method:"DELETE",headers:{"Idempotency-Key":crypto.randomUUID()}})).status,204);
  const retry=await callChatTool(env,{subject,owner:true,source:"chat"},"cancel_experiment",{id:target.experiment_id,request_id:key});
  assert.equal(retry.isError,false);
  assert.equal(retry.structuredContent.replayed,true);
  assert.equal(retry._meta.current,null);
});
