import assert from "node:assert/strict";
import {readFile,writeFile} from "node:fs/promises";
import {join} from "node:path";
import { nodeBridge } from "./cloud-node-bridge.mjs";
import { test } from "node:test";
import app from "../index.mjs";
import { signalRequirements } from "../factor-expression.mjs";
import { ResearchError } from "../errors.mjs";
import { workspaceClient } from "./workspace-client.mjs";

import {prepareComputeMarket} from "./compute-market.mjs";

test("a mounted data generation produces a published 5-session Rank IC without reading inputs from R2", async t => {
  const { env, rest, subject, clientFor } = await workspaceClient(t);
  const {input,manifest,formulas,token,pollFrom,dataMount}=await prepareComputeMarket(t,env);
  const appRequest = (route,options) => app.fetch(new Request("https://product.example" + route,options),env);
  for (const [source, valid] of Object.entries(formulas)) {
    if (valid) assert.doesNotThrow(() => signalRequirements(source,manifest),source);
    else assert.throws(() => signalRequirements(source,manifest),ResearchError,source);
  }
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
  let claimed;
  const origin=await nodeBridge(t,env,{
    rejectRead:key=>key.startsWith("data/"),
    async observe(path,response) {
      if(path.endsWith("/claim") && response.status===200) claimed=await response.json();
    },
  });
  const poll=pollFrom(origin);
  const localManifest=join(dataMount,"versions",manifest.data_ref+".json");
  const original=await readFile(localManifest);
  await writeFile(localManifest,JSON.stringify({...manifest,generation_sha256:"f".repeat(64)}));
  try {
    await poll();
  } finally {
    await writeFile(localManifest,original);
  }
  const rejected = await call("get_experiment",{id:first.experiment_id});
  assert.equal(rejected.state,"failed");
  assert.equal(rejected.error.code,"EXECUTION_FAILED");
  assert.equal(rejected.error.issues[0].code,"SNAPSHOT_INVALID");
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
