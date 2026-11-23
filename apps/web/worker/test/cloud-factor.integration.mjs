import assert from "node:assert/strict";
import { createHash, randomBytes } from "node:crypto";
import { execFile } from "node:child_process";
import { mkdtemp, readFile, readdir, rm } from "node:fs/promises";
import { nodeBridge } from "./cloud-node-bridge.mjs";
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

test("offline admission to direct R2 computation to published 5-session Rank IC", async t => {
  const { env, rest, subject, clientFor } = await workspaceClient(t);
  const tmp = await mkdtemp(path.join(tmpdir(), "thesistrace-cloud-factor-"));
  t.after(() => rm(tmp,{force:true,recursive:true}));
  const vars = { ...process.env, PYTHONPATH: [path.join(root,"apps/core/src"),path.join(root,"apps/core/tests/acceptance")].join(path.delimiter) };
  const token = randomBytes(32).toString("hex");
  await env.DB.prepare("INSERT INTO compute_nodes VALUES (?,?)").bind("test-node",createHash("sha256").update(token).digest("hex")).run();
  const appRequest = (route,options) => app.fetch(new Request("https://product.example" + route,options),env);
  await run("uv",[...python,"apps/core/tests/acceptance/prepare_cloud_momentum.py",tmp,"factor-fixture"], { cwd:root, env:vars });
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
  // This price-only fixture exercises factor execution. The full operator workflow has a recorded multi-family dataset.
  await env.DB.prepare("INSERT INTO data_versions(data_ref,catalog_ref,manifest_key,published_at) VALUES(?,?,?,?)")
    .bind(manifest.data_ref,manifest.catalog_ref,"data/versions/"+manifest.data_ref+".json",new Date().toISOString()).run();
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
  const origin=await nodeBridge(t,env,{
    corrupt(key) {
      if(!damageNextManifest || !key.startsWith("data/manifests/")) return false;
      damageNextManifest=false;
      return true;
    },
    async observe(path,response) {
      if(path.endsWith("/claim") && response.status===200) claimed=await response.json();
    },
  });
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
  const multi=structuredClone(input);
  delete multi.expected_compile_hash;
  multi.request_id="multi-horizon";
  multi.plan.task.label.holding_sessions=[1,5,20];
  multi.run.evidence_level="detailed";
  const accepted=await call("run_experiment",multi);
  await poll();
  const evaluated=await call("get_experiment",{id:accepted.experiment_id});
  assert.equal(evaluated.state,"succeeded");
  const summary=await call("read_result",{result_ref:evaluated.result_ref,table:"factor_summary",
    select:["metric_id","horizon_sessions","value","valid_sessions","reason"]});
  assert.deepEqual(summary.rows.map(r=>r.values.horizon_sessions),[1,5,20]);
  const [one,five,twenty]=summary.rows.map(r=>r.values);
  assert.ok(one.valid_sessions>five.valid_sessions);
  assert.equal(five.value,published.metrics[0].value);
  assert.equal(twenty.valid_sessions,0);
  assert.equal(twenty.reason,"no_valid_sessions");
  const ranked=await call("list_experiments",{metric:{key:{id:"mean_daily_rank_ic",version:"1",horizon_sessions:5}}});
  assert.deepEqual(ranked.items.map(r=>r.experiment_id),[receipt.experiment_id,accepted.experiment_id].sort());
  for(const record of ranked.items)assert.equal(record.metrics[0].value,five.value);
  const originalEvidence=await call("read_evidence",{evidence_ref:"factor_samples."+ref});
  assert.deepEqual([originalEvidence.availability,originalEvidence.rows,originalEvidence.next_cursor],["not_recorded",[],null]);
  const manifestDetails=await call("read_result",{result_ref:evaluated.result_ref});
  const evidence=manifestDetails.tables.find(t=>t.name==="factor_samples");
  assert.equal(Date.parse(evidence.expires_at)-Date.parse(manifestDetails.published_at),7*86400000);
  const version=await env.DB.prepare("SELECT manifest_key FROM published_results WHERE result_ref=?").bind(evaluated.result_ref).first();
  const privateReport=await (await env.REPORTS.get(version.manifest_key)).json();
  assert.ok(Date.parse(privateReport.manifest.published_at)<Date.parse(manifestDetails.published_at),"upload precedes successful publication");
  assert.ok(Date.parse(privateReport.manifest.tables.find(t=>t.name==="factor_samples").expires_at)<Date.parse(evidence.expires_at));
  assert.ok(privateReport.files.factor_samples.row_index);
  const dataKey=privateReport.table_files.factor_samples;
  const reads=[];
  const bucket=env.REPORTS;
  env.REPORTS={...bucket,async get(key,options){
    const result=await bucket.get(key,options);
    reads.push({key,range:options?.range,bytes:options?.range?.length??result?.size});
    return result;
  }};
  const sampleQuery={evidence_ref:evidence.evidence_ref,limit:1,select:["session","asset","score"],where:{session:input.run.period.decision_to}};
  const sample=await call("read_evidence",sampleQuery);
  assert.equal(sample.availability,"available");
  assert.ok(sample.next_cursor);
  assert.equal(sample.rows[0].values.session,input.run.period.decision_to);
  assert.ok(reads.some(r=>r.key===dataKey && r.range));
  const readBytes=reads.filter(r=>r.key===dataKey).reduce((sum,r)=>sum+r.bytes,0);
  assert.ok(readBytes<privateReport.files.factor_samples.bytes/2);
  const {asset}=sample.rows[0].values;
  const where={session:input.run.period.decision_to,asset,horizon_sessions:5};
  const match=await call("read_evidence",{...sampleQuery,where});
  const lens=new URLSearchParams({where:JSON.stringify(where),limit:"1"});
  for(const field of sampleQuery.select)lens.append("select",field);
  assert.deepEqual(await (await rest("/api/evidence/"+evidence.evidence_ref+"?"+lens)).json(),match);
  assert.equal(match.rows[0].values.asset,asset);
  console.log("Offline R2 sample range",JSON.stringify({table_bytes:privateReport.files.factor_samples.bytes,range_bytes:readBytes,
    reads:reads.filter(r=>r.range).map(r=>r.range)}));
});
