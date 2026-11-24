import {ResearchError} from "./errors.mjs";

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

export async function selectDatasetCoverage(env,refs,period,fields,coverage) {
  const response=await datasetRequest(env,"coverage",{
    method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({refs,decision_from:period.decision_from,decision_to:period.decision_to,fields,coverage}),
  });
  const selection=await response?.json().catch(()=>null);
  if(!Array.isArray(selection?.refs))throw unavailable();
  return {eligible:new Set(selection.refs),incomplete:selection.incomplete===true};
}
