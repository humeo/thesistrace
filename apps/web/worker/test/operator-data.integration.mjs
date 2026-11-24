import assert from "node:assert/strict";
import {test} from "node:test";
import {workspaceClient} from "./workspace-client.mjs";
import {createHash} from "node:crypto";
import gateway from "../index.mjs";
import {publishRunFixture} from "./admission-fixture.mjs";

test("only the designated WorkOS operations organization may submit, inspect, cancel or retry dataset updates", async t => {
  const {env,rest,restFor,subject}=await workspaceClient(t);
  env.WORKOS_OPERATOR_ORGANIZATION_ID="org_operations";
  const base="/api/operator/data";
  const command={as_of:"2025-10-20T15:00:00+08:00",idempotency_key:"daily-market"};
  const operator=await restFor(subject,{org_id:"org_operations",permissions:["data:manage"]});
  const elsewhere=await restFor("user_other",{org_id:"org_another",permissions:["data:manage"]});
  const status=client=>client(base+"/status");
  for(const client of [rest,elsewhere]) assert.equal((await status(client)).status,403);
  const post=(suffix,body)=>operator(base+"/refreshes/"+suffix,{method:"POST",body:JSON.stringify(body)});
  assert.equal((await post("dataset",{...command,as_of:"tomorrow"})).status,422);
  const submitted=await post("dataset",command);
  assert.equal(submitted.status,202,await submitted.clone().text());
  const accepted=await submitted.json();
  assert.equal(accepted.status,"accepted");
  assert.equal(accepted.as_of,"2025-10-20T07:00:00.000Z");
  assert.deepEqual(await (await post("dataset",{...command,as_of:accepted.as_of})).json(),accepted);
  assert.equal((await post("dataset",{...command,as_of:"2025-10-21T07:00:00Z"})).status,409);
  const details=await operator(base+"/refreshes/dataset?"+new URLSearchParams(command));
  assert.deepEqual(await details.json(),accepted);
  assert.equal((await (await status(operator)).json()).operations.length,1);
  const action={source_idempotency_key:command.idempotency_key,kind:"dataset",target:command.as_of};
  assert.equal((await post("retry",{...action,new_idempotency_key:"retry"})).status,409);
  for (let i=0;i<2;i++) assert.equal((await (await post("cancel",action)).json()).status,"cancelled");
  const retry={...action,new_idempotency_key:"retry"};
  const next=await (await post("retry",retry)).json();
  assert.equal(next.status,"accepted");
  assert.equal(next.idempotency_key,"retry");
  assert.deepEqual(await (await post("retry",retry)).json(),next);
  const operations=(await (await status(operator)).json()).operations;
  assert.equal(operations.length,2);
  assert.equal(operations.find(op=>op.idempotency_key===command.idempotency_key).status,"cancelled");
});

test("missing and invalid receipts or stale leases preserve the current snapshot",async t=>{
  const {env,rest,restFor,subject,origin}=await workspaceClient(t);
  const {manifest}=await publishRunFixture(env);
  env.WORKOS_OPERATOR_ORGANIZATION_ID="org_operations";
  const operator=await restFor(subject,{org_id:"org_operations",permissions:["data:manage"]});
  const token=crypto.randomUUID();
  const hash=body=>createHash("sha256").update(body).digest("hex");
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256,role) VALUES(?,?,'dataset')").bind("updater",hash(token)).run();
  const api="/api/operator/data/refreshes/";
  const post=(suffix,body)=>operator(api+suffix,{method:"POST",body:JSON.stringify(body)});
  const machine=(path,body,bindings=env)=>gateway.fetch(new Request(origin+"/internal/compute/datasets/"+path,{method:"POST",
    headers:{Authorization:"Bearer "+token},body:body && JSON.stringify(body)}),bindings);
  const head=async()=>(await (await rest("/api/data")).json()).data_ref;
  const command={idempotency_key:"release-v2",as_of:"2025-10-01T01:00:00Z"};
  await post("dataset",command);
  const old=await (await machine("claim")).json();
  assert.equal(old.base_ref,"D1");
  assert.equal((await machine("claim")).status,204);
  const action={kind:"dataset",source_idempotency_key:command.idempotency_key,target:command.as_of};
  await post("cancel",action);
  assert.equal((await machine("leases/"+old.lease_id+"/publish",{release_sha256:hash("cancelled")})).status,409);
  await post("retry",{...action,new_idempotency_key:"next"});
  const job=await (await machine("claim")).json();
  const node=(suffix,body)=>machine("leases/"+job.lease_id+"/"+suffix,body);
  assert.equal((await node("publish",{release_sha256:"invalid"})).status,422);
  const stage={phase:"financial",status:"succeeded",observation_through_session:"2025-09-30",counts:{matched:2}};
  for(const phase of ["market","benchmark","financial","industry"]) {
    assert.equal((await node("progress",{...stage,phase})).status,204);
  }
  for(const kind of ["financial","industry"]) {
    const q=new URLSearchParams({idempotency_key:"next",observation_through_session:stage.observation_through_session});
    const detail=await (await operator(api+kind+"?"+q)).json();
    assert.equal(detail.kind,kind);
    assert.equal(detail.counts.matched,2);
  }
  const {observation_through_session:through}=stage;
  const receipt={release_sha256:hash("missing receipt")};
  assert.equal((await node("publish",receipt)).status,503);
  assert.equal(await head(),"D1");

  // A complete upload receipt still needs matching metadata to install a Head.
  const put=async (key,document)=>{
    const bytes=JSON.stringify(document);
    const sha=hash(bytes);
    await env.REPORTS.put(key,bytes,{customMetadata:{sha256:sha}});
    return sha;
  };
  const admission={...manifest,data_ref:"D2",research_sessions:[through],benchmark_sha256:hash("benchmark"),
    generation_sha256:hash("root"),data_coverage:{published_through:through},field_coverage:{},
    universes:["top300"]};
  const release={data_ref:admission.data_ref,catalog_ref:admission.catalog_ref,
    generation_sha256:admission.generation_sha256,benchmark_sha256:admission.benchmark_sha256,
    admission_sha256:await put("data/versions/D2.json",admission),
    catalog_sha256:await put("data/catalogs/"+admission.catalog_ref+".json",{
      catalog_ref:admission.catalog_ref,entries:[{id:"close",kind:"field"}],
    }),forward_coverage_sha256:hash("wrong coverage"),pages:[hash("page")]};
  const coverageKey="data/forward-coverage/"+admission.generation_sha256+".json";
  const coverageSha=await put(coverageKey,{generation_sha256:admission.generation_sha256,
    missing_sessions:[],missing_universe_sessions:{top300:[]}});
  const receiptKey="data-refresh/"+job.lease_id+"/release.json";
  const invalid={release_sha256:await put(receiptKey,release)};
  assert.equal((await node("publish",invalid)).status,503);
  assert.equal(await head(),"D1");

  await env.DB.prepare("UPDATE dataset_refreshes SET lease_expires=0 WHERE lease_id=?").bind(job.lease_id).run();
  const takeover=await (await machine("claim")).json();
  assert.notEqual(takeover.lease_id,job.lease_id);
  assert.equal((await node("publish",invalid)).status,409);
  assert.equal(await head(),"D1");
  assert.equal(await env.DB.prepare("SELECT COUNT(*) FROM data_versions").first("COUNT(*)"),1);

  const takeoverPath="leases/"+takeover.lease_id+"/";
  for(const phase of ["market","benchmark","financial","industry"]) {
    assert.equal((await machine(takeoverPath+"progress",{...stage,phase})).status,204);
  }
  const valid={release_sha256:await put("data-refresh/"+takeover.lease_id+"/release.json",
    {...release,forward_coverage_sha256:coverageSha})};
  await put("data/versions/D3.json",{...manifest,data_ref:"D3"});
  // Advance the Head after the request has read and accepted the receipt metadata.
  const withInterveningHead={...env,DB:{
    prepare:sql=>env.DB.prepare(sql),
    batch:async statements=>{
      await env.DB.prepare(`INSERT INTO data_versions
        SELECT 'D3',catalog_ref,'data/versions/D3.json','2099-01-01T00:00:00.000Z' FROM data_versions WHERE data_ref='D1'`).run();
      return env.DB.batch(statements);
    },
  }};
  assert.equal((await machine(takeoverPath+"publish",valid,withInterveningHead)).status,409);
  assert.equal(await head(),"D3");
  for(const table of ["data_versions","dataset_inventories","forward_coverage_index","dataset_search_bounds"]){
    assert.equal(await env.DB.prepare("SELECT COUNT(*) AS n FROM "+table+" WHERE data_ref='D2'").first("n"),0,table);
  }
  assert.deepEqual(await env.DB.prepare("SELECT status,release_sha256 FROM dataset_refreshes WHERE lease_id=?")
    .bind(takeover.lease_id).first(),{status:"running",release_sha256:null});
});

test("compute credentials authorize only their registered role",async t=>{
  const {env,origin}=await workspaceClient(t);
  const secret=crypto.randomUUID();
  const hash=createHash("sha256").update(secret).digest("hex");
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256) VALUES(?,?)").bind("node",hash).run();
  const claim=path=>gateway.fetch(new Request(origin+"/internal/compute/"+path,
    {method:"POST",headers:{Authorization:"Bearer "+secret}}),env);
  assert.equal((await claim("claim")).status,403);
  assert.equal((await claim("datasets/claim")).status,403);
  for (const [role,allowed,denied] of [["dataset","datasets/claim","claim"],["research","claim","datasets/claim"]]) {
    await env.DB.prepare("UPDATE compute_nodes SET role=? WHERE node_id='node'").bind(role).run();
    assert.equal((await claim(allowed)).status,204);
    assert.equal((await claim(denied)).status,403);
  }
});

test("an initial import claims only its designated request while the dataset head is empty",async t=>{
  const {env,restFor,subject,origin}=await workspaceClient(t);
  env.WORKOS_OPERATOR_ORGANIZATION_ID="org_operations";
  const operator=await restFor(subject,{org_id:"org_operations",permissions:["data:manage"]});
  const token=crypto.randomUUID();
  const tokenHash=createHash("sha256").update(token).digest("hex");
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256,role) VALUES(?,?,'dataset')")
    .bind("updater",tokenHash).run();
  const post=async key=>{
    const response=await operator("/api/operator/data/refreshes/dataset",{method:"POST",body:JSON.stringify({
      idempotency_key:key,as_of:"2025-10-20T15:00:00+08:00",
    })});
    assert.equal(response.status,202);
  };
  const claim=key=>gateway.fetch(new Request(origin+"/internal/compute/datasets/claim?"+
    new URLSearchParams({initial_import_key:key}),{method:"POST",headers:{Authorization:"Bearer "+token}}),env);
  const importKey="导入: Contabo";
  await post("first-ordinary-update");
  await post(importKey);
  assert.equal((await claim("different-request")).status,204);
  const response=await claim(importKey);
  assert.equal(response.status,200);
  const lease=await response.json();
  assert.equal(lease.idempotency_key,importKey);
  assert.equal(lease.base_ref,null);
  assert.equal(await env.DB.prepare("SELECT status FROM dataset_refreshes WHERE idempotency_key=?")
    .bind("first-ordinary-update").first("status"),"accepted");

  await env.DB.prepare("UPDATE dataset_refreshes SET lease_expires=0 WHERE idempotency_key=?")
    .bind(importKey).run();
  await publishRunFixture(env);
  assert.equal((await claim(importKey)).status,204);
  assert.equal(await env.DB.prepare("SELECT attempt_count FROM dataset_refreshes WHERE idempotency_key=?")
    .bind(importKey).first("attempt_count"),1);
});
