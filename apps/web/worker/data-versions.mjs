import {ResearchError} from "./errors.mjs";

export class SnapshotCoverageError extends ResearchError {
  constructor(message,path,field=null,code="INVALID_PLAN") {
    super("INVALID_PLAN",message,path);
    this.field=field;
    if(code!=="INVALID_PLAN")this.body.error.issues=[{code,message,path}];
  }
}

export function requireFamilyCoverage(manifest,family,begin,end) {
  const bounds=manifest.family_coverage[family],quality=manifest.field_coverage?.[family];
  if(!bounds || bounds.start>begin || bounds.end<end ||
     (quality && (!quality.published_through || quality.published_through<end ||
        quality.known_gaps.some(g=>g.from<=end && g.to>=begin)))) {
    throw new SnapshotCoverageError("Required data family does not cover the study period: "+family,"/run/data_ref");
  }
}

export async function readLanguageCatalog(env,catalogRef){
  const file=await env.REPORTS.get("data/catalogs/"+catalogRef+".json");
  const catalog=file && await file.json();
  if(catalog?.catalog_ref!==catalogRef || !Array.isArray(catalog.entries))
    throw new ResearchError("TEMPORARILY_UNAVAILABLE","Published field catalog is unavailable");
  return catalog;
}

export async function readPublishedData(env,row) {
  const object=await env.REPORTS.get(row.manifest_key);
  if (!object) throw new ResearchError("TEMPORARILY_UNAVAILABLE","Published data manifest is unavailable");
  const manifest=await object.json();
  if (manifest.data_ref!==row.data_ref || manifest.catalog_ref!==row.catalog_ref) {
    throw new ResearchError("TEMPORARILY_UNAVAILABLE","Published data manifest differs from its index");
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
  let manifest=await readPublishedData(env,row);
  const language=manifest;
  let firstError;
  const missingFields=new Set();
  let candidates=[];
  for(;;){
    try {
      if(row.coverage_json) {
        inspect({...language,...JSON.parse(row.coverage_json)});
        manifest=await readPublishedData(env,row);
      }
      const value=inspect(manifest);
      if(verify)await verify(manifest);
      return {row,manifest,value};
    }
    catch(error){
      if(dataRef || !(error instanceof SnapshotCoverageError)) throw error;
      firstError??=error;
      if(error.field && !missingFields.has(error.field)) {missingFields.add(error.field);candidates=[];}
    }
    if(!candidates.length){
      const matches=await db.prepare(`SELECT v.*,b.coverage_json FROM data_versions v LEFT JOIN dataset_search_bounds b USING(data_ref)
        WHERE v.catalog_ref=? AND (v.published_at,v.data_ref)<(?,?) AND (
          b.data_ref IS NULL OR (b.first_session<=? AND b.last_session>=?
          AND EXISTS(SELECT 1 FROM json_each(b.coverage_json,'$.research_sessions') WHERE value=?)
          AND EXISTS(SELECT 1 FROM json_each(b.coverage_json,'$.research_sessions') WHERE value=?) AND NOT EXISTS(
            SELECT 1 FROM json_each(?) needed WHERE needed.value NOT IN(SELECT value FROM json_each(b.fields_json)))))
        ORDER BY v.published_at DESC,v.data_ref DESC LIMIT 32`)
        .bind(catalogRef,row.published_at,row.data_ref,period.decision_from,period.decision_to,period.decision_from,period.decision_to,JSON.stringify([...missingFields])).all();
      candidates=matches.results;
      if(!candidates.length)throw firstError;
    }
    row=candidates.shift();
    if(!row.coverage_json) manifest=await readPublishedData(env,row);
  }
}
