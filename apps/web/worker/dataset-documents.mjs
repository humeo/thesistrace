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

const overview=z.object({
  data_ref:z.string(),catalog_ref:z.string(),coverage:z.record(z.unknown()),
  fields:z.record(z.unknown()),family_coverage:z.record(z.unknown()),
});

export async function currentOverview(env) {
  const response=await datasetRequest(env,"current/overview");
  if(!response)throw unavailable();
  const result=overview.nullable().safeParse(await response.json().catch(()=>undefined));
  if(!result.success)throw unavailable();
  return result.data;
}

export async function resolveRelease(env,dataRef,catalogRef) {
  const response=await datasetRequest(env,"current");
  if(!response)throw unavailable();
  let body;
  try { body=await response.json(); } catch { throw unavailable(); }
  const result=release.nullable().safeParse(body);
  if(!result.success)throw unavailable();
  const row=result.data;
  if(!row || (dataRef ? row.data_ref!==dataRef : catalogRef && row.catalog_ref!==catalogRef))return null;
  return row;
}
