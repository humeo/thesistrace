import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdtemp, readFile, writeFile, rm, unlink } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import { promisify } from "node:util";
import {mountedDatasetBinding} from "./mounted-dataset-server.mjs";
import { nodeBridge } from "./cloud-node-bridge.mjs";
import schema from "../../../core/src/thesistrace/research-api.schema.json" with {type:"json"};
import { workspaceClient } from "./workspace-client.mjs";

const run=promisify(execFile);
const root=fileURLToPath(new URL("../../../../",import.meta.url));
const fixtures=path.join(root,"tests/fixtures");
const inputPrefixes=["data/","data-refresh/"];
const isDatasetInput=key=>inputPrefixes.some(prefix=>key.startsWith(prefix));

async function marketFixture(t) {
  const workspace = await workspaceClient(t);
  const {env, rest} = workspace;
  const dir=await mkdtemp(path.join(tmpdir(),"dataset-node-"));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  const mount=path.join(dir,"node-a");
  env.DATASETS=await mountedDatasetBinding(t,mount);
  function python(market, args, origin = "", token) {
    const module=market?"thesistrace.entrypoints.market":"thesistrace.entrypoints.worker";
    const image=process.env.THESISTRACE_TEST_COMPUTE_IMAGE;
    const host=image?origin.replace("127.0.0.1","host.docker.internal"):origin;
    const machine={THESISTRACE_DATA_MOUNT:image?"/case/node-a":mount};
    if(!market) Object.assign(machine,{
      THESISTRACE_INTERNAL_API_ORIGIN:host,THESISTRACE_COMPUTE_TOKEN:token,
      THESISTRACE_S3_ENDPOINT_URL:host,THESISTRACE_S3_BUCKET:"test-bucket",THESISTRACE_S3_REGION:"auto",
      THESISTRACE_S3_ACCESS_KEY_ID:"fixture",THESISTRACE_S3_SECRET_ACCESS_KEY:"not-an-external-key",
    });
    const env={...process.env,...machine};
    if(!image) return run("uv",["run","--project","apps/core","python","-m",module,...args],{cwd:root,env});
    const paths=args.map(arg=>arg.replace(fixtures,"/fixtures").replace(dir,"/case"));
    return run("docker",["run","--rm","--cpus=2","--memory=2g",...(market?["--network=none"]:[]),
      "-v",dir+":/case"+(market?"":":ro"),"-v",fixtures+":/fixtures:ro",
      ...Object.keys(machine).flatMap(key=>["--env",key]),image,
      market?"thesistrace-market":"thesistrace-core-worker",...paths],{cwd:root,env});
  }
  async function collect(through,replay,onPublished) {
    const process=python(true,["update","--through",through,"--replay",replay,
      "--capability-report",path.join(fixtures,"tushare-financial-capability.json")]);
    if(onPublished){
      const events=createInterface({input:process.child.stderr});
      events.on("line",line=>{
        if(line.startsWith("{") && JSON.parse(line).event==="published")onPublished();
      });
    }
    const {stdout}=await process;
    return JSON.parse(stdout);
  }
  const compute=(origin, token)=>python(false,["--role","research","--once"],origin,token);
  const bootstrap=JSON.parse(await readFile(path.join(fixtures,"tushare-financial-product-replay.json")));
  const updatePath=path.join(fixtures,"tushare-financial-dataset-refresh-replay.json");
  const update=JSON.parse(await readFile(updatePath));
  bootstrap.snapshot.industry_classification=update.snapshot.industry_classification;
  const firstPath=path.join(dir,"recorded-bootstrap.json");
  await writeFile(firstPath,JSON.stringify(bootstrap));
  const first=await collect("2026-08-05",firstPath);
  assert.equal(first.outcome,"published");
  assert.equal(first.published_through,"2026-08-05");
  const v1=first.data_ref;
  const head=async()=>(await (await rest("/api/data")).json()).data_ref;
  assert.equal(await head(),v1);
  const localJson=async key=>JSON.parse(await readFile(path.join(mount,key)));
  const adopt=async()=>JSON.parse((await python(true,["adopt","--data-ref",v1])).stdout);
  return { ...workspace, dir, mount, collect, compute, head, v1, localJson, adopt, update, updatePath };
}

test("a retained market is adopted idempotently and an incomplete update preserves it", {timeout:120_000}, async t => {
  const {env, dir, mount, adopt, head, v1, collect, update} = await marketFixture(t);
  // A retained volume already contains immutable research inputs but no local publication index.
  await unlink(path.join(mount,"market-catalog.json"));
  assert.equal(await head(),null);
  assert.equal((await env.DATASETS.fetch("http://dataset.internal/data/versions/"+v1+".json")).status,404);
  assert.equal((await adopt()).data_ref,v1);
  assert.equal((await adopt()).outcome,"no_change");
  assert.equal(await head(),v1);
  const brokenPath=path.join(dir,"failed-source.json");
  update.snapshot.industry_classification=[];
  await writeFile(brokenPath,JSON.stringify(update));
  await assert.rejects(collect("2026-08-11", brokenPath), error => {
    assert.equal(error.code, 2);
    assert.equal(JSON.parse(error.stderr.trim().split("\n").at(-1)).phase, "industry");
    return true;
  });
  assert.equal(await head(),v1);
});

test("publication selects data at execution and preserves reports across Worker recovery", {timeout:120_000}, async t => {
  const {env, rest, subject, clientFor, head, v1, collect, compute, localJson, updatePath} = await marketFixture(t);
  const researchToken = crypto.randomUUID(), secondToken = crypto.randomUUID();
  for (const [name, token] of [["research-a",researchToken],["research-b",secondToken]]) {
    await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256) VALUES(?,?)")
      .bind(name,createHash("sha256").update(token).digest("hex")).run();
  }
  let oldExperiment, interruptedId, interruptedClaim;
  const reached = Promise.withResolvers(), resume = Promise.withResolvers();
  t.signal.addEventListener("abort", resume.resolve, {once:true});
  const origin = await nodeBridge(t, env, {
    rejectRead: isDatasetInput, rejectUpload: isDatasetInput,
    async observe(route, response) {
      if (!route.endsWith("/claim") || response.status !== 200) return;
      const claim = await response.json();
      if (claim.experiment_id === interruptedId && !interruptedClaim) {
        interruptedClaim = claim;
        throw new Error("Injected lost claim response");
      }
    },
    async beforeGateway(route) {
      if (oldExperiment && route.includes("/experiments/"+oldExperiment+"/") && route.endsWith("/publish")) {
        reached.resolve();
        await resume.promise;
      }
    },
  });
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
  const stranded=await submit({...experiment,request_id:"interrupted-research"});
  interruptedId = stranded.experiment_id;
  // Losing the committed claim response makes the real Worker exit before it can publish.
  await assert.rejects(compute(origin, researchToken), error => error.code === 1 && /500/.test(error.stderr));
  assert.equal(interruptedClaim.experiment_id, interruptedId);
  assert.equal(interruptedClaim.frozen.run.data_ref, v1);
  assert.equal((await experimentDetail(interruptedId)).state, "running");
  oldExperiment=(await submit({...experiment,request_id:"old-market-reader"})).experiment_id;
  const oldWorker=compute(origin, secondToken);
  await Promise.race([reached.promise,oldWorker.then(()=>assert.fail("V1 worker exited before publication"))]);
  const newCommand={...experiment,request_id:"queued-before-publication"};
  let final,fresh;
  const switched=Promise.withResolvers();
  let writing;
  try {
    fresh=await submit(newCommand);
    assert.equal((await experimentDetail(fresh.experiment_id)).run.data_ref,undefined);
    writing=collect("2026-08-11",updatePath,switched.resolve);
    await Promise.race([switched.promise,writing.then(()=>assert.fail("Update ended before V1 was released")),oldWorker]);
    const v2=await head();
    assert.notEqual(v2,v1);
    assert.equal((await localJson("versions/"+v1+".json")).data_ref,v1);
    await compute(origin, researchToken);
    const current=await experimentDetail(fresh.experiment_id);
    assert.equal(current.state,"succeeded",JSON.stringify(current.error));
    assert.equal((await read(current.result_ref)).data_ref,v2);
    assert.equal((await experimentDetail(oldExperiment)).state,"running");
  } finally {
    resume.resolve();
    try {await oldWorker;} finally {if(writing)final=await writing;}
  }
  const original=await experimentDetail(oldExperiment);
  assert.equal(original.state,"succeeded",JSON.stringify(original.error));
  const report=await read(original.result_ref);
  assert.equal(report.data_ref,v1);
  assert.equal(final.outcome,"published");
  assert.equal(final.published_through,"2026-08-11");
  assert.notEqual(final.data_ref,v1);
  assert.equal(await head(),final.data_ref);
  assert.equal((await experimentDetail(stranded.experiment_id)).run.data_ref,v1);
  const client=await clientFor(subject,"research:read research:execute");
  const retry=await client.callTool({name:"run_experiment",arguments:newCommand});
  assert.deepEqual(retry.structuredContent,{...fresh,replayed:true});
  await env.DB.prepare("UPDATE experiments SET lease_expires=0 WHERE experiment_id=?").bind(stranded.experiment_id).run();
  await compute(origin, researchToken);
  const resumed=await experimentDetail(stranded.experiment_id);
  assert.equal(resumed.state,"succeeded");
  assert.equal((await read(resumed.result_ref)).data_ref,final.data_ref);
  const latest=await experimentDetail(fresh.experiment_id);
  assert.equal(latest.state,"succeeded");
  assert.equal((await read(latest.result_ref)).data_ref,final.data_ref);
  assert.deepEqual(await read(original.result_ref),report);
  await assert.rejects(localJson("versions/"+v1+".json"),{code:"ENOENT"});
  assert.equal((await env.DATASETS.fetch("http://dataset.internal/data/versions/"+v1+".json")).status,404);
  for(const prefix of inputPrefixes)assert.deepEqual((await env.REPORTS.list({prefix})).objects,[]);
  assert.equal((await env.DATASETS.fetch("http://dataset.internal/data/objects/sha256/sample.parquet")).status,404);
});
