import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdtemp, readFile, writeFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import { promisify } from "node:util";
import {unstable_splitSqlQuery} from "wrangler";
import { nodeBridge } from "./cloud-node-bridge.mjs";
import gateway from "../index.mjs";
import schema from "../../../core/src/thesistrace/research-api.schema.json" with {type:"json"};
import { workspaceClient } from "./workspace-client.mjs";

const run=promisify(execFile);
const root=fileURLToPath(new URL("../../../../",import.meta.url));
const fixtures=path.join(root,"tests/fixtures");

test("operator publishes a recorded dataset, loses a source, then retries from a cold Contabo node",async t=>{
  const {env,rest,restFor,subject,clientFor}=await workspaceClient(t);
  env.WORKOS_OPERATOR_ORGANIZATION_ID="org_operations";
  const operator=await restFor(subject,{org_id:"org_operations",permissions:["data:manage"]});
  const token=crypto.randomUUID();
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256,role) VALUES(?,?,'dataset')").bind("collector",createHash("sha256").update(token).digest("hex")).run();
  const researchToken=crypto.randomUUID();
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256,role) VALUES(?,?,'research')")
    .bind("research",createHash("sha256").update(researchToken).digest("hex")).run();
  const dir=await mkdtemp(path.join(tmpdir(),"dataset-node-"));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  const publicationReads=[];
  const publicationWrites=[];
  const origin=await nodeBridge(t,env,{beforeGateway(route){
    if(!/^\/internal\/compute\/datasets\/leases\/[^/]+\/publish$/.test(route)) return;
    const reads=[];
    publicationReads.push(reads);
    return {...env,
      REPORTS:{get(key){reads.push(key);return env.REPORTS.get(key);}},
      DB:{
        prepare:env.DB.prepare.bind(env.DB),
        async batch(statements){
          const results=await env.DB.batch(statements);
          publicationWrites.push(results.reduce((sum,row)=>sum+row.meta.rows_written,0));
          return results;
        },
      },
    };
  }});
  const post=async (suffix,body)=>operator("/api/operator/data/refreshes/"+suffix,{method:"POST",body:JSON.stringify(body)});
  const detail=async command=>{
    const response=await operator("/api/operator/data/refreshes/dataset?"+new URLSearchParams(command));
    assert.equal(response.status,200,await response.clone().text());
    return response.json();
  };
  function python(cache,args,nodeToken=token,nodeOrigin=origin) {
    const machine={
      AWS_EC2_METADATA_DISABLED:"true",THESISTRACE_INTERNAL_API_ORIGIN:nodeOrigin,
      THESISTRACE_COMPUTE_TOKEN:nodeToken,THESISTRACE_DATA_MOUNT:path.join(dir,cache),
      THESISTRACE_S3_ENDPOINT_URL:nodeOrigin,THESISTRACE_S3_BUCKET:"test-bucket",THESISTRACE_S3_REGION:"auto",
      THESISTRACE_S3_ACCESS_KEY_ID:"fixture",THESISTRACE_S3_SECRET_ACCESS_KEY:"not-an-external-key"};
    const image=process.env.THESISTRACE_TEST_COMPUTE_IMAGE;
    const pythonArgs=args[0]==="-c" ? args : ["-m",...args];
    if(!image) return run("uv",["run","--project","apps/core","python",...pythonArgs],{
      cwd:root,env:{...process.env,...machine,PYTHONPATH:path.join(root,"apps/core/src")}});
    const host=nodeOrigin.replace("127.0.0.1","host.docker.internal");
    const bindings={...machine,THESISTRACE_INTERNAL_API_ORIGIN:host,THESISTRACE_S3_ENDPOINT_URL:host,
      THESISTRACE_DATA_MOUNT:"/case/"+cache};
    const paths=args.slice(1).map(arg=>arg.replace(fixtures,"/fixtures").replace(dir,"/case"));
    const binary=args[0]==="thesistrace.entrypoints.data_operator" ? ["thesistrace-data-operator"] :
      args[0]==="thesistrace.entrypoints.worker" ? ["thesistrace-core-worker"] :
      args[0]==="-c" ? ["python","-c"] : ["python","-m",args[0]];
    return run("docker",["run","--rm","--cpus=2","--memory=2g","-v",dir+":/case","-v",fixtures+":/fixtures:ro",
      ...Object.keys(bindings).flatMap(key=>["--env",key]),image,...binary,...paths],{cwd:root,env:{...process.env,...bindings}});
  }
  async function collect(cache,replay) {
    const {stdout}=await python(cache,["thesistrace.entrypoints.data_operator","worker","--once","--replay",replay,
      "--capability-report",path.join(fixtures,"tushare-financial-capability.json")]);
    return JSON.parse(stdout);
  }
  const compute=cache=>python(cache,["thesistrace.entrypoints.worker","--role","research","--once"],researchToken);
  const bootstrap=JSON.parse(await readFile(path.join(fixtures,"tushare-financial-product-replay.json")));
  const updatePath=path.join(fixtures,"tushare-financial-dataset-refresh-replay.json");
  const update=JSON.parse(await readFile(updatePath));
  bootstrap.snapshot.industry_classification=update.snapshot.industry_classification;
  const firstPath=path.join(dir,"recorded-bootstrap.json");
  await writeFile(firstPath,JSON.stringify(bootstrap));
  const first={idempotency_key:"initial",as_of:"2026-08-05T10:00:00Z"};
  assert.equal((await post("dataset",first)).status,202);
  assert.equal((await collect("node-a",firstPath)).status,"processed");
  const v1=(await detail(first)).data_ref;
  assert.ok(v1);
  const head=async()=>(await (await rest("/api/data")).json()).data_ref;
  assert.equal(await head(),v1);
  // Pre-0006 published heads have no dataset-refresh receipt. Certify the original files, then attach the proof twice.
  const originalKey="data/versions/"+v1+".json";
  const admission=await (await env.REPORTS.get(originalKey)).json();
  const historicalKey="data/retained/"+v1+"/admission.json";
  const historical={...admission};
  for(const key of ["catalog_fields","field_coverage","data_coverage","calendar_tail"]) delete historical[key];
  await env.REPORTS.put(historicalKey,JSON.stringify(historical));
  const rootKey="data/manifests/sha256/"+admission.generation_sha256.slice(0,2)+"/"+admission.generation_sha256+".json";
  const rootBytes=await (await env.REPORTS.get(rootKey)).arrayBuffer();
  await env.REPORTS.put(rootKey,rootBytes);
  await env.REPORTS.delete("data/catalogs/"+admission.catalog_ref+".json");
  await env.DB.batch([
    env.DB.prepare("DELETE FROM dataset_inventories WHERE data_ref=?").bind(v1),
    env.DB.prepare("DELETE FROM dataset_search_bounds WHERE data_ref=?").bind(v1),
    env.DB.prepare("UPDATE data_versions SET manifest_key=? WHERE data_ref=?").bind(historicalKey,v1),
  ]);
  const upgrade=path.join(dir,"certify.sql");
  await python("node-a",["thesistrace.migrations.cloud_dataset_inventory","--data-ref",v1,"--manifest-key",historicalKey,"--output-sql",upgrade]);
  const sql=await readFile(upgrade,"utf8");
  const apply=()=>env.DB.batch(unstable_splitSqlQuery(sql).map(statement=>env.DB.prepare(statement)));
  await env.DB.prepare("UPDATE data_versions SET manifest_key='changed' WHERE data_ref=?").bind(v1).run();
  await assert.rejects(apply);
  assert.equal(await env.DB.prepare("SELECT 1 FROM dataset_inventories WHERE data_ref=?").bind(v1).first(),null);
  await env.DB.prepare("UPDATE data_versions SET manifest_key=? WHERE data_ref=?").bind(historicalKey,v1).run();
  await apply();await apply();
  assert.ok(await env.REPORTS.head(historicalKey));
  assert.equal((await env.REPORTS.head(rootKey)).customMetadata.sha256,admission.generation_sha256);
  const fieldPage=await rest("/api/catalog/entries?ids=close&data_ref="+v1);
  assert.equal(fieldPage.status,200,await fieldPage.clone().text());
  assert.ok((await fieldPage.json()).items[0].detail.coverage.published_through);
  const catalog=(await (await rest("/api/data")).json()).catalog_ref;
  const plan=structuredClone(schema["x-tools"].run_experiment["x-examples"][0].arguments.plan);
  plan.catalog_ref=catalog;
  plan.task.signal.universe_ref="top300";
  const experiment={plan,run:{period:{decision_from:"2026-08-05",decision_to:"2026-08-05"},evidence_level:"standard"}};
  const submit=async command=>{
    const response=await rest("/api/experiments",{method:"POST",body:JSON.stringify(command)});
    assert.equal(response.status,202,await response.clone().text());return response.json();
  };
  const experimentDetail=async id=>(await rest("/api/experiments/"+id)).json();
  const read=async ref=>(await rest("/api/results/"+ref)).json();
  const firstRun=await submit({...experiment,request_id:"first-price-run"});
  await compute("initial-research-node");
  const original=await experimentDetail(firstRun.experiment_id);
  assert.equal(original.state,"succeeded",JSON.stringify(original));
  const report=await read(original.result_ref);
  assert.equal(report.data_ref,v1);
  const stranded=await submit({...experiment,request_id:"interrupted-research"});
  const claim=await gateway.fetch(new Request("https://product.example/internal/compute/claim",{method:"POST",headers:{Authorization:"Bearer "+researchToken}}),env);
  assert.equal((await claim.json()).experiment_id,stranded.experiment_id);
  const next={idempotency_key:"interrupted",as_of:"2026-08-11T10:00:00Z"};
  assert.equal((await post("dataset",next)).status,202);
  const brokenPath=path.join(dir,"failed-source.json");
  update.snapshot.industry_classification=[];
  await writeFile(brokenPath,JSON.stringify(update));
  await assert.rejects(collect("node-b",brokenPath),error=>error.code===2);
  const failed=await detail(next);
  assert.equal(failed.status,"failed",JSON.stringify(failed));
  assert.deepEqual(failed.completed_stages.sort(),["benchmark","financial","market"]);
  assert.equal(await head(),v1);
  assert.equal((await post("retry",{source_idempotency_key:next.idempotency_key,new_idempotency_key:"recovered",kind:"dataset",target:next.as_of})).status,202);
  assert.equal((await collect("node-c",updatePath)).status,"processed");
  const final=await detail({...next,idempotency_key:"recovered"});
  assert.equal(final.status,"succeeded",JSON.stringify(final));
  assert.deepEqual(final.completed_stages.sort(),["benchmark","financial","industry","market"]);
  assert.equal(final.base_ref,v1);
  assert.notEqual(final.data_ref,v1);
  assert.equal(await head(),final.data_ref);
  const published=await env.DB.prepare("SELECT lease_id,release_sha256 FROM dataset_refreshes WHERE idempotency_key='recovered'").first();
  const publishUrl="https://product.example/internal/compute/datasets/leases/"+published.lease_id+"/publish";
  const replayPublication=release_sha256=>gateway.fetch(new Request(publishUrl,{method:"POST",
    headers:{Authorization:"Bearer "+token},body:JSON.stringify({release_sha256})}),env);
  for(let i=0;i<2;i++){
    const response=await replayPublication(published.release_sha256);
    assert.equal(response.status,200);
    assert.deepEqual(await response.json(),{data_ref:final.data_ref,outcome:"published"});
  }
  assert.equal((await replayPublication(createHash("sha256").update("different receipt").digest("hex"))).status,409);
  assert.equal(publicationReads.length,2);
  assert.equal(publicationWrites.length,2);
  assert.ok(publicationWrites.every(count=>count>0 && count<32),JSON.stringify(publicationWrites));
  t.diagnostic(JSON.stringify({publication_reads:publicationReads.map(keys=>keys.length),
    publication_rows_written:publicationWrites}));
  assert.deepEqual(publicationReads[1],[
    "data-refresh/"+published.lease_id+"/release.json","data/versions/"+final.data_ref+".json",
    "data/catalogs/"+catalog+".json","data/forward-coverage/"+
      (await (await env.REPORTS.get("data/versions/"+final.data_ref+".json")).json()).generation_sha256+".json",
  ]);
  const newCommand={...experiment,request_id:"new-data"};
  const fresh=await submit(newCommand);
  const client=await clientFor(subject,"research:read research:execute");
  const retry=await client.callTool({name:"run_experiment",arguments:newCommand});
  assert.deepEqual(retry.structuredContent,{...fresh,replayed:true});
  await env.DB.prepare("UPDATE experiments SET lease_expires=0 WHERE experiment_id=?").bind(stranded.experiment_id).run();
  await compute("restarted-research");
  const resumed=await experimentDetail(stranded.experiment_id);
  assert.equal(resumed.state,"succeeded");
  assert.equal((await read(resumed.result_ref)).data_ref,v1);
  await compute("latest-research");
  const latest=await experimentDetail(fresh.experiment_id);
  assert.equal(latest.state,"succeeded");
  assert.equal((await read(latest.result_ref)).data_ref,final.data_ref);
  assert.deepEqual(await read(original.result_ref),report);
  for(const family of ["financial","industry"]) {
    const res=await operator("/api/operator/data/refreshes/"+family+"?idempotency_key=recovered&observation_through_session=2026-08-11");
    assert.equal(res.status,200);
    assert.equal((await res.json()).status,"succeeded");
  }
  assert.equal((await env.REPORTS.head("data/versions/"+v1+".json"))!==null,true);
  if(process.env.THESISTRACE_TEST_DESKTOP==="1") {
    const {checkOperatorDataDesktop}=await import("./workspace-desktop.mjs");
    await checkOperatorDataDesktop(t,operator);
  }
  await t.test("initial import publishes retained inputs and a fresh research node reads them",async t=>{
    const index=await (await env.REPORTS.get("data/benchmarks/"+admission.benchmark_sha256+".json")).json();
    const legacyIndex=JSON.stringify({...index,version:1,contract_version:"tushare-csi300-price-index-open-v1",
      source:{provider:index.source.provider,api_name:index.source.api_name,field:"open"},
      levels:index.levels.map(({session,open_level})=>({session,open_level}))});
    const benchmarkDigest=createHash("sha256").update(legacyIndex).digest("hex");
    const legacyPath=path.join(dir,"retained-index.json");
    await writeFile(legacyPath,legacyIndex);
    const prepareLegacyHead=`
import json
import os
import sys
from datetime import datetime
from thesistrace.data.generation_store import MountedGenerationStore
from thesistrace.data.head_store import MountedDatasetHeadStore

root = os.environ["THESISTRACE_DATA_MOUNT"]
store = MountedGenerationStore(root)
heads = MountedDatasetHeadStore(root)
generation, benchmark, at = sys.argv[1:]
source = store.inspect_root(generation)
industry = next(f for f in source.families if f.family_id == "equity.industry_membership")
clock = datetime.fromisoformat(at)
legacy = store.compose_industry_candidate(
    generation, industry.manifest_sha256, prepared_at=clock, publication_coordinate="0" * 64
)
with heads.resolved_descriptor_candidate(legacy.manifest_sha256) as head:
    heads.compare_and_swap_pointer_resolved(
        expected_generation_manifest_sha256=None, candidate=head, prepared_at=clock,
        benchmark_snapshot_sha256=benchmark,
    )
print(json.dumps({
    "generation": legacy.manifest_sha256,
    "industry": source.industry_publication_coordinate,
    "data_identity": source.data_identity,
}))
`;
    const {stdout}=await python("node-a",["-c",prepareLegacyHead,admission.generation_sha256,benchmarkDigest,index.published_at]);
    const source=JSON.parse(stdout);
    const target=await workspaceClient(t);
    const targetEnv=target.env;
    targetEnv.WORKOS_OPERATOR_ORGANIZATION_ID="org_operations";
    const targetOperator=await target.restFor(target.subject,{org_id:"org_operations",permissions:["data:manage"]});
    let rejectPartition=false;
    let rejectedPartition;
    const targetOrigin=await nodeBridge(t,targetEnv,{rejectUpload(key){
      if(!rejectPartition || !key.startsWith("data/objects/"))return false;
      rejectedPartition=key;
      return true;
    }});
    for(const [id,role,credential] of [["collector","dataset",token],["research","research",researchToken]]) {
      await targetEnv.DB.prepare("INSERT INTO compute_nodes(node_id,role,token_sha256) VALUES(?,?,?)")
        .bind(id,role,createHash("sha256").update(credential).digest("hex")).run();
    }
    const send=(suffix,body)=>targetOperator("/api/operator/data/refreshes/"+suffix,{method:"POST",body:JSON.stringify(body)});
    const targetDetail=async command=>(await targetOperator("/api/operator/data/refreshes/dataset?"+new URLSearchParams(command))).json();
    const original={...first,idempotency_key:"retained-import"};
    const ordinary={...first,idempotency_key:"ordinary-update"};
    const importOnce=(key,file)=>python("node-a",["thesistrace.migrations.retained_dataset","--request-key",key,
      "--generation-sha256",source.generation,"--industry-source-sha256",source.industry,
      "--benchmark-sha256",benchmarkDigest,"--benchmark-file",file],token,targetOrigin);
    assert.equal((await send("dataset",ordinary)).status,202);
    assert.equal((await send("dataset",original)).status,202);
    await assert.rejects(importOnce(original.idempotency_key,path.join(dir,"missing-index.json")),error=>error.code===1);
    assert.equal((await targetDetail(original)).status,"failed");
    assert.equal(await targetEnv.DB.prepare("SELECT COUNT(*) AS n FROM data_versions").first("n"),0);

    const uploadFailure={kind:"dataset",target:original.as_of,source_idempotency_key:original.idempotency_key,
      new_idempotency_key:"retained-upload-failure"};
    assert.equal((await send("retry",uploadFailure)).status,202);
    rejectPartition=true;
    await assert.rejects(importOnce(uploadFailure.new_idempotency_key,legacyPath),error=>error.code===1);
    rejectPartition=false;
    assert.ok(rejectedPartition);
    const interruptedUpload=await targetDetail({...original,idempotency_key:uploadFailure.new_idempotency_key});
    assert.equal(interruptedUpload.status,"failed");
    const interruptedLease=await targetEnv.DB.prepare("SELECT lease_id FROM dataset_refreshes WHERE idempotency_key=?")
      .bind(uploadFailure.new_idempotency_key).first("lease_id");
    assert.equal(await targetEnv.REPORTS.get("data-refresh/"+interruptedLease+"/release.json"),null);
    assert.equal(await targetEnv.DB.prepare("SELECT COUNT(*) AS n FROM data_versions").first("n"),0);

    const retry={...uploadFailure,source_idempotency_key:uploadFailure.new_idempotency_key,new_idempotency_key:"retry-retained"};
    assert.equal((await send("retry",retry)).status,202);
    await importOnce(retry.new_idempotency_key,legacyPath);
    const imported=await targetDetail({...original,idempotency_key:retry.new_idempotency_key});
    assert.equal(imported.status,"succeeded",JSON.stringify(imported));
    assert.equal((await send("retry",retry)).status,202);
    assert.equal((await targetDetail({...original,idempotency_key:retry.new_idempotency_key})).data_ref,imported.data_ref);
    assert.equal(await targetEnv.DB.prepare("SELECT COUNT(*) AS n FROM data_versions").first("n"),1);
    assert.equal((await targetDetail(ordinary)).status,"accepted");
    assert.notEqual(imported.data_ref,v1);
    const importedAdmission=await (await targetEnv.REPORTS.get("data/versions/"+imported.data_ref+".json")).json();
    const importedGeneration=importedAdmission.generation_sha256;
    const importedRootKey="data/manifests/sha256/"+importedGeneration.slice(0,2)+"/"+importedGeneration+".json";
    const importedRoot=await (await targetEnv.REPORTS.get(importedRootKey)).json();
    assert.equal(importedRoot.data_identity,source.data_identity);
    const importedIndex=await (await targetEnv.REPORTS.get("data/benchmarks/"+importedAdmission.benchmark_sha256+".json")).json();
    assert.deepEqual(importedIndex.levels,JSON.parse(legacyIndex).levels.map(level=>({...level,close_level:null})));

    const submitted=await target.rest("/api/experiments",{method:"POST",body:JSON.stringify({...experiment,request_id:"read-retained"})});
    assert.equal(submitted.status,202,await submitted.clone().text());
    const receipt=await submitted.json();
    await python("cold-retained-research",["thesistrace.entrypoints.worker","--role","research","--once"],researchToken,targetOrigin);
    const detail=await (await target.rest("/api/experiments/"+receipt.experiment_id)).json();
    assert.equal(detail.state,"succeeded",JSON.stringify(detail));
    const result=await (await target.rest("/api/results/"+detail.result_ref)).json();
    assert.equal(result.data_ref,imported.data_ref);
  });
});
