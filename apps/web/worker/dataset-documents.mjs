import {ResearchError} from "./errors.mjs";
import {sha256} from "./sha256.mjs";
import {z} from "zod/v3";

const unavailable=()=>new ResearchError("TEMPORARILY_UNAVAILABLE","Published dataset documents are unavailable");

async function datasetRequest(env,key,options) {
  const url=new URL("http://dataset.internal");
  url.pathname="/"+key;
  let response;
  try {
    response=await env.DATASETS.fetch(url.href,options);
  } catch {
    throw unavailable();
  }
  if(response.status===404)return null;
  if(!response.ok)throw unavailable();
  return response;
}

export function datasetDocument(env,key) {
  return datasetRequest(env,key);
}

export async function verifiedDatasetJson(env,key,digest) {
  const file=await datasetDocument(env,key);
  if(!file)throw unavailable();
  const bytes=await file.arrayBuffer();
  if(await sha256(bytes)!==digest)throw unavailable();
  try{return JSON.parse(new TextDecoder().decode(bytes));}catch{throw unavailable();}
}

const hash=z.string().regex(/^[a-f0-9]{64}$/);
const release=z.object({
  data_ref:z.string(),catalog_ref:z.string(),published_at:z.string(),manifest_key:z.string(),
  admission_sha256:hash,catalog_sha256:hash,forward_coverage_sha256:hash,
});

export async function queryReleases(env,query) {
  const response=await datasetRequest(env,"releases/query",{
    method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(query),
  });
  const result=z.object({rows:z.array(release).max(query.limit??1)}).safeParse(await response?.json().catch(()=>null));
  if(!result.success)throw unavailable();
  return result.data.rows;
}

export async function resolveRelease(env,dataRef,catalogRef) {
  const [row]=await queryReleases(env,{mode:"resolve",data_ref:dataRef,catalog_ref:dataRef?undefined:catalogRef});
  if(row && (dataRef ? row.data_ref!==dataRef : catalogRef && row.catalog_ref!==catalogRef))throw unavailable();
  return row;
}

export async function selectDatasetCoverage(env,refs,period,fields,coverage) {
  const response=await datasetRequest(env,"coverage",{
    method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({refs,decision_from:period.decision_from,decision_to:period.decision_to,fields,coverage}),
  });
  const selection=await response?.json().catch(()=>null);
  if(!Array.isArray(selection?.refs))throw unavailable();
  return {eligible:new Set(selection.refs),incomplete:selection.incomplete===true};
}
