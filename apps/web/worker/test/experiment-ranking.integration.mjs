import assert from "node:assert/strict";
import {test} from "node:test";
import contract from "../../../core/src/thesistrace/research-api.schema.json" with {type:"json"};
import {workspaceClient} from "./workspace-client.mjs";
import {publishRunFixture} from "./admission-fixture.mjs";

const key={id:"mean_daily_rank_ic",version:"1",horizon_sessions:5};
const full={from:"2025-01-02",to:"2025-12-31"};
const half={...full,to:"2025-06-30"};
function params(query) {
  const result=new URLSearchParams();
  for(const [k,v] of Object.entries(query)){
    if(Array.isArray(v))for(const value of v)result.append(k,value);
    else result.set(k,typeof v==="object"?JSON.stringify(v):String(v));
  }
  return result;
}

test("both transports rank individual experiments, project actual report periods and preserve page membership",async t=>{
  const {env,subject,account,rest,clientFor,restFor}=await workspaceClient(t);
  const {input}=await publishRunFixture(env);
  const response=await rest("/api/experiments",{method:"POST",body:JSON.stringify(input)});
  const run=await response.json();
  const db=env.DB;
  const template=await db.prepare("SELECT * FROM experiments WHERE experiment_id=?").bind(run.experiment_id).first();
  const example=contract["x-tools"].read_result["x-examples"][0].result;
  const owner=account.researcher_id;
  const named=i=>"factor-"+String(i).padStart(3,"0");
  async function publish(i,value){
    const id=named(i),ref="R"+i;
    const window=i===1?half:full;
    const frozen=JSON.parse(template.frozen_json);
    frozen.run.period={decision_from:window.from,decision_to:window.to,observe_through:window.to+"T15:00:00+08:00"};
    const metric={key:{...key,period:window},unit:"ratio",value,reason:value===null?"no_valid_sessions":null};
    const name=i===1?" 20 日动量 ":i===2?"20 日动量":"因子 "+i;
    const summary=example.tables.find(table=>table.name==="factor_summary");
    const manifest={...example,result_ref:ref,owner:{kind:"experiment",experiment_id:id},plan_ref:template.plan_ref,
      data_ref:template.data_ref,coverage:{...example.coverage,window},tables:[summary]};
    const file=ref+"/summary";
    const values={metric_id:key.id,metric_version:key.version,horizon_sessions:5,value,period_from:window.from,
      period_to:window.to,unit:"ratio",valid_sessions:value===null?0:1,reason:metric.reason};
    const summaryRows=i===1?Array.from({length:25},(_,n)=>({values:{...values,horizon_sessions:n+1,value:n===4?value:0}})):[{values}];
    const stored=await env.REPORTS.put(file,JSON.stringify({table:"factor_summary",result_ref:ref,rows:summaryRows,next_cursor:null}));
    await env.REPORTS.put(ref+"/manifest",JSON.stringify({manifest,table_files:{factor_summary:file},files:{factor_summary:{bytes:stored.size,etag:stored.etag}}}));
    await db.batch([
      db.prepare(`INSERT INTO experiments(experiment_id,researcher_id,request_id,request_hash,data_ref,folder_id,kind,name,hypothesis,
        plan_ref,frozen_json,total_sessions,quota_day,created_at) VALUES(?,?,?,?,?,'folder_default','factor_evaluation',?,?,?,?,1,'2025-12-31',?)`)
        .bind(id,owner,id,id,template.data_ref,name,i===1?"中期溢价":null,template.plan_ref,JSON.stringify(frozen),template.created_at),
      db.prepare("INSERT INTO published_results VALUES(?,?,'experiment',?,?,?,?)").bind(ref,owner,id,name,template.created_at,ref+"/manifest"),
      db.prepare("UPDATE experiments SET state='succeeded',quota_state='consumed',result_ref=?,metrics_json=? WHERE experiment_id=?")
        .bind(ref,JSON.stringify([metric]),id),
    ]);
  }
  for(let i=1;i<=100;i++)await publish(i,i===1?.08:i===2?.06:i===3?0:i===100?null:-Math.ceil(i/2)/100);
  const mcp=await clientFor(subject,"research:read");
  const list=async q=>{
    const r=await mcp.callTool({name:"list_experiments",arguments:q});
    assert.equal(r.isError,false,JSON.stringify(r.structuredContent));
    return r.structuredContent;
  };
  const read=async query=>{
    const result=await rest("/api/experiments?"+params(query));
    assert.equal(result.status,200,await result.clone().text());
    return result.json();
  };
  const q={metric:{key},limit:10};
  const first=await list(q);
  const numbered=async (page,snapshot)=>{
    const response=await rest("/api/workspace/records?"+params({...q,page,...(snapshot && {snapshot})}));
    assert.equal(response.status,200,await response.clone().text());
    return response.json();
  };
  const firstNumbered=await numbered(1);
  assert.deepEqual(firstNumbered.items,first.items);
  assert.ok(firstNumbered.total>10);
  // A later first-page request receives its own cursor deadline.
  const laterRequest = Date.now() + 2000;
  const clock = t.mock.method(Date, "now", () => laterRequest);
  const restFirst = await read(q).finally(() => clock.mock.restore());
  assert.deepEqual(restFirst.items, first.items);
  assert.equal(typeof restFirst.next_cursor, "string");
  assert.equal(typeof first.next_cursor, "string");
  assert.deepEqual(first.items.map(row=>row.experiment_id),Array.from({length:10},(_,i)=>named(i+1)));
  assert.deepEqual(first.items.slice(0,3).map(r=>r.metrics[0].value),[.08,.06,0]);
  for(const row of first.items){
    const table=await rest("/api/results/"+row.result_ref+"/tables/factor_summary?"+params({select:["value","period_from","period_to"],
      where:{metric_id:key.id,horizon_sessions:5}}));
    assert.equal(table.status,200,await table.clone().text());
    const {values}=(await table.json()).rows[0];
    assert.deepEqual(values,{value:row.metrics[0].value,period_from:row.metrics[0].key.period.from,period_to:row.metrics[0].key.period.to});
  }
  const exact=await read({metric:{key:{...key,period:half}}});
  assert.deepEqual(exact.items.map(r=>r.experiment_id),[named(1)]);
  assert.deepEqual((await list({metric:{key:{...key,horizon_sessions:1}}})).items,[]);
  const asOf=await list({...q,order_by:{field:"metric",direction:"asc"},limit:1});
  assert.notEqual(asOf.items[0].metrics[0].value,null);
  assert.equal((await list({metric:{key,min:0,max:0}})).items[0].experiment_id,named(3));
  assert.deepEqual((await list({filters:{q:"中期溢价"}})).items.map(r=>r.experiment_id),[named(1)]);
  assert.equal((await list({filters:{q:"20 日动量"}})).items.length,2);
  assert.ok((await list({filters:{q:"pct_change"},limit:100})).items.length>1);
  const projected=await list({...q,select:["name"]});
  assert.deepEqual(Object.keys(projected.items[0]).sort(),["experiment_id","name","state"]);
  const change=await rest("/api/experiments/"+named(11),{method:"PATCH",body:JSON.stringify({request_id:"rename",name:"已改名"})});
  assert.equal(change.status,200);
  await publish(101,1);
  const next=await read({...q,cursor:first.next_cursor,order_by:{field:"metric",direction:"desc"}});
  const mcpNext = await list({...q, cursor: restFirst.next_cursor});
  assert.deepEqual(mcpNext.items, next.items);
  const secondNumbered=await numbered(2,firstNumbered.snapshot);
  assert.deepEqual(secondNumbered.items,next.items);
  assert.equal(secondNumbered.total,firstNumbered.total);
  assert.equal((await numbered(1)).total,firstNumbered.total+1);
  assert.equal(next.items[0].experiment_id,named(11));
  assert.equal(next.items[0].name,"因子 11");
  assert.equal((await read(q)).items[0].experiment_id,named(101));
  const denied=await rest("/api/experiments?"+params({...q,cursor:first.next_cursor,select:["name"]}));
  assert.equal(denied.status,422);
  const other=await restFor("another-owner");
  assert.equal((await other("/api/experiments?"+params({...q,cursor:first.next_cursor}))).status,422);
  assert.deepEqual((await (await other("/api/experiments?"+params(q))).json()).items,[]);
  if(process.env.THESISTRACE_TEST_DESKTOP==="1"){
    const {checkRankingDesktop}=await import("./workspace-desktop.mjs");
    await checkRankingDesktop(t,rest);
  }
  const remove=await rest("/api/experiments/"+named(1),{method:"DELETE",headers:{"Idempotency-Key":"delete-winning-run"}});
  assert.equal(remove.status,204);
  assert.equal((await rest("/api/results/R1")).status,404);
  for(const [id,time] of [["early","2025-09-01T11:00:00.000001+08:00"],["late","2025-09-01T03:00:00.000002Z"]]){
    await db.prepare("INSERT INTO published_results VALUES(?,?,'experiment',?,'保留历史',?,?)").bind(id,owner,id,time,"archive/"+id).run();
  }
  const chronology={filters:{q:"保留历史"},limit:1,select:["created_at","result_ref"]};
  const latest=await list(chronology);
  assert.equal(latest.items[0].experiment_id,"late");
  assert.equal((await read({...chronology,cursor:latest.next_cursor})).items[0].created_at,"2025-09-01T11:00:00.000001+08:00");
});
