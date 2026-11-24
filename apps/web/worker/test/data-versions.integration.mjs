import assert from "node:assert/strict";
import {test} from "node:test";
import {createHash} from "node:crypto";
import {mkdtemp,mkdir,rm,writeFile} from "node:fs/promises";
import {tmpdir} from "node:os";
import {join} from "node:path";
import app from "../index.mjs";
import {workspaceClient} from "./workspace-client.mjs";
import {publishRunFixture} from "./admission-fixture.mjs";
import {mountedDatasetBinding} from "./mounted-dataset-server.mjs";

test("a new experiment selects current data while a replay and a leased job keep the original snapshot",async t=>{
  const {env,rest,clientFor,subject}=await workspaceClient(t);
  const {input,manifest}=await publishRunFixture(env);
  delete input.run.data_ref;
  const client=await clientFor(subject,"research:read research:execute");
  const call=async (name,args)=>{
    const response=await client.callTool({name,arguments:args});
    assert.equal(response.isError,false,JSON.stringify(response.structuredContent));
    return response.structuredContent;
  };
  const idFor=async receipt=>(await call("get_experiment",{id:receipt.experiment_id})).run.data_ref;
  const viaRest=async command=>{
    const response=await rest("/api/experiments",{method:"POST",body:JSON.stringify(command)});
    assert.equal(response.status,202,await response.clone().text());
    return response.json();
  };
  const first=await viaRest(input);
  assert.equal(await idFor(first),"D1");
  const nodeToken=crypto.randomUUID();
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256,role) VALUES(?,?,'research')").bind("test-node",createHash("sha256").update(nodeToken).digest("hex")).run();
  const claim=async ()=>(await app.fetch(new Request("https://product.example/internal/compute/claim",{
    method:"POST",headers:{Authorization:"Bearer "+nodeToken}}),env)).json();
  const original=await claim();
  assert.equal(original.experiment_id,first.experiment_id);
  const version={...manifest,data_ref:"D2"};
  const key="data/D2/admission.json";
  await env.REPORTS.put(key,JSON.stringify(version));
  await env.DB.prepare("INSERT INTO data_versions VALUES(?,?,?,?)")
    .bind(version.data_ref,version.catalog_ref,key,new Date().toISOString()).run();
  assert.deepEqual(await call("run_experiment",input),{...first,replayed:true});
  const newRun={...input,request_id:"run-with-latest"};
  const second=await call("run_experiment",newRun);
  assert.notEqual(second.experiment_id,first.experiment_id);
  assert.equal(await idFor(second),"D2");
  assert.deepEqual(await viaRest(newRun),{...second,replayed:true});
  await env.DB.prepare("UPDATE experiments SET lease_expires=0 WHERE experiment_id=?").bind(first.experiment_id).run();
  const resumed=await claim();
  assert.equal(resumed.experiment_id,first.experiment_id);
  assert.notEqual(resumed.lease_id,original.lease_id);
  assert.equal(resumed.frozen.run.data_ref,"D1");
  assert.deepEqual(resumed.frozen,original.frozen);
  const pinned=await viaRest({...input,request_id:"explicit-D1",run:{...input.run,data_ref:"D1"}});
  assert.notEqual(pinned.experiment_id,first.experiment_id);
  assert.equal(await idFor(pinned),"D1");
  const partial={...version,data_ref:"D3",research_sessions:version.research_sessions.slice(-5)};
  const partialKey="data/D3/admission.json";
  await env.REPORTS.put(partialKey,JSON.stringify(partial));
  await env.DB.prepare("INSERT INTO data_versions VALUES(?,?,?,?)")
    .bind("D3",version.catalog_ref,partialKey,new Date().toISOString()).run();
  assert.equal(await idFor(await viaRest({...input,request_id:"newest-eligible"})),"D2");
});

test("a non-trading decision day is rejected without requesting each historical version over the network",async t=>{
  const {env,rest}=await workspaceClient(t);
  const {input,manifest}=await publishRunFixture(env);
  // Older versions have no matches in the mounted coverage service.
  await env.DB.prepare(`WITH RECURSIVE ids(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM ids WHERE i<1000)
    INSERT INTO data_versions SELECT 'historical-'||i,?,'archives/'||i,'2023-01-01' FROM ids`).bind(manifest.catalog_ref).run();
  const original=env.DATASETS;
  const groups=[];
  env.DATASETS={async fetch(url,options){
    const path=new URL(url).pathname;
    if(path==="/coverage"){
      assert.equal(options.method,"POST");
      const query=JSON.parse(options.body);
      assert.equal(query.decision_from,"2025-08-09");
      assert.equal(query.decision_to,"2025-08-09");
      groups.push(query.refs.length);
      return Response.json({refs:[]});
    }
    assert.ok(!path.startsWith("/archives/"));
    return original.fetch(url,options);
  }};
  delete input.run.data_ref;
  input.run.period={decision_from:"2025-08-09",decision_to:"2025-08-09"};
  const response=await rest("/api/research-plans/validate",{method:"POST",body:JSON.stringify({plan:input.plan,context:{mode:"historical",run:input.run}})});
  assert.equal(response.status,200,await response.clone().text());
  const verdict=await response.json();
  assert.equal(verdict.valid,false);
  assert.equal(verdict.issues[0].code,"INVALID_PLAN");
  assert.equal(groups.reduce((sum,count)=>sum+count,0),1000);
  assert.ok(groups.length<=4,JSON.stringify(groups));
});

test("historical candidates with the same fields but stale coverage are filtered in one call",async t=>{
  const {env,rest}=await workspaceClient(t);
  const {input,manifest,key}=await publishRunFixture(env);
  delete input.run.data_ref;
  const family="equity.eod_price";
  const stale={...manifest,field_coverage:{[family]:{published_through:"2025-08-01",known_gaps:[]}}};
  for(const [ref,stamp] of [["D2","2099-01-01"],["D3","2099-01-02"]]){
    const objectKey="data/versions/"+ref+".json";
    await env.REPORTS.put(objectKey,JSON.stringify({...stale,data_ref:ref}));
    await env.DB.prepare("INSERT INTO data_versions VALUES(?,?,?,?)")
      .bind(ref,manifest.catalog_ref,objectKey,stamp).run();
  }
  const original=env.DATASETS;
  const reads=[];
  env.DATASETS={fetch(url,options){
    reads.push(new URL(url).pathname);
    if(options?.method==="POST")assert.equal(JSON.parse(options.body).coverage[0].family,family);
    return original.fetch(url,options);
  }};
  const response=await rest("/api/experiments",{method:"POST",body:JSON.stringify(input)});
  assert.equal(response.status,202,await response.clone().text());
  const detail=await (await rest("/api/experiments/"+(await response.json()).experiment_id)).json();
  assert.equal(detail.run.data_ref,"D1");
  assert.ok(reads.includes("/"+key));
  assert.ok(!reads.includes("/data/versions/D2.json"));
});

test("historical warmup uses the candidate calendar and ignores missing records older than the match",async t=>{
  const {env,rest}=await workspaceClient(t);
  const {input,manifest}=await publishRunFixture(env);
  const mount=await mkdtemp(join(tmpdir(),"thesistrace-data-coverage-"));
  t.after(()=>rm(mount,{recursive:true,force:true}));
  await mkdir(join(mount,"versions"));
  env.DATASETS=await mountedDatasetBinding(t,mount);
  input.plan.task.signal.expression="rank(pct_change(close, 2))";
  const first=manifest.research_sessions.indexOf(input.run.period.decision_from);
  manifest.family_coverage["equity.eod_price"].start=manifest.research_sessions[first-2];
  const candidate=ref=>join(mount,"versions",ref+".json");
  await writeFile(candidate("D1"),JSON.stringify({...manifest,generation_sha256:"1".repeat(64)}));
  await writeFile(candidate("D2"),JSON.stringify({...manifest,data_ref:"D2",generation_sha256:"2".repeat(64),
    research_sessions:manifest.research_sessions.filter((_,i)=>i!==first-2)}));
  await env.DB.prepare("UPDATE data_versions SET manifest_key='data/versions/D1.json' WHERE data_ref='D1'").run();
  for(const [ref,stamp] of [["D0","2000-01-01"],["D2","2099-01-01"]]){
    await env.DB.prepare("INSERT INTO data_versions VALUES(?,?,?,?)")
      .bind(ref,manifest.catalog_ref,`data/versions/${ref}.json`,stamp).run();
  }
  async function submit(request_id,data_ref){
    return rest("/api/experiments",{method:"POST",body:JSON.stringify({
      ...input,request_id,run:{...input.run,data_ref},
    })});
  }
  for(const [key,ref] of [["calendar-explicit","D1"],["calendar-automatic",undefined]]){
    const accepted=await submit(key,ref);
    assert.equal(accepted.status,202,await accepted.clone().text());
    const detail=await (await rest("/api/experiments/"+(await accepted.json()).experiment_id)).json();
    assert.equal(detail.run.data_ref,"D1");
  }
  await rm(candidate("D1"));
  const rejected=await submit("calendar-unavailable");
  assert.equal(rejected.status,503,await rejected.clone().text());
});
