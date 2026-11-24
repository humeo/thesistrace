import {z} from "zod";
import {ResearchError} from "./errors.mjs";
import {sha256} from "./sha256.mjs";
import {datasetRequestKey} from "./operator-data.mjs";

const digest=z.string().regex(/^[0-9a-f]{64}$/);
const identifier=z.string().regex(/^[A-Za-z0-9._~-]{1,128}$/);
const release=z.object({
  data_ref:identifier,catalog_ref:identifier,generation_sha256:digest,benchmark_sha256:digest,
  admission_sha256:digest,catalog_sha256:digest,forward_coverage_sha256:digest,pages:z.array(digest).min(1).max(16384),
}).strict();
const publicationReceipt=z.object({release_sha256:digest}).strict();
const MiB=1024*1024;
const phaseNames=["market","benchmark","financial","industry"];
const current="lease_id=? AND lease_node=? AND status='running' AND lease_expires>unixepoch()";
const head="(SELECT data_ref FROM data_versions ORDER BY published_at DESC,data_ref DESC LIMIT 1)";
const now="strftime('%Y-%m-%dT%H:%M:%fZ','now')";
const publicationTime=`(SELECT CASE WHEN MAX(published_at)>=${now} THEN strftime('%Y-%m-%dT%H:%M:%fZ',MAX(published_at),'+0.001 seconds')
  ELSE ${now} END FROM data_versions)`;
const state=()=>new ResearchError("STATE_CONFLICT","This data publication is no longer current");
const incomplete=()=>new ResearchError("TEMPORARILY_UNAVAILABLE","Dataset publication files are missing or inconsistent");
const leaseArgs=c=>[c.req.param("lease"),c.get("node")];

async function hashedJson(bucket,key,hash,maxBytes) {
  return decodeHashed(await bucket.get(key),hash,maxBytes);
}

async function decodeHashed(object,hash,maxBytes) {
  if(!object || object.size>maxBytes) throw incomplete();
  const bytes=await object.arrayBuffer();
  const result=await sha256(bytes);
  if(result!==hash) throw incomplete();
  let document;
  try {document=JSON.parse(new TextDecoder().decode(bytes));} catch {throw incomplete();}
  if(!document || typeof document!=="object" || Array.isArray(document)) throw incomplete();
  return document;
}

function validated(schema,input) {
  const result=schema.safeParse(input);
  if(!result.success) throw incomplete();
  return result.data;
}

async function publish(c) {
  const receipt=publicationReceipt.safeParse(await c.req.json().catch(()=>null));
  if(!receipt.success) throw new ResearchError("INVALID_INPUT","Expected a dataset release checksum");
  const {release_sha256:releaseSha}=receipt.data;
  const db=c.env.DB;
  const [lease,node]=leaseArgs(c);
  const prior=()=>db.prepare(`SELECT published_ref AS data_ref,outcome FROM dataset_refreshes
    WHERE lease_id=? AND lease_node=? AND status='succeeded' AND release_sha256=?`)
    .bind(lease,node,releaseSha).first();
  const row=await db.prepare("SELECT base_ref,stages_json FROM dataset_refreshes WHERE "+current).bind(lease,node).first();
  if(!row){const accepted=await prior();if(accepted) return c.json(accepted);throw state();}
  const stages=JSON.parse(row.stages_json);
  if(phaseNames.some(name=>stages[name]?.status!=="succeeded")) throw incomplete();

  // The authorized data node writes the release last, after all immutable uploads.
  // The Gateway reads only the publication metadata needed to install the new Head.
  const bucket=c.env.REPORTS;
  const metadata=validated(release,await hashedJson(
    bucket,"data-refresh/"+lease+"/release.json",releaseSha,2*MiB,
  ));
  const ref=metadata.data_ref;
  const manifestKey="data/versions/"+ref+".json";
  const admission=await hashedJson(bucket,manifestKey,metadata.admission_sha256,4*1024*1024);
  const catalog=await hashedJson(bucket,"data/catalogs/"+metadata.catalog_ref+".json",metadata.catalog_sha256,8*1024*1024);
  if(admission.data_ref!==ref || admission.catalog_ref!==metadata.catalog_ref || catalog.catalog_ref!==metadata.catalog_ref ||
    !Array.isArray(catalog.entries) || !catalog.entries.length || admission.generation_sha256!==metadata.generation_sha256 ||
    (admission.benchmark_sha256 ?? null)!==metadata.benchmark_sha256 || !Array.isArray(admission.research_sessions) ||
    !admission.research_sessions.length || !admission.data_coverage?.published_through ||
    !admission.fields || !admission.field_coverage) throw incomplete();
  const coverage=await hashedJson(bucket,"data/forward-coverage/"+metadata.generation_sha256+".json",metadata.forward_coverage_sha256,4*MiB);
  if(coverage.generation_sha256!==metadata.generation_sha256 || !Array.isArray(coverage.missing_sessions) ||
    !Array.isArray(admission.universes) ||
    !admission.universes.every(u=>Array.isArray(coverage.missing_universe_sessions?.[u])))throw incomplete();
  const through=admission.data_coverage.published_through;
  if(admission.research_sessions.at(-1)!==through ||
    phaseNames.some(name=>stages[name].observation_through_session!==through))throw incomplete();
  // The guarded insertion and its receipt commit in one D1 transaction. A different head or an expired lease admits nothing.
  const [,updated]=await db.batch([
    db.prepare(`INSERT INTO data_versions(data_ref,catalog_ref,manifest_key,published_at)
      SELECT ?,?,?,${publicationTime} FROM dataset_refreshes WHERE ${current} AND base_ref IS ${head}
      ON CONFLICT(data_ref) DO NOTHING`).bind(ref,metadata.catalog_ref,manifestKey,lease,node),
    db.prepare(`UPDATE dataset_refreshes SET status='succeeded',published_ref=?,outcome=CASE WHEN base_ref=? THEN 'no_change' ELSE 'published' END,
      phase='publication',release_sha256=?,updated_at=${now} WHERE lease_id=? AND lease_node=? AND status='running' AND
      ((changes()=1) OR (lease_expires>unixepoch() AND base_ref=? AND base_ref IS ${head}))`)
      .bind(ref,ref,releaseSha,lease,node,ref),
    db.prepare(`INSERT INTO forward_coverage_index SELECT published_ref,? FROM dataset_refreshes
      WHERE lease_id=? AND lease_node=? AND status='succeeded' ON CONFLICT(data_ref) DO NOTHING`).bind(metadata.forward_coverage_sha256,lease,node),
    db.prepare(`INSERT INTO dataset_search_bounds(data_ref,first_session,last_session,fields_json,coverage_json)
      SELECT published_ref,?,?,?,? FROM dataset_refreshes WHERE lease_id=? AND lease_node=? AND status='succeeded'
      ON CONFLICT(data_ref) DO NOTHING`).bind(admission.research_sessions[0],through,JSON.stringify(Object.keys(admission.fields)),
        JSON.stringify({research_sessions:admission.research_sessions,fields:admission.fields,family_coverage:admission.family_coverage,field_coverage:admission.field_coverage}),lease,node),
  ]);
  if(!updated.meta.changes){const receipt=await prior();if(receipt) return c.json(receipt);throw state();}
  return c.json(await prior());
}

export function mountDatasetCompute(app) {
  const base="/internal/compute/datasets";
  app.post(base+"/claim",async c=>{
    const initialImportKey=c.req.query("initial_import_key") ?? null;
    if(initialImportKey!==null && !datasetRequestKey.safeParse(initialImportKey).success)
      throw new ResearchError("INVALID_INPUT","Invalid initial import request key");
    const row=await c.env.DB.prepare(`UPDATE dataset_refreshes SET status='running',phase='preparation',attempt_count=attempt_count+1,
      base_ref=${head},lease_node=?,lease_id=?,lease_expires=unixepoch()+120,release_sha256=NULL,
      stages_json='{}',updated_at=${now}
      WHERE idempotency_key=(SELECT idempotency_key FROM dataset_refreshes WHERE (? IS NULL OR idempotency_key=?)
        AND (status='accepted' OR (status='running' AND lease_expires<=unixepoch())) ORDER BY created_at,idempotency_key LIMIT 1)
      AND (? IS NULL OR ${head} IS NULL)
      AND NOT EXISTS(SELECT 1 FROM dataset_refreshes WHERE status='running' AND lease_expires>unixepoch())
      RETURNING idempotency_key,lease_id,as_of,base_ref`).bind(
      c.get("node"),crypto.randomUUID(),initialImportKey,initialImportKey,initialImportKey,
    ).first();
    if(!row) return c.body(null,204);
    const base_inventory=row.base_ref ? await c.env.DB.prepare(
      "SELECT lease_id,release_sha256 FROM dataset_inventories WHERE data_ref=?"
    ).bind(row.base_ref).first() : null;
    return c.json({...row,base_inventory});
  });
  const attempt=base+"/leases/:lease";
  app.post(attempt+"/renew",async c=>{
    const result=await c.env.DB.prepare("UPDATE dataset_refreshes SET lease_expires=unixepoch()+120 WHERE "+current)
      .bind(...leaseArgs(c)).run();
    if(!result.meta.changes) throw state();
    return c.body(null,204);
  });
  app.post(attempt+"/progress",async c=>{
    const schema=z.object({phase:z.enum(phaseNames),status:z.enum(["running","succeeded"]),
      observation_through_session:z.string().date(),counts:z.record(z.string().regex(/^[a-z_]{1,64}$/),z.number().int().nonnegative()).optional()}).strict();
    const result=schema.safeParse(await c.req.json().catch(()=>null));
    if(!result.success || Object.keys(result.data.counts ?? {}).length>32) throw new ResearchError("INVALID_INPUT","Invalid dataset progress");
    const progress=result.data;
    const updated=await c.env.DB.prepare(`UPDATE dataset_refreshes SET phase=?,stages_json=json_set(stages_json,?,json(?)),updated_at=${now}
      WHERE ${current}`).bind(progress.phase,"$."+progress.phase,JSON.stringify(progress),...leaseArgs(c)).run();
    if(!updated.meta.changes) throw state();
    return c.body(null,204);
  });
  app.post(attempt+"/publish",publish);
  app.post(attempt+"/fail",async c=>{
    const result=await c.env.DB.prepare(`UPDATE dataset_refreshes SET status='failed',failure_code='DATA_REFRESH_FAILED',updated_at=${now}
      WHERE ${current}`).bind(...leaseArgs(c)).run();
    if(!result.meta.changes) throw state();
    return c.body(null,204);
  });
}
