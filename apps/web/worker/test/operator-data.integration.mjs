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

test("a missing shard, a cancelled lease and an invalid generation preserve the correct research snapshot",async t=>{
  const {env,rest,restFor,subject,origin}=await workspaceClient(t);
  const {manifest}=await publishRunFixture(env);
  env.WORKOS_OPERATOR_ORGANIZATION_ID="org_operations";
  const operator=await restFor(subject,{org_id:"org_operations",permissions:["data:manage"]});
  const token=crypto.randomUUID();
  const hash=body=>createHash("sha256").update(body).digest("hex");
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256,role) VALUES(?,?,'dataset')").bind("updater",hash(token)).run();
  const api="/api/operator/data/refreshes/";
  const post=(suffix,body)=>operator(api+suffix,{method:"POST",body:JSON.stringify(body)});
  const machine=(path,body)=>gateway.fetch(new Request(origin+"/internal/compute/datasets/"+path,{method:"POST",
    headers:{Authorization:"Bearer "+token},body:body && JSON.stringify(body)}),env);
  const head=async()=>(await (await rest("/api/data")).json()).data_ref;
  const command={idempotency_key:"release-v2",as_of:"2025-10-01T01:00:00Z"};
  await post("dataset",command);
  const old=await (await machine("claim")).json();
  assert.equal(old.base_ref,"D1");
  assert.equal((await machine("claim")).status,204);
  const action={kind:"dataset",source_idempotency_key:command.idempotency_key,target:command.as_of};
  await post("cancel",action);
  assert.equal((await machine("leases/"+old.lease_id+"/publish")).status,409);
  await post("retry",{...action,new_idempotency_key:"next"});
  const job=await (await machine("claim")).json();
  const node=(suffix,body)=>machine("leases/"+job.lease_id+"/"+suffix,body);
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
  const families=["equity.eod_price","equity.financial_pit","equity.financial_indicator","equity.industry_membership"];
  const shard=Buffer.from("partition");
  const family=Buffer.from(JSON.stringify({objects:[{sha256:hash(shard)}]}));
  const familyHash=hash(family);
  const familyKey="data/manifests/sha256/"+familyHash.slice(0,2)+"/"+familyHash+".json";
  const generation=Buffer.from(JSON.stringify({data_through_session:stage.observation_through_session,
    families:families.map(family_id=>({family_id,manifest_sha256:familyHash}))}));
  const benchmark=Buffer.from(JSON.stringify({format:"thesistrace-benchmark-snapshot",benchmark:{id:"csi300-price-index-open"},
    coverage:{end_session:stage.observation_through_session,session_count:1},
    levels:[{session:stage.observation_through_session,open_level:"100",close_level:"101"}]}));
  const benchmarkHash=hash(benchmark),benchmarkKey="data/benchmarks/"+benchmarkHash+".json";
  const rootHash=hash(generation),shardHash=hash(shard);
  const rootKey="data/manifests/sha256/"+rootHash.slice(0,2)+"/"+rootHash+".json";
  const shardKey="data/objects/sha256/"+shardHash.slice(0,2)+"/"+shardHash+".parquet";
  const put=(key,bytes)=>env.REPORTS.put(key,bytes,{customMetadata:{sha256:hash(bytes)}});
  const admission={...manifest,data_ref:"D2",research_sessions:[stage.observation_through_session],benchmark_sha256:benchmarkHash,generation_sha256:rootHash,data_coverage:{published_through:"2025-09-30"},field_coverage:{}};
  const admissionBody=JSON.stringify(admission);
  await put("data/versions/D2.json",admissionBody);
  const catalogBody=JSON.stringify({catalog_ref:manifest.catalog_ref,entries:[{id:"close",kind:"field"}]});
  await put("data/catalogs/"+manifest.catalog_ref+".json",catalogBody);
  const tableBody=JSON.stringify([{key:rootKey,sha256:rootHash,bytes:generation.length},{key:benchmarkKey,sha256:benchmarkHash,bytes:benchmark.length},{key:shardKey,sha256:shardHash,bytes:shard.length},{key:familyKey,sha256:familyHash,bytes:family.length}]);
  const prefix="data-refresh/"+job.lease_id+"/";
  await put(prefix+"pages/"+hash(tableBody)+".json",tableBody);
  const releaseBody=JSON.stringify({data_ref:"D2",catalog_ref:manifest.catalog_ref,generation_sha256:rootHash,benchmark_sha256:benchmarkHash,
    forward_coverage_sha256:hash("{}"),admission_sha256:hash(admissionBody),catalog_sha256:hash(catalogBody),pages:[hash(tableBody)]});
  await put(prefix+"release.json",releaseBody);
  await put(rootKey,generation);
  await put(familyKey,family);
  await put(benchmarkKey,benchmark);
  const verify={index:0,release_sha256:hash(releaseBody)};
  assert.equal((await node("verify-page",verify)).status,503);
  assert.equal((await node("publish")).status,503);
  assert.equal(await head(),"D1");
  await put(shardKey,shard);
  for(let i=0;i<2;i++) assert.deepEqual(await (await node("verify-page",verify)).json(),{verified_pages:1});
  assert.equal(await head(),"D1");
  // Every listed object is present, but these four different families point to the same untyped manifest.
  assert.equal((await node("publish")).status,503);
  assert.equal(await head(),"D1");
  assert.equal(await env.DB.prepare("SELECT COUNT(*) FROM data_versions").first("COUNT(*)"),1);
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
  await post("first-ordinary-update");
  await post("initial-import");
  assert.equal((await claim("different-request")).status,204);
  const response=await claim("initial-import");
  assert.equal(response.status,200);
  const lease=await response.json();
  assert.equal(lease.idempotency_key,"initial-import");
  assert.equal(lease.base_ref,null);
  assert.equal(await env.DB.prepare("SELECT status FROM dataset_refreshes WHERE idempotency_key=?")
    .bind("first-ordinary-update").first("status"),"accepted");

  await env.DB.prepare("UPDATE dataset_refreshes SET lease_expires=0 WHERE idempotency_key=?")
    .bind("initial-import").run();
  await publishRunFixture(env);
  assert.equal((await claim("initial-import")).status,204);
  assert.equal(await env.DB.prepare("SELECT attempt_count FROM dataset_refreshes WHERE idempotency_key=?")
    .bind("initial-import").first("attempt_count"),1);
});
