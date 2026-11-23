import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdtemp, readFile, writeFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import { promisify } from "node:util";
import { nodeBridge } from "./cloud-node-bridge.mjs";
import { workspaceClient } from "./workspace-client.mjs";

const run=promisify(execFile);
const root=fileURLToPath(new URL("../../../../",import.meta.url));
const fixtures=path.join(root,"tests/fixtures");

test("operator publishes a recorded dataset, loses a source, then retries from a cold Contabo node",async t=>{
  const {env,rest,restFor,subject}=await workspaceClient(t);
  env.WORKOS_OPERATOR_ORGANIZATION_ID="org_operations";
  const operator=await restFor(subject,{org_id:"org_operations",permissions:["data:manage"]});
  const token=crypto.randomUUID();
  await env.DB.prepare("INSERT INTO compute_nodes VALUES(?,?)").bind("collector",createHash("sha256").update(token).digest("hex")).run();
  const dir=await mkdtemp(path.join(tmpdir(),"dataset-node-"));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  const origin=await nodeBridge(t,env);
  const post=async (suffix,body)=>operator("/api/operator/data/refreshes/"+suffix,{method:"POST",body:JSON.stringify(body)});
  const detail=async command=>{
    const response=await operator("/api/operator/data/refreshes/dataset?"+new URLSearchParams(command));
    assert.equal(response.status,200,await response.clone().text());
    return response.json();
  };
  async function collect(cache,replay) {
    const {stdout}=await run("uv",["run","--project","apps/core","python","-m","thesistrace.entrypoints.data_operator","worker","--once",
      "--replay",replay,"--capability-report",path.join(fixtures,"tushare-financial-capability.json")],{
      cwd:root,env:{...process.env,PYTHONPATH:path.join(root,"apps/core/src"),AWS_EC2_METADATA_DISABLED:"true",
        THESISTRACE_INTERNAL_API_ORIGIN:origin,THESISTRACE_COMPUTE_TOKEN:token,THESISTRACE_DATA_MOUNT:path.join(dir,cache),
        THESISTRACE_S3_ENDPOINT_URL:origin,THESISTRACE_S3_BUCKET:"test-bucket",THESISTRACE_S3_REGION:"auto",
        THESISTRACE_S3_ACCESS_KEY_ID:"fixture",THESISTRACE_S3_SECRET_ACCESS_KEY:"not-an-external-key"}});
    return JSON.parse(stdout);
  }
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
  for(const family of ["financial","industry"]) {
    const res=await operator("/api/operator/data/refreshes/"+family+"?idempotency_key=recovered&observation_through_session=2026-08-11");
    assert.equal(res.status,200);
    assert.equal((await res.json()).status,"succeeded");
  }
  assert.equal((await env.REPORTS.head("data/versions/"+v1+".json"))!==null,true);
});
