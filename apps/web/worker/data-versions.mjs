import {ResearchError} from "./errors.mjs";
import {resolveRelease,verifiedDatasetJson} from "./dataset-documents.mjs";
import {contentHash} from "./experiment-intent.mjs";

export class SnapshotCoverageError extends ResearchError {
  constructor(message,path,code="INVALID_PLAN") {
    super("INVALID_PLAN",message,path);
    if(code!=="INVALID_PLAN")this.body.error.issues=[{code,message,path}];
  }
}

export function requireFamilyCoverage(manifest,family,first,history,end) {
  const begin=manifest.research_sessions[first-history];
  const bounds=manifest.family_coverage[family],quality=manifest.field_coverage?.[family];
  if(!bounds || bounds.start>begin || bounds.end<end ||
     (quality && (!quality.published_through || quality.published_through<end ||
        quality.known_gaps.some(g=>g.from<=end && g.to>=begin)))) {
    throw new SnapshotCoverageError("Required data family does not cover the study period: "+family,
      "/run/period");
  }
}

export async function readLanguageCatalog(env,row){
  const catalog=await verifiedDatasetJson(env,"data/catalogs/"+row.catalog_ref+".json",row.catalog_sha256);
  if(catalog?.catalog_ref!==row.catalog_ref || !Array.isArray(catalog.entries))
    throw new ResearchError("TEMPORARILY_UNAVAILABLE","Published field catalog is unavailable");
  return catalog;
}

export async function readPublishedData(env,row) {
  const manifest=await verifiedDatasetJson(env,row.manifest_key,row.admission_sha256);
  if (manifest?.data_ref!==row.data_ref || manifest.catalog_ref!==row.catalog_ref) {
    throw new ResearchError("TEMPORARILY_UNAVAILABLE","Published data manifest differs from its index");
  }
  if(/^data_[0-9a-f]{64}$/.test(row.data_ref)){
    const identity={generation_sha256:manifest.generation_sha256,
      benchmark_sha256:manifest.benchmark_sha256??null,catalog_ref:manifest.catalog_ref};
    if("data_"+await contentHash(identity)!==row.data_ref)
      throw new ResearchError("TEMPORARILY_UNAVAILABLE","Published data manifest has the wrong generation");
  }
  return manifest;
}

export async function catalogVersion(env,dataRef,catalogRef) {
  const row=await resolveRelease(env,dataRef,catalogRef);
  if (!row) throw new ResearchError(dataRef || !catalogRef ? "DATA_REF_UNAVAILABLE" : "NOT_FOUND","Published data or catalog was not found");
  if (catalogRef && catalogRef!==row.catalog_ref) throw new ResearchError("INVALID_INPUT","Requested catalog differs from the data version","/catalog_ref");
  return {row,manifest:await readPublishedData(env,row)};
}

export async function researchRelease(env,dataRef,catalogRef) {
  const row=await resolveRelease(env,dataRef,catalogRef);
  if(!row) throw new ResearchError("DATA_REF_UNAVAILABLE","No published data version is available",dataRef ? "/run/data_ref" : "/run");
  if(row.catalog_ref!==catalogRef) throw new ResearchError("INVALID_PLAN","Catalog does not match the selected data","/plan/catalog_ref");
  return row;
}

export async function inspectResearchData(env,row,inspect,verify) {
  const manifest=await readPublishedData(env,row);
  const value=inspect(manifest);
  if(verify)await verify(manifest);
  return {row,manifest,value};
}
