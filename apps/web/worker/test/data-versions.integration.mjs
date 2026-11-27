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
import {addFixtureReleases,registerFixtureRelease} from "./dataset-fixture-binding.mjs";

async function computeNode(env){
  const token=crypto.randomUUID();
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256) VALUES(?,?)")
    .bind("test-node",createHash("sha256").update(token).digest("hex")).run();
  return path=>app.fetch(new Request("https://product.example/internal/compute/"+path,{
    method:"POST",headers:{Authorization:"Bearer "+token}}),env);
}

test("catalog paging stays on its published snapshot while a new release becomes visible",async t=>{
  const {env,rest}=await workspaceClient(t);
  const {manifest}=await publishRunFixture(env);
  async function publish(ref,date) {
    const key="data/versions/"+ref+".json";
    await env.REPORTS.put(key,JSON.stringify({...manifest,data_ref:ref}));
    await registerFixtureRelease(env.REPORTS,key,date);
  }
  async function catalog(query) {
    const response=await rest("/api/catalog/entries?"+new URLSearchParams({kinds:"dataset",limit:"1",...query}));
    assert.equal(response.status,200,await response.clone().text());
    return response.json();
  }
  await publish("D3","2099-01-01");
  const first=await catalog({q:"snapshot"});
  assert.deepEqual(first.items.map(row=>row.id),["D1"]);
  assert.equal(first.data_ref,"D3");
  await publish("D2","2099-01-02");
  const second=await catalog({q:"snapshot",cursor:first.next_cursor});
  assert.deepEqual(second.items.map(row=>row.id),["D3"]);
  assert.equal(second.next_cursor,null);
  assert.deepEqual((await catalog({ids:"D2"})).items.map(row=>row.id),["D2"]);
  const mixed=await rest("/api/catalog/entries?kinds=dataset&ids=D2&ids=unlisted%2Fsymbol");
  assert.equal(mixed.status,200);
  assert.deepEqual((await mixed.json()).items.map(row=>row.id),["D2"]);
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
  const pinned=await viaRest({...input,request_id:"explicit-D1",run:{...input.run,data_ref:"D1"}});
  assert.notEqual(pinned.experiment_id,first.experiment_id);
  assert.equal(await idFor(pinned),"D1");
  const partial={...version,data_ref:"D4",research_sessions:version.research_sessions.slice(-5)};
  const partialKey="data/D4/admission.json";
  await env.REPORTS.put(partialKey,JSON.stringify(partial));
  await registerFixtureRelease(env.REPORTS,partialKey,"2099-01-02");
  assert.equal((await claim()).frozen.run.data_ref,"D3");
  assert.equal(await idFor(second),"D3");
  assert.equal((await claim()).frozen.run.data_ref,"D1");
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
  env.DATASETS={fetch:()=>Response.json({rows:[]})};
  const next=await node("claim");
  assert.equal(next.status,200);
  assert.equal((await next.json()).experiment_id,second.experiment_id);
  const failed=await detail(first.experiment_id);
  assert.equal(failed.state,"failed");
  assert.equal(failed.error.code,"DATA_REF_UNAVAILABLE");
  assert.equal(await env.DB.prepare("SELECT quota_state FROM experiments WHERE experiment_id=?")
    .bind(first.experiment_id).first("quota_state"),"released");
});

test("a non-trading decision day is rejected without requesting each historical version over the network",async t=>{
  const {env,rest}=await workspaceClient(t);
  const {input,release}=await publishRunFixture(env);
  // Older versions have no matches in the mounted coverage service.
  await addFixtureReleases(env.REPORTS,Array.from({length:1000},(_,i)=>({
    ...release,data_ref:"historical-"+i,manifest_key:"archives/"+i,published_at:"2023-01-01",
  })));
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
    await registerFixtureRelease(env.REPORTS,objectKey,stamp);
  }
  const original=env.DATASETS;
  const reads=[];
  env.DATASETS={fetch(url,options){
    reads.push(new URL(url).pathname);
    if(new URL(url).pathname==="/coverage")assert.equal(JSON.parse(options.body).coverage[0].family,family);
    return original.fetch(url,options);
  }};
  const response=await rest("/api/experiments",{method:"POST",body:JSON.stringify(input)});
  assert.equal(response.status,202,await response.clone().text());
  const detail=await (await rest("/api/experiments/"+(await response.json()).experiment_id)).json();
  assert.equal(detail.run.data_ref,undefined);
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
  const hash=value=>createHash("sha256").update(value).digest("hex");
  const rows=[];
  for(const i of [2,1,0]){
    const identity={benchmark_sha256:"b".repeat(64),catalog_ref:manifest.catalog_ref,generation_sha256:String(i).repeat(64)};
    const ref="data_"+hash(JSON.stringify(identity));
    const body=JSON.stringify({...manifest,...identity,data_ref:ref,research_sessions:i===2?
      manifest.research_sessions.filter((_,day)=>day!==first-2):manifest.research_sessions});
    rows.push({...identity,data_ref:ref,manifest_key:`data/versions/${ref}.json`,published_at:`2025-01-0${i+1}T00:00:00.000Z`,
      admission_sha256:hash(body),catalog_sha256:"c".repeat(64),forward_coverage_sha256:"f".repeat(64),
      settlement_sha256:"a".repeat(64),membership_sha256:"d".repeat(64)});
    if(i>0)await writeFile(candidate(ref),body);
  }
  await writeFile(join(mount,"market-catalog.json"),JSON.stringify({versions:rows}));
  const acceptedRef=rows[1].data_ref;
  async function submit(request_id,data_ref){
    return rest("/api/experiments",{method:"POST",body:JSON.stringify({
      ...input,request_id,run:{...input.run,data_ref},
    })});
  }
  for(const [key,ref] of [["calendar-explicit",acceptedRef],["calendar-automatic",undefined]]){
    const accepted=await submit(key,ref);
    assert.equal(accepted.status,202,await accepted.clone().text());
    const detail=await (await rest("/api/experiments/"+(await accepted.json()).experiment_id)).json();
    assert.equal(detail.run.data_ref,ref);
  }
  await rm(candidate(acceptedRef));
  const rejected=await submit("calendar-unavailable");
  assert.equal(rejected.status,503,await rejected.clone().text());
});
