import assert from "node:assert/strict";
import {test} from "node:test";
import {execFile} from "node:child_process";
import {promisify} from "node:util";
import {mkdtemp,rm} from "node:fs/promises";
import {tmpdir} from "node:os";
import {delimiter,join} from "node:path";
import {fileURLToPath} from "node:url";
import {workspaceClient} from "./workspace-client.mjs";
import {nodeBridge} from "./cloud-node-bridge.mjs";
import {prepareComputeMarket} from "./compute-market.mjs";

test("the timing probe measures an actual lease, published report and two reads of the same object",async t=>{
  const root = fileURLToPath(new URL("../../../../",import.meta.url));
  const {env,rest} = await workspaceClient(t);
  const market = await prepareComputeMarket(t,env);
  const receipt = await rest("/api/experiments",{method:"POST",body:JSON.stringify(market.input)});
  assert.equal(receipt.status,202);
  const experiment = (await receipt.json()).experiment_id;
  const bridge = await nodeBridge(t,env);
  const cache = await mkdtemp(join(tmpdir(),"qualification-cache-"));
  t.after(()=>rm(cache,{recursive:true,force:true}));
  const listing = await env.REPORTS.list({prefix:"data/objects/sha256/",limit:1});
  const digest = listing.objects[0].key.split("/").at(-1).split(".")[0];
  const command = [
    "import sys,json",
    "from qualify_cloud_node import measure_cache,measure_claim,node_clients",
    "events=[]",
    "with node_clients() as (gateway,s3,bucket,cache):",
    " print(json.dumps([measure_claim(gateway,s3,bucket,cache,expected=sys.argv[2],emit=events.append),measure_cache(s3,bucket,cache,sys.argv[1]),events]))",
  ].join("\n");
  const {stdout} = await promisify(execFile)("uv",["run","--project","apps/core","python","-c",command,digest,experiment],{
    cwd:root,env:{...process.env,PYTHONPATH:[join(root,"tooling/test"),join(root,"apps/core/src")].join(delimiter),
      AWS_EC2_METADATA_DISABLED:"true",THESISTRACE_INTERNAL_API_ORIGIN:bridge,THESISTRACE_COMPUTE_TOKEN:market.token,
      THESISTRACE_DATA_MOUNT:cache,THESISTRACE_S3_ENDPOINT_URL:bridge,THESISTRACE_S3_BUCKET:"test-bucket",
      THESISTRACE_S3_ACCESS_KEY_ID:"fixture",THESISTRACE_S3_SECRET_ACCESS_KEY:"fixture"},
  });
  const [job,reads,events] = JSON.parse(stdout);
  assert.equal(job.task,experiment);
  assert.deepEqual(events.map(e=>e.phase),["claim","renew","publish"]);
  assert.ok(events[0].lease_expires && events[0].lease && events[0].task===experiment);
  assert.ok(events.every(e=>e.node_fingerprint===job.node_fingerprint && Date.parse(e.end_utc)>=Date.parse(e.start_utc)));
  assert.equal(job.status,"published");
  assert.equal((await rest("/api/results/"+job.result_ref)).status,200);
  assert.deepEqual(job.requests.map(r=>r.phase),["claim","renew","publish"]);
  assert.ok(job.requests.every(r=>r.http===200 && r.ms>0));
  assert.deepEqual(reads.reads.map(r=>[r.phase,r.downloads]),[["r2_cold",1],["ssd_hit",0]]);
  assert.ok(reads.reads.every(r=>r.bytes>0 && r.ms>0));
  assert.equal(reads.reads[0].bytes,reads.reads[1].bytes);
});
