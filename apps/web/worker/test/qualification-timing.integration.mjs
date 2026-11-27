import assert from "node:assert/strict";
import {createHash,randomBytes} from "node:crypto";
import {mkdtemp,rm,writeFile} from "node:fs/promises";
import {tmpdir} from "node:os";
import {test} from "node:test";
import {execFile} from "node:child_process";
import {promisify} from "node:util";
import {delimiter,join} from "node:path";
import {fileURLToPath} from "node:url";
import {workspaceClient} from "./workspace-client.mjs";
import {nodeBridge} from "./cloud-node-bridge.mjs";
import {prepareComputeMarket} from "./compute-market.mjs";

test("two timing probes race for a real lease and the winner publishes a measurable report",async t=>{
  const root = fileURLToPath(new URL("../../../../",import.meta.url));
  const {env,rest} = await workspaceClient(t);
  const market = await prepareComputeMarket(t,env);
  delete market.input.run.data_ref;
  const receipt = await rest("/api/experiments",{method:"POST",body:JSON.stringify(market.input)});
  assert.equal(receipt.status,202);
  const experiment = (await receipt.json()).experiment_id;
  const otherToken = randomBytes(32).toString("hex");
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256) VALUES(?,?)")
    .bind("test-other-node",createHash("sha256").update(otherToken).digest("hex")).run();
  const contenders = Promise.withResolvers();
  let claims = 0;
  const bridge = await nodeBridge(t,env,{
    rejectRead:key=>key.startsWith("data/"),
    async beforeGateway(path){
      if(path!=="/internal/compute/claim")return;
      if(++claims===2)contenders.resolve();
      const deadline=AbortSignal.timeout(10_000);
      await Promise.race([contenders.promise,new Promise((_,reject)=>{
        deadline.addEventListener("abort",()=>reject(deadline.reason),{once:true});
      })]);
    },
  });
  const listing = await env.REPORTS.list({prefix:"data/objects/sha256/",limit:1});
  const digest = listing.objects[0].key.split("/").at(-1).split(".")[0];
  const command = [
    "import sys,json",
    "from qualify_cloud_node import measure_input,measure_report,measure_claim,node_clients",
    "events=[]",
    "with node_clients() as (gateway,s3,bucket,cache):",
    " job=measure_claim(gateway,s3,bucket,cache,expected=sys.argv[2],emit=events.append)",
    " reads=report=None",
    " if job['status']=='published':",
    "  report=measure_report(s3,bucket,f\"attempts/{job['task']}/{job['lease']}/manifest.json\")",
    "  reads=measure_input(cache,sys.argv[1])",
    " print(json.dumps([job,reads,report,events]))",
  ].join("\n");
  const run = promisify(execFile);
  const probes = await Promise.all([market.token,otherToken].map(async token=>{
    const {stdout}=await run("uv",["run","--no-sync","--project","apps/core","python","-c",command,digest,experiment],{
      cwd:root,env:{...process.env,PYTHONPATH:[join(root,"tooling/test"),join(root,"apps/core/src")].join(delimiter),
        AWS_EC2_METADATA_DISABLED:"true",THESISTRACE_INTERNAL_API_ORIGIN:bridge,THESISTRACE_COMPUTE_TOKEN:token,
        THESISTRACE_DATA_MOUNT:market.dataMount,THESISTRACE_S3_ENDPOINT_URL:bridge,THESISTRACE_S3_BUCKET:"test-bucket",
        THESISTRACE_S3_ACCESS_KEY_ID:"fixture",THESISTRACE_S3_SECRET_ACCESS_KEY:"fixture"},
    });
    return JSON.parse(stdout);
  }));
  assert.deepEqual(probes.map(([job])=>job.status).sort(),["idle","published"]);
  const [job,reads,report,events] = probes.find(([job])=>job.status==="published");
  const logs = await mkdtemp(join(tmpdir(),"thesistrace-race-evidence-"));
  t.after(()=>rm(logs,{recursive:true,force:true}));
  const files = await Promise.all(probes.map(async ([job,,,events])=>{
    const file=join(logs,job.status+".jsonl");
    await writeFile(file,events.map(event=>JSON.stringify(event)).join("\n"));
    return file;
  }));
  const verification = await run("uv",["run","--no-sync","--project","apps/core","python",
    "tooling/test/verify_cloud_timings.py","race",experiment,...files],{cwd:root});
  assert.deepEqual(JSON.parse(verification.stdout),{
    race_verified:experiment,winning_lease:job.lease,result_ref:job.result_ref,
  });
  assert.equal(job.task,experiment);
  assert.deepEqual(events.map(e=>e.phase),["claim","renew","publish"]);
  assert.ok(events[0].lease_expires && events[0].lease && events[0].task===experiment);
  assert.ok(events.every(e=>e.node_fingerprint===job.node_fingerprint && Date.parse(e.end_utc)>=Date.parse(e.start_utc)));
  assert.equal(job.status,"published");
  assert.equal((await rest("/api/results/"+job.result_ref)).status,200);
  assert.deepEqual(job.requests.map(r=>r.phase),["claim","renew","publish"]);
  assert.ok(job.requests.every(r=>r.http===200 && r.ms>0));
  assert.deepEqual(reads.reads.map(r=>r.phase),["mounted_first","mounted_repeat"]);
  assert.ok(reads.reads.every(r=>r.bytes>0 && r.ms>0));
  assert.equal(reads.reads[0].bytes,reads.reads[1].bytes);
  assert.equal(report.phase,"report_r2");
  assert.equal(report.result_ref,job.result_ref);
  assert.ok(report.bytes>0 && report.ms>0);
});
