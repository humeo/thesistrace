import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import app from "../index.mjs";
import {contentHash} from "../experiment-intent.mjs";
import {datasetKey} from "../dataset-inventory.mjs";

export async function checkDatasetVariant(env,operator,token,originalLease,kind){
  const bucket=env.REPORTS;
  const read=async key=>(await bucket.get(key)).json();
  async function put(key,doc,padding=0){
    const body=Buffer.from(JSON.stringify(doc)+" ".repeat(padding));
    const sha256=createHash("sha256").update(body).digest("hex");
    const target=typeof key==="function"?key(sha256):key;
    await bucket.put(target,body,{customMetadata:{sha256}});
    return {key:target,sha256,bytes:body.length};
  }
  async function machine(suffix,body){
    return app.fetch(new Request("https://product.example/internal/compute/datasets/"+suffix,{method:"POST",
      headers:{Authorization:"Bearer "+token},body:body && JSON.stringify(body)}),env);
  }
  const command={idempotency_key:"case-"+kind,as_of:"2026-08-11T10:00:00Z"};
  assert.equal((await operator("/api/operator/data/refreshes/dataset",{method:"POST",body:JSON.stringify(command)})).status,202);
  const {lease_id}=await (await machine("claim")).json();
  const attempt=(path,body)=>machine("leases/"+lease_id+"/"+path,body);
  const prefix="data-refresh/"+lease_id+"/";
  const old="data-refresh/"+originalLease+"/";
  const release=await read(old+"release.json");
  const admission=await read("data/versions/"+release.data_ref+".json");
  const original=release.data_ref;
  const pages=await Promise.all(release.pages.map(digest=>read(old+"pages/"+digest+".json")));
  const entries=pages.flat();
  if(kind==="omitted-partition"){
    const index=entries.findIndex(e=>e.key.startsWith("data/objects/"));
    assert.notEqual(index,-1);
    entries.splice(index,1);
  }else if(["different-family","large-indicator","wrong-family-size"].includes(kind)){
    const member=entries.find(e=>e.key===datasetKey("manifests",release.generation_sha256));
    const root=await read(member.key);
    if(kind!=="different-family"){
      const family=root.families.find(f=>f.family_id==="equity.financial_indicator");
      const old=entries.find(e=>e.key===datasetKey("manifests",family.manifest_sha256));
      const large=await put(sha=>datasetKey("manifests",sha),await read(old.key),2*1024*1024);
      entries.push(large);
      family.manifest_sha256=large.sha256;
      if(kind==="large-indicator")family.manifest_byte_count=large.bytes;
    }else root.families[0].manifest_sha256=root.families[1].manifest_sha256;
    const fields=["schema_contract","data_through_session","research_sessions","field_availability","families","financial_research_readiness"];
    root.data_identity=await contentHash(Object.fromEntries(fields.map(key=>[key,root[key]])));
    Object.assign(member,await put(sha=>datasetKey("manifests",sha),root));
    const coverage=await read("data/forward-coverage/"+release.generation_sha256+".json");
    coverage.generation_sha256=member.sha256;
    release.forward_coverage_sha256=(await put("data/forward-coverage/"+member.sha256+".json",coverage)).sha256;
    release.generation_sha256=admission.generation_sha256=member.sha256;
  }else{
    const member=entries.find(e=>e.key==="data/benchmarks/"+release.benchmark_sha256+".json");
    const bench=await read(member.key);
    if(kind==="missing-benchmark-price")delete bench.levels[0].open_level;
    else delete bench.version;
    Object.assign(member,await put(sha=>"data/benchmarks/"+sha+".json",bench));
    release.benchmark_sha256=admission.benchmark_sha256=member.sha256;
  }
  release.data_ref=admission.data_ref="case-"+kind;
  release.admission_sha256=(await put("data/versions/"+release.data_ref+".json",admission)).sha256;
  release.pages=[];
  for(let offset=0;offset<entries.length;offset+=32)release.pages.push((await put(sha=>prefix+"pages/"+sha+".json",entries.slice(offset,offset+32))).sha256);
  const receipt=await put(prefix+"release.json",release);
  for(const phase of ["market","benchmark","financial","industry"]){
    assert.equal((await attempt("progress",{phase,status:"succeeded",observation_through_session:"2026-08-11"})).status,204);
  }
  for(const [index] of release.pages.entries())assert.equal((await attempt("verify-page",{index,release_sha256:receipt.sha256})).status,200);
  const valid=kind==="large-indicator";
  assert.equal((await attempt("publish")).status,valid?200:503,kind);
  assert.equal(await env.DB.prepare("SELECT data_ref FROM data_versions ORDER BY published_at DESC LIMIT 1").first("data_ref"),
    valid?release.data_ref:original);
  if(!valid)assert.equal((await attempt("fail")).status,204);
}
