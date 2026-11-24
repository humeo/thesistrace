import { createHash, randomBytes } from "node:crypto";
import { execFile } from "node:child_process";
import { mkdtemp, readFile, readdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
const run = promisify(execFile);
const root = fileURLToPath(new URL("../../../../", import.meta.url));
const python = ["run", "--project", "apps/core", "python"];

export async function prepareComputeMarket(t,env,{benchmark=false,rotation=false,revision=null,basisGap=false,fieldWatermark=null}={}){
  const tmp = await mkdtemp(path.join(tmpdir(), "thesistrace-cloud-factor-"));
  t.after(() => rm(tmp,{force:true,recursive:true}));
  const vars = { ...process.env, PYTHONPATH: [path.join(root,"apps/core/src"),path.join(root,"apps/core/tests/acceptance")].join(path.delimiter) };
  const token = randomBytes(32).toString("hex");
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256,role) VALUES(?,?,'research')").bind("test-node",createHash("sha256").update(token).digest("hex")).run();
  await run("uv",[...python,"apps/core/tests/acceptance/prepare_cloud_momentum.py",tmp,"market-fixture",
    ...(benchmark?["benchmark"]:[]),...(rotation?["rotation"]:[]),...(revision?[revision]:[]),...(basisGap?["basis-gap"]:[])], { cwd:root, env:vars });
  const input = JSON.parse(await readFile(path.join(tmp,"request.json"),"utf8"));
  const upload=path.join(tmp,"upload");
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
    }
    await env.REPORTS.put(path.relative(upload,file).split(path.sep).join("/"),bytes,
      {customMetadata:{sha256:createHash("sha256").update(bytes).digest("hex")}});
  }
  // This price-only fixture exercises factor execution. The full operator workflow has a recorded multi-family dataset.
  await env.DB.prepare("INSERT INTO data_versions(data_ref,catalog_ref,manifest_key,published_at) VALUES(?,?,?,?)")
    .bind(manifest.data_ref,manifest.catalog_ref,"data/versions/"+manifest.data_ref+".json",new Date().toISOString()).run();
  async function certifyForward(ref){
    const data=await (await env.REPORTS.get("data/versions/"+ref+".json")).json();
    const bytes=await (await env.REPORTS.get("data/forward-coverage/"+data.generation_sha256+".json")).arrayBuffer();
    await env.DB.prepare("INSERT INTO forward_coverage_index VALUES(?,?)").bind(ref,createHash("sha256").update(Buffer.from(bytes)).digest("hex")).run();
  }
  await certifyForward(manifest.data_ref);
  const revised=revision?JSON.parse(await readFile(path.join(tmp,"revision.json"),"utf8")).data_ref:null;
  const gap=basisGap?JSON.parse(await readFile(path.join(tmp,"basis-gap.json"),"utf8")).data_ref:null;
  const dataMount=path.join(tmp,"data");
  return {input,manifest,formulas,token,revised,gap,certifyForward,dataMount,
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
