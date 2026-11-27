import assert from "node:assert/strict";
import {test} from "node:test";
import {createHash} from "node:crypto";
import app from "../index.mjs";
import {workspaceClient} from "./workspace-client.mjs";
import {publishRunFixture} from "./admission-fixture.mjs";
import {registerFixtureRelease} from "./dataset-fixture-binding.mjs";

async function computeNode(env){
  const token=crypto.randomUUID();
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256) VALUES(?,?)")
    .bind("test-node",createHash("sha256").update(token).digest("hex")).run();
  return path=>app.fetch(new Request("https://product.example/internal/compute/"+path,{
    method:"POST",headers:{Authorization:"Bearer "+token}}),env);
}

test("the catalog lists one dataset and expires cursors when it is replaced",async t=>{
  const {env,rest}=await workspaceClient(t);
  const {manifest}=await publishRunFixture(env);
  const catalog=async query=>rest("/api/catalog/entries?"+new URLSearchParams(query));
  const first=await (await catalog({limit:"1"})).json();
  assert.ok(first.next_cursor);
  const key="data/versions/D2.json";
  await env.REPORTS.put(key,JSON.stringify({...manifest,data_ref:"D2"}));
  await registerFixtureRelease(env.REPORTS,key);
  assert.deepEqual((await (await catalog({kinds:"dataset",q:"snapshot"})).json()).items.map(row=>row.id),["D2"]);
  assert.deepEqual((await (await catalog({kinds:"dataset",ids:"D1"})).json()).items,[]);
  assert.equal((await catalog({data_ref:"D1"})).status,409);
  const expired=await catalog({limit:"1",cursor:first.next_cursor});
  assert.equal(expired.status,410);
  assert.equal((await expired.json()).error.code,"CURSOR_EXPIRED");
});

test("admission and language catalog documents must match the committed checksums",async t=>{
  const {env,rest}=await workspaceClient(t);
  const {manifest,key}=await publishRunFixture(env);
  await env.REPORTS.put(key,JSON.stringify({...manifest,research_sessions:[]}));
  assert.equal((await rest("/api/data")).status,503);
  await env.REPORTS.put(key,JSON.stringify(manifest));
  assert.equal((await rest("/api/data")).status,200);
  await env.REPORTS.put("data/catalogs/"+manifest.catalog_ref+".json",JSON.stringify({catalog_ref:manifest.catalog_ref,entries:[]}));
  assert.equal((await rest("/api/catalog/entries")).status,503);
});

test("each compute attempt selects the latest eligible data and keeps it until the next claim",async t=>{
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
  assert.equal(await idFor(first),undefined);
  const node=await computeNode(env);
  const claim=async ()=>(await node("claim")).json();
  const version={...manifest,data_ref:"D2"};
  const key="data/D2/admission.json";
  await env.REPORTS.put(key,JSON.stringify(version));
  await registerFixtureRelease(env.REPORTS,key);
  const original=await claim();
  assert.equal(original.experiment_id,first.experiment_id);
  assert.equal(original.frozen.run.data_ref,"D2");
  assert.equal(await idFor(first),"D2");
  assert.deepEqual(await call("run_experiment",input),{...first,replayed:true});
  const newRun={...input,request_id:"run-with-latest"};
  const second=await call("run_experiment",newRun);
  assert.notEqual(second.experiment_id,first.experiment_id);
  assert.equal(await idFor(second),undefined);
  assert.deepEqual(await viaRest(newRun),{...second,replayed:true});
  const list={limit:1,select:["data_ref"]};
  const page=await call("list_experiments",list);
  assert.equal(page.items[0].experiment_id,second.experiment_id);
  assert.equal(page.items[0].data_ref,undefined);
  const revisedKey="data/D3/admission.json";
  await env.REPORTS.put(revisedKey,JSON.stringify({...manifest,data_ref:"D3"}));
  await registerFixtureRelease(env.REPORTS,revisedKey,"2099-01-01");
  assert.equal(await idFor(first),"D2");
  await env.DB.prepare("UPDATE experiments SET lease_expires=0 WHERE experiment_id=?").bind(first.experiment_id).run();
  const resumed=await claim();
  assert.equal(resumed.experiment_id,first.experiment_id);
  assert.notEqual(resumed.lease_id,original.lease_id);
  assert.equal(resumed.frozen.run.data_ref,"D3");
  assert.notEqual(resumed.frozen.compile_hash,original.frozen.compile_hash);
  assert.deepEqual(resumed.frozen.plan,original.frozen.plan);
  assert.equal(await idFor(first),"D3");
  const earlier=await call("list_experiments",{...list,cursor:page.next_cursor});
  assert.equal(earlier.items[0].data_ref,"D2");
  assert.equal((await node("experiments/"+first.experiment_id+"/leases/"+original.lease_id+"/publish")).status,409);
  const retired=await rest("/api/experiments",{method:"POST",body:JSON.stringify({
    ...input,request_id:"retired-D1",run:{...input.run,data_ref:"D1"}})});
  assert.equal(retired.status,409);
  const pinned=await viaRest({...input,request_id:"explicit-D3",run:{...input.run,data_ref:"D3"}});
  const partialKey="data/D4/admission.json";
  await env.REPORTS.put(partialKey,JSON.stringify({...manifest,data_ref:"D4",research_sessions:manifest.research_sessions.slice(-5)}));
  await registerFixtureRelease(env.REPORTS,partialKey);
  assert.equal((await node("claim")).status,204);
  const detail=async id=>(await rest("/api/experiments/"+id)).json();
  assert.equal((await detail(second.experiment_id)).error.code,"INVALID_PLAN");
  assert.equal((await detail(pinned.experiment_id)).error.code,"DATA_REF_UNAVAILABLE");
});

test("a catalog outage leaves the job queued and an unavailable selection cannot block the next job",async t=>{
  const {env,rest}=await workspaceClient(t);
  const {input}=await publishRunFixture(env);
  const submit=async command=>{
    const response=await rest("/api/experiments",{method:"POST",body:JSON.stringify(command)});
    assert.equal(response.status,202,await response.clone().text());
    return response.json();
  };
  const automatic=structuredClone(input);
  delete automatic.run.data_ref;
  const first=await submit(automatic);
  const second=await submit({...input,request_id:"explicit-data"});
  const detail=async id=>(await rest("/api/experiments/"+id)).json();
  const node=await computeNode(env);
  env.DATASETS={fetch:()=>new Response(null,{status:503})};
  assert.equal((await node("claim")).status,503);
  assert.equal((await detail(first.experiment_id)).state,"queued");
  env.DATASETS={fetch:()=>Response.json(null)};
  const next=await node("claim");
  assert.equal(next.status,204);
  assert.equal((await detail(second.experiment_id)).error.code,"DATA_REF_UNAVAILABLE");
  const failed=await detail(first.experiment_id);
  assert.equal(failed.state,"failed");
  assert.equal(failed.error.code,"DATA_REF_UNAVAILABLE");
  assert.equal(await env.DB.prepare("SELECT quota_state FROM experiments WHERE experiment_id=?")
    .bind(first.experiment_id).first("quota_state"),"released");
});

test("coverage and warmup are validated against the current data",async t=>{
  const {env,rest}=await workspaceClient(t);
  const {input,manifest}=await publishRunFixture(env);
  delete input.run.data_ref;
  const validate=async()=>{
    const response=await rest("/api/research-plans/validate",{method:"POST",body:JSON.stringify({
      plan:input.plan,context:{mode:"historical",run:input.run}
    })});
    return response.json();
  };
  assert.equal((await validate()).valid,true);
  const first=manifest.research_sessions.indexOf(input.run.period.decision_from);
  for(const [ref,changes,message] of [
    ["D2",{field_coverage:{"equity.eod_price":{published_through:"2025-08-01",known_gaps:[]}}},/cover/],
    ["D3",{research_sessions:manifest.research_sessions.slice(first)},/warmup/],
  ]){
    const key="data/versions/"+ref+".json";
    await env.REPORTS.put(key,JSON.stringify({...manifest,...changes,data_ref:ref}));
    await registerFixtureRelease(env.REPORTS,key);
    const result=await validate();
    assert.equal(result.valid,false);
    assert.match(result.issues[0].message,message);
  }
});
