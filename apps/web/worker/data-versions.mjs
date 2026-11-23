import {ResearchError} from "./errors.mjs";

export class SnapshotCoverageError extends ResearchError {
  constructor(message,path) { super("INVALID_PLAN",message,path); }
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
export async function selectResearchData(env,dataRef,catalogRef,inspect) {
  const db=env.DB;
  let previous,coverage;
  for (;;) {
    const row=dataRef ? await db.prepare("SELECT * FROM data_versions WHERE data_ref=?").bind(dataRef).first() :
      previous ? await db.prepare(`SELECT * FROM data_versions WHERE catalog_ref=? AND (published_at,data_ref)<(?,?)
        ORDER BY published_at DESC,data_ref DESC LIMIT 1`).bind(catalogRef,previous.published_at,previous.data_ref).first() :
        await db.prepare("SELECT * FROM data_versions WHERE catalog_ref=? ORDER BY published_at DESC,data_ref DESC LIMIT 1")
          .bind(catalogRef).first();
    if (!row) throw coverage ?? new ResearchError("DATA_REF_UNAVAILABLE","No published data version is available","/run/data_ref");
    if (catalogRef!==row.catalog_ref) throw new ResearchError("INVALID_PLAN","Catalog does not match the selected data","/plan/catalog_ref");
    const manifest=await readPublishedData(env,row);
    try { return {row,manifest,value:inspect(manifest)}; }
    catch (error) {
      if (dataRef || !(error instanceof SnapshotCoverageError)) throw error;
      coverage ??= error;
      previous=row;
    }
  }
}
