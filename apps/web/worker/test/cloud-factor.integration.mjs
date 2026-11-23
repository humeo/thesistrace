import assert from "node:assert/strict";
import { createHash, randomBytes } from "node:crypto";
import { execFile } from "node:child_process";
import { mkdtemp, readFile, readdir, rm } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { test } from "node:test";
import app from "../index.mjs";
import { signalRequirements } from "../factor-expression.mjs";
import { ResearchError } from "../errors.mjs";
import { workspaceClient } from "./workspace-client.mjs";

const run = promisify(execFile);
const root = fileURLToPath(new URL("../../../../", import.meta.url));
const python = ["run", "--project", "apps/core", "python"];

// Expose Miniflare's same private R2 bucket to the unmodified boto3 client
// on loopback. Staging deployment separately qualifies Cloudflare's S3 authorization.
async function objectRequest(bucket, req, res, key, corrupt) {
  if (req.method === "PUT") {
    const body = [];
    for await (const chunk of req) body.push(chunk);
    assert.equal(req.headers["if-none-match"], "*");
    const object = await bucket.put(key, Buffer.concat(body), {onlyIf:{etagDoesNotMatch:"*"}});
    res.writeHead(object ? 200 : 412, object ? { ETag: object.httpEtag } : {}).end();
    return;
  }
  const object = req.method === "HEAD" ? await bucket.head(key) : await bucket.get(key);
  if (!object) { res.writeHead(404).end(); return; }
  res.writeHead(200,{"Content-Length":object.size,ETag:object.httpEtag});
  if (req.method === "HEAD") return res.end();
  const bytes = Buffer.from(await object.arrayBuffer());
  if (corrupt) bytes[0] ^= 1;
  res.end(bytes);
}

test("offline admission to direct R2 computation to published 5-session Rank IC", async t => {
  const { env, rest, restFor, subject, clientFor } = await workspaceClient(t);
  const tmp = await mkdtemp(path.join(tmpdir(), "thesistrace-cloud-factor-"));
  t.after(() => rm(tmp,{force:true,recursive:true}));
  const vars = { ...process.env, PYTHONPATH: [path.join(root,"apps/core/src"),path.join(root,"apps/core/tests/acceptance")].join(path.delimiter) };
  env.WORKOS_OPERATOR_ORGANIZATION_ID="org_operations";
  const operator=await restFor(subject,{org_id:"org_operations",permissions:["data:manage"]});
  const releaseCommand={idempotency_key:"prepare-momentum",as_of:"2025-10-01T00:00:00Z"};
  assert.equal((await operator("/api/operator/data/refreshes/dataset",{method:"POST",body:JSON.stringify(releaseCommand)})).status,202);
  const token = randomBytes(32).toString("hex");
  await env.DB.prepare("INSERT INTO compute_nodes VALUES (?,?)").bind("test-node",createHash("sha256").update(token).digest("hex")).run();
  const appRequest = (route,options) => app.fetch(new Request("https://product.example" + route,options),env);
  const dataset=(suffix,body)=>appRequest("/internal/compute/datasets/"+suffix,{method:"POST",
    headers:{Authorization:"Bearer "+token},body:body && JSON.stringify(body)});
  const {lease_id}=await (await dataset("claim")).json();
  const attempt=(suffix,body)=>dataset("leases/"+lease_id+"/"+suffix,body);
  await run("uv",[...python,"apps/core/tests/acceptance/prepare_cloud_momentum.py",tmp,lease_id], { cwd:root, env:vars });
  const input = JSON.parse(await readFile(path.join(tmp,"request.json"),"utf8"));
  const upload=path.join(tmp,"upload");
  const release=JSON.parse(await readFile(path.join(tmp,"release-receipt.json"),"utf8"));
  const manifest = JSON.parse(await readFile(path.join(upload,"data","versions",release.data_ref+".json"),"utf8"));
  const formulas = JSON.parse(await readFile(path.join(tmp,"formula-parity.json"),"utf8"));
  for (const [source, valid] of Object.entries(formulas)) {
    if (valid) assert.doesNotThrow(() => signalRequirements(source,manifest),source);
    else assert.throws(() => signalRequirements(source,manifest),ResearchError,source);
  }
  for (const entry of await readdir(upload,{recursive:true,withFileTypes:true})) {
    if (!entry.isFile()) continue;
    const file = path.join(entry.parentPath,entry.name);
    const bytes=await readFile(file);
    await env.REPORTS.put(path.relative(upload,file).split(path.sep).join("/"),bytes,
      {customMetadata:{sha256:createHash("sha256").update(bytes).digest("hex")}});
  }
  for(const phase of ["market","benchmark","financial","industry"]) {
    assert.equal((await attempt("progress",{phase,status:"succeeded",observation_through_session:manifest.data_coverage.published_through})).status,204);
  }
  for(let index=0;index<release.page_count;index++) {
    assert.equal((await attempt("verify-page",{index,release_sha256:release.release_sha256})).status,200);
  }
  assert.deepEqual(await (await attempt("publish")).json(),{data_ref:manifest.data_ref,outcome:"published"});
  const research = await clientFor(subject,"research:read research:execute");
  const tools = await research.listTools();
  assert.ok(tools.tools.some(t => t.name === "get_experiment"));
  const call = async (name,args) => {
    const response = await research.callTool({name,arguments:args});
    assert.ok(!response.isError,JSON.stringify(response.structuredContent));
    return response.structuredContent;
  };
  const overview=await (await rest("/api/data")).json();
  assert.equal(overview.data_ref,manifest.data_ref);
  const page=await call("lookup_catalog",{kinds:["field"],limit:2});
  assert.equal(page.items.length,2);
  assert.ok(page.items.every(item=>!Object.hasOwn(item,"detail")));
  const query=new URLSearchParams({kinds:"field",limit:"2",cursor:page.next_cursor});
  const next=await (await rest("/api/catalog/entries?"+query)).json();
  assert.equal(next.data_ref,overview.data_ref);
  assert.equal(next.items.length,2);
  assert.ok(next.items[0].id>page.items.at(-1).id);
  const fields=await call("lookup_catalog",{ids:["close"],data_ref:manifest.data_ref});
  assert.equal(fields.items[0].detail.unit,"CNY/share");
  assert.equal(fields.items[0].detail.known_at,"after_close");
  assert.equal(fields.items[0].detail.coverage.published_through,overview.coverage.published_through);
  if(process.env.THESISTRACE_TEST_DESKTOP==="1"){
    const {checkPublishedDataDesktop}=await import("./workspace-desktop.mjs");
    await checkPublishedDataDesktop(t,rest,manifest.data_ref,fields.items[0].detail.coverage);
  }
  const preview=await call("validate_plan",{plan:input.plan,context:{mode:"historical",run:input.run}});
  assert.equal(preview.warmup_sessions,20);
  input.expected_compile_hash=preview.compile_hash;
  const first = await call("run_experiment",{...input,request_id:"damaged-source"});
  const receipt = await call("run_experiment",input);
  const detail = () => rest("/api/experiments/" + receipt.experiment_id).then(r => r.json());
  assert.equal((await detail()).result_ref,null);
  assert.equal((await appRequest("/internal/compute/claim",{method:"POST"})).status,401);
  let claimed, damageNextManifest = true;
  const server = createServer(async (req,res) => {
    try {
      const url = new URL(req.url,"http://localhost");
      if (url.pathname.startsWith("/test-bucket/")) {
        const key = decodeURIComponent(url.pathname.slice("/test-bucket/".length));
        const corrupt = damageNextManifest && req.method === "GET" && key.startsWith("data/manifests/");
        if (corrupt) damageNextManifest = false;
        return await objectRequest(env.REPORTS,req,res,key,corrupt);
      }
      const response = await appRequest(url.pathname,{method:req.method,headers:req.headers});
      if (url.pathname.endsWith("/claim") && response.status === 200) claimed = await response.clone().json();
      res.writeHead(response.status,Object.fromEntries(response.headers)).end(Buffer.from(await response.arrayBuffer()));
    } catch (error) { res.writeHead(500).end(error.message); }
  });
  await new Promise(resolve => server.listen(0,"127.0.0.1",resolve));
  t.after(() => new Promise(resolve => server.close(resolve)));
  const origin = "http://127.0.0.1:" + server.address().port;
  const workerEnv = { ...vars, AWS_EC2_METADATA_DISABLED:"true", THESISTRACE_INTERNAL_API_ORIGIN:origin,
    THESISTRACE_COMPUTE_TOKEN:token, THESISTRACE_DATA_MOUNT:path.join(tmp,"node-cache"), THESISTRACE_S3_ENDPOINT_URL:origin,
    THESISTRACE_S3_BUCKET:"test-bucket", THESISTRACE_S3_REGION:"auto", THESISTRACE_S3_ACCESS_KEY_ID:"fixture",
    THESISTRACE_S3_SECRET_ACCESS_KEY:"not-an-external-key" };
  const poll = () => {
    const image = process.env.THESISTRACE_TEST_COMPUTE_IMAGE;
    const args = ["--role","research","--once"];
    if (!image) return run("uv",[...python,"-m","thesistrace.entrypoints.worker",...args],{cwd:root,env:workerEnv});
    const gateway = origin.replace("127.0.0.1","host.docker.internal");
    const env = {...workerEnv, THESISTRACE_INTERNAL_API_ORIGIN:gateway, THESISTRACE_S3_ENDPOINT_URL:gateway,
      THESISTRACE_DATA_MOUNT:"/var/lib/thesistrace/compute-cache"};
    const bindings = ["THESISTRACE_INTERNAL_API_ORIGIN","THESISTRACE_COMPUTE_TOKEN","THESISTRACE_DATA_MOUNT",
      "THESISTRACE_S3_ENDPOINT_URL","THESISTRACE_S3_BUCKET","THESISTRACE_S3_REGION",
      "THESISTRACE_S3_ACCESS_KEY_ID","THESISTRACE_S3_SECRET_ACCESS_KEY"];
    return run("docker",["run","--rm","--cpus","2","--memory","2g",
      ...bindings.flatMap(key => ["--env",key]),image,"thesistrace-core-worker",...args],{cwd:root,env});
  };
  await poll();
  const rejected = await call("get_experiment",{id:first.experiment_id});
  assert.equal(rejected.state,"failed");
  assert.equal(rejected.error.code,"EXECUTION_FAILED");
  const compute = await poll();
  const published = await detail();
  assert.equal(published.state,"succeeded",compute.stderr || JSON.stringify(published.error));
  assert.equal(published.metrics[0].value.toFixed(6),"0.997330");
  const ref = published.result_ref;
  const report = await call("read_result",{result_ref:ref});
  assert.equal(report.owner.experiment_id,receipt.experiment_id);
  assert.equal(report.data_ref,input.run.data_ref);
  const rows = await call("read_result",{result_ref:ref,table:"factor_summary"});
  assert.equal(rows.rows[0].values.value,published.metrics[0].value);
  const daily = await (await rest("/api/results/" + ref + "/tables/factor_daily_stats")).json();
  assert.equal(daily.rows.length,7);
  assert.equal(daily.rows[0].values.rank_ic,published.metrics[0].value);
  assert.deepEqual(daily.rows.slice(1).map(r=>r.values.rank_ic),Array(6).fill(null));
  assert.deepEqual(await call("get_experiment",{id:receipt.experiment_id}),published);
  assert.deepEqual((await (await rest("/api/billing/usage")).json()).research,{actual:2,reserved:0,limit:10,remaining:8});
  const repeated = await appRequest("/internal/compute/experiments/" + receipt.experiment_id + "/leases/" + claimed.lease_id + "/publish",
    {method:"POST", headers:{Authorization:"Bearer " + token}});
  assert.deepEqual(await repeated.json(),{result_ref:ref});
});
