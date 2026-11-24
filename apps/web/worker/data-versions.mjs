import {ResearchError} from "./errors.mjs";
import {datasetDocument,selectDatasetCoverage} from "./dataset-documents.mjs";
import {contentHash} from "./experiment-intent.mjs";

export class SnapshotCoverageError extends ResearchError {
  constructor(message,path,field=null,code="INVALID_PLAN",coverage=null) {
    super("INVALID_PLAN",message,path);
    this.field=field;
    this.coverage=coverage;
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
      "/run/data_ref",null,"INVALID_PLAN",{family,history,end});
  }
}

export async function readLanguageCatalog(env,catalogRef){
  const file=await datasetDocument(env,"data/catalogs/"+catalogRef+".json");
  const catalog=file && await file.json();
  if(catalog?.catalog_ref!==catalogRef || !Array.isArray(catalog.entries))
    throw new ResearchError("TEMPORARILY_UNAVAILABLE","Published field catalog is unavailable");
  return catalog;
}

export async function readPublishedData(env,row) {
  const object=await datasetDocument(env,row.manifest_key);
  if (!object) throw new ResearchError("TEMPORARILY_UNAVAILABLE","Published data manifest is unavailable");
  const manifest=await object.json();
  if (manifest.data_ref!==row.data_ref || manifest.catalog_ref!==row.catalog_ref) {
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
  const db=env.DB;
  const row=dataRef ? await db.prepare("SELECT * FROM data_versions WHERE data_ref=?").bind(dataRef).first() :
    catalogRef ? await db.prepare("SELECT * FROM data_versions WHERE catalog_ref=? ORDER BY published_at DESC,data_ref DESC LIMIT 1").bind(catalogRef).first() :
      await db.prepare("SELECT * FROM data_versions ORDER BY published_at DESC,data_ref DESC LIMIT 1").first();
  if (!row) throw new ResearchError(dataRef || !catalogRef ? "DATA_REF_UNAVAILABLE" : "NOT_FOUND","Published data or catalog was not found");
  if (catalogRef && catalogRef!==row.catalog_ref) throw new ResearchError("INVALID_INPUT","Requested catalog differs from the data version","/catalog_ref");
  return {row,manifest:await readPublishedData(env,row)};
}

// Published rows are immutable. Seek backwards only when an input is missing from a newer snapshot.
export async function selectResearchData(env,dataRef,catalogRef,period,inspect,verify) {
  const db=env.DB;
  let row=dataRef ? await db.prepare("SELECT * FROM data_versions WHERE data_ref=?").bind(dataRef).first() :
    await db.prepare("SELECT * FROM data_versions WHERE catalog_ref=? ORDER BY published_at DESC,data_ref DESC LIMIT 1").bind(catalogRef).first();
  if(!row) throw new ResearchError("DATA_REF_UNAVAILABLE","No published data version is available","/run/data_ref");
  if(row.catalog_ref!==catalogRef) throw new ResearchError("INVALID_PLAN","Catalog does not match the selected data","/plan/catalog_ref");
  let firstError;
  const missingFields=new Set();
  const missingCoverage=new Map();
  let cursor=row;
  let candidates=[];
  for(;;){
    if(!row)throw new ResearchError("TEMPORARILY_UNAVAILABLE","Published dataset coverage is unavailable");
    const manifest=await readPublishedData(env,row);
    try {
      const value=inspect(manifest);
      if(verify)await verify(manifest);
      return {row,manifest,value};
    }
    catch(error){
      if(dataRef || !(error instanceof SnapshotCoverageError)) throw error;
      firstError??=error;
      const newField=error.field && !missingFields.has(error.field);
      const predicate=error.coverage && JSON.stringify(error.coverage);
      const newCoverage=predicate && !missingCoverage.has(predicate);
      if(newField || newCoverage) {
        if(newField)missingFields.add(error.field);
        if(newCoverage)missingCoverage.set(predicate,error.coverage);
        cursor=row;
        candidates=[];
      }
    }
    while(!candidates.length){
      const matches=await db.prepare(`SELECT * FROM data_versions WHERE catalog_ref=? AND (published_at,data_ref)<(?,?)
        ORDER BY published_at DESC,data_ref DESC LIMIT 256`)
        .bind(catalogRef,cursor.published_at,cursor.data_ref).all();
      const page=matches.results;
      if(!page.length)throw firstError;
      cursor=page.at(-1);
      const {eligible,incomplete}=await selectDatasetCoverage(env,page.map(item=>item.data_ref),period,
        [...missingFields],[...missingCoverage.values()]);
      candidates=page.filter(item=>eligible.has(item.data_ref));
      if(incomplete)candidates.push(null);
    }
    row=candidates.shift();
  }
}
