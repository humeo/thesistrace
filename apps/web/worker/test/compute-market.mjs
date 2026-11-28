import { createHash, randomBytes } from "node:crypto";
import { execFile } from "node:child_process";
import { mkdtemp, readFile, readdir, rename, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import {registerFixtureRelease} from "./dataset-fixture-binding.mjs";
const run = promisify(execFile);
const root = fileURLToPath(new URL("../../../../", import.meta.url));
const python = ["run", "--project", "apps/core", "python"];

export async function prepareComputeMarket(t,env,{benchmark=false,rotation=false,revision=null,basisGap=false,fieldWatermark=null}={}){
  const tmp = await mkdtemp(path.join(tmpdir(), "thesistrace-cloud-factor-"));
  t.after(() => rm(tmp,{force:true,recursive:true}));
  const vars = { ...process.env, PYTHONPATH: [path.join(root,"apps/core/src"),path.join(root,"apps/core/tests/acceptance")].join(path.delimiter) };
  const token = randomBytes(32).toString("hex");
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256) VALUES(?,?)").bind("test-node",createHash("sha256").update(token).digest("hex")).run();
  await run("uv",[...python,"apps/core/tests/acceptance/prepare_cloud_momentum.py",tmp,"market-fixture",
    ...(benchmark?["benchmark"]:[]),...(rotation?["rotation"]:[]),...(revision?[revision]:[]),...(basisGap?["basis-gap"]:[])], { cwd:root, env:vars });
  const input = JSON.parse(await readFile(path.join(tmp,"request.json"),"utf8"));
  const upload=path.join(tmp,"upload");
  const dataMount=path.join(tmp,"data");
  const release=JSON.parse(await readFile(path.join(tmp,"release-receipt.json"),"utf8"));
  const manifest = JSON.parse(await readFile(path.join(upload,"data","versions",release.data_ref+".json"),"utf8"));
  const formulas = JSON.parse(await readFile(path.join(tmp,"formula-parity.json"),"utf8"));
  for (const entry of await readdir(upload,{recursive:true,withFileTypes:true})) {
    if (!entry.isFile()) continue;
    const file = path.join(entry.parentPath,entry.name);
    let bytes=await readFile(file);
    if(fieldWatermark && file===path.join(upload,"data","versions",release.data_ref+".json")){
      manifest.field_coverage[fieldWatermark.family].published_through=fieldWatermark.through;
      bytes=Buffer.from(JSON.stringify(manifest));
      await writeFile(path.join(dataMount,"versions",release.data_ref+".json"),bytes);
    }
    await env.REPORTS.put(path.relative(upload,file).split(path.sep).join("/"),bytes,
      {customMetadata:{sha256:createHash("sha256").update(bytes).digest("hex")}});
  }
  const releases=[release];
  const revised=revision && JSON.parse(await readFile(path.join(tmp,"revision.json"),"utf8"));
  const gap=basisGap && JSON.parse(await readFile(path.join(tmp,"basis-gap.json"),"utf8"));
  if(revised)releases.push(revised);
  if(gap)releases.push(gap);
  async function publishVersion(ref,stamp){
    const metadata=releases.find(row=>row.data_ref===ref);
    const row=await registerFixtureRelease(env.REPORTS,"data/versions/"+ref+".json",stamp);
    const current={...metadata,...row,published_at:new Date(row.published_at).toISOString()};
    const catalog=path.join(dataMount,"market-catalog.json");
    await writeFile(catalog+".tmp",JSON.stringify({current}));
    await rename(catalog+".tmp",catalog);
  }
  await publishVersion(manifest.data_ref);
  return {input,manifest,formulas,token,revised:revised?.data_ref,gap:gap?.data_ref,publishVersion,dataMount,
    pollFrom:(origin,nodeToken=token)=>researchPoll(origin,vars,dataMount,nodeToken)};
}

export function researchPoll(origin,vars,dataMount,token){
  const workerEnv = { ...vars, AWS_EC2_METADATA_DISABLED:"true", THESISTRACE_INTERNAL_API_ORIGIN:origin,
    THESISTRACE_COMPUTE_TOKEN:token, THESISTRACE_DATA_MOUNT:dataMount, THESISTRACE_S3_ENDPOINT_URL:origin,
    THESISTRACE_S3_BUCKET:"test-bucket", THESISTRACE_S3_REGION:"auto", THESISTRACE_S3_ACCESS_KEY_ID:"fixture",
    THESISTRACE_S3_SECRET_ACCESS_KEY:"not-an-external-key" };
  return () => {
    const image = process.env.THESISTRACE_TEST_COMPUTE_IMAGE;
    const args = ["--role","research","--once"];
    if (!image) return run("uv",[...python,"-m","thesistrace.entrypoints.worker",...args],{cwd:root,env:workerEnv});
    const gateway = origin.replace("127.0.0.1","host.docker.internal");
    const env = {...workerEnv, THESISTRACE_INTERNAL_API_ORIGIN:gateway, THESISTRACE_S3_ENDPOINT_URL:gateway,
      THESISTRACE_DATA_MOUNT:"/var/lib/thesistrace/data"};
    const bindings = ["THESISTRACE_INTERNAL_API_ORIGIN","THESISTRACE_COMPUTE_TOKEN","THESISTRACE_DATA_MOUNT",
      "THESISTRACE_S3_ENDPOINT_URL","THESISTRACE_S3_BUCKET","THESISTRACE_S3_REGION",
      "THESISTRACE_S3_ACCESS_KEY_ID","THESISTRACE_S3_SECRET_ACCESS_KEY"];
    return run("docker",["run","--rm","--cpus","2","--memory","2g","--mount",
      "type=bind,source="+dataMount+",target="+env.THESISTRACE_DATA_MOUNT+",readonly",
      ...bindings.flatMap(key => ["--env",key]),image,"thesistrace-core-worker",...args],{cwd:root,env});
  };
}
