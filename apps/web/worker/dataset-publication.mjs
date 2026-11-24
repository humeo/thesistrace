import {z} from "zod";
import {ResearchError} from "./errors.mjs";
import {contentHash} from "./experiment-intent.mjs";
import {sha256} from "./sha256.mjs";
import {dailyChildren,datasetKey,manifestChildren,permittedMember} from "./dataset-inventory.mjs";
import {createHash} from "node:crypto";
import {MiB,streamManifest} from "./large-manifest.mjs";
import {validBenchmark} from "./benchmark-contract.mjs";
import {datasetRequestKey} from "./operator-data.mjs";

const digest=z.string().regex(/^[0-9a-f]{64}$/);
const identifier=z.string().regex(/^[A-Za-z0-9._~-]{1,128}$/);
const release=z.object({
  data_ref:identifier,catalog_ref:identifier,generation_sha256:digest,benchmark_sha256:digest,
  admission_sha256:digest,catalog_sha256:digest,forward_coverage_sha256:digest,pages:z.array(digest).min(1).max(16384),
}).strict();
const page=z.array(z.object({key:z.string().max(260),sha256:digest,bytes:z.number().int().positive()}).strict()).min(1).max(32);
const current="lease_id=? AND lease_node=? AND status='running' AND lease_expires>unixepoch()";
const head="(SELECT data_ref FROM data_versions ORDER BY published_at DESC,data_ref DESC LIMIT 1)";
const now="strftime('%Y-%m-%dT%H:%M:%fZ','now')";
const publicationTime=`(SELECT CASE WHEN MAX(published_at)>=${now} THEN strftime('%Y-%m-%dT%H:%M:%fZ',MAX(published_at),'+0.001 seconds')
  ELSE ${now} END FROM data_versions)`;
const state=()=>new ResearchError("STATE_CONFLICT","This data publication is no longer current");
const incomplete=()=>new ResearchError("TEMPORARILY_UNAVAILABLE","Dataset publication files are missing or inconsistent");
const leaseArgs=c=>[c.req.param("lease"),c.get("node")];
const keyFor=(prefix,hash)=>prefix+"/sha256/"+hash.slice(0,2)+"/"+hash;

async function hashedJson(bucket,key,hash,maxBytes) {
  return decodeHashed(await bucket.get(key),hash,maxBytes);
}

async function decodeHashed(object,hash,maxBytes) {
  if(!object || object.size>maxBytes) throw incomplete();
  const bytes=await object.arrayBuffer();
  const result=await sha256(bytes);
  if(result!==hash) throw incomplete();
  try {return JSON.parse(new TextDecoder().decode(bytes));} catch {throw incomplete();}
}

async function verifyFamily(bucket,family) {
  const indicator=family.family_id==="equity.financial_indicator";
  const key=datasetKey("manifests",family.manifest_sha256);
  const object=await bucket.get(key);
  if(!object || object.size!==family.manifest_byte_count)throw incomplete();
  if(indicator){
    let header;
    try{header=await streamManifest(object,family.manifest_sha256);}catch{throw incomplete();}
    if(header.family_id!==family.family_id || header.schema_contract!==family.schema_contract ||
      !Number.isInteger(header.partitions) || !Number.isInteger(header.collection_evidence_sha256s))throw incomplete();
  }else{
    const doc=await decodeHashed(object,family.manifest_sha256,MiB);
    if(doc.family_id!==family.family_id || doc.schema_contract!==family.schema_contract || doc.version!==1 ||
      !Array.isArray(doc.tables) || doc.tables.length===0 ||
      doc.format!==(doc.family_id==="equity.financial_pit" ? "thesistrace-financial-family-candidate":"thesistrace-dataset-family"))throw incomplete();
  }
}

function validated(schema,input) {
  const result=schema.safeParse(input);
  if(!result.success) throw incomplete();
  return result.data;
}

async function publication(c,sha) {
  const prefix="data-refresh/"+c.req.param("lease")+"/";
  const bucket=c.env.REPORTS;
  const metadata=validated(release,await hashedJson(bucket,prefix+"release.json",sha,2*1024*1024));
  return {metadata,prefix,bucket};
}

async function verifyPage(c) {
  const body=await c.req.json().catch(()=>null);
  const input=z.object({index:z.number().int().nonnegative(),release_sha256:digest}).strict().safeParse(body);
  if(!input.success) throw new ResearchError("INVALID_INPUT","Expected a publication page and release checksum");
  const {release_sha256:sha,index}=input.data;
  const db=c.env.DB;
  const row=await db.prepare("SELECT release_sha256,verified_pages FROM dataset_refreshes WHERE "+current).bind(...leaseArgs(c)).first();
  if(!row || (row.release_sha256 && row.release_sha256!==sha) || index>row.verified_pages) throw state();
  if(index<row.verified_pages) return c.json({verified_pages:row.verified_pages});
  const {metadata,prefix,bucket}=await publication(c,sha);
  const pageHash=metadata.pages[index];
  if(!pageHash) throw state();
  const members=validated(page,await hashedJson(bucket,prefix+"pages/"+pageHash+".json",pageHash,32*1024));
  const required=new Set();
  const present=[];
  const [lease,node]=leaseArgs(c);
  async function verifyLarge(object,member){
    if(object.size>64*MiB)throw incomplete();
    const hash=createHash("sha256");
    for await(const chunk of object.body)hash.update(chunk);
    if(hash.digest("hex")!==member.sha256)throw incomplete();
    // Bind early streaming writes to the exact release and immutable R2 bytes.
    const pin=await db.prepare("UPDATE dataset_refreshes SET release_sha256=? WHERE "+current+
      " AND verified_pages=? AND (release_sha256 IS NULL OR release_sha256=?)").bind(sha,lease,node,index,sha).run();
    if(!pin.meta.changes)throw state();
    const source=await bucket.get(member.key,{onlyIf:{etagMatches:object.etag}});
    try {
      await streamManifest(source,member.sha256,async keys=>{
        await db.prepare(`INSERT INTO dataset_inventory_members(lease_id,object_key,present)
          SELECT ?,value,0 FROM json_each(?) WHERE EXISTS(SELECT 1 FROM dataset_refreshes WHERE ${current}
            AND release_sha256=? AND verified_pages=?) ON CONFLICT(lease_id,object_key) DO NOTHING`)
          .bind(lease,JSON.stringify(keys),lease,node,sha,index).run();
      });
    }catch{throw incomplete();}
  }
  for(const member of members) {
    if(!permittedMember(member)) throw incomplete();
    const isManifest=member.key.startsWith("data/manifests/");
    const isEvidence=member.key.includes("/market-source-receipts/") && member.key.includes("/evidence/sha256/");
    const object=await (isManifest || isEvidence ? bucket.get(member.key) : bucket.head(member.key));
    if(!object || object.size!==member.bytes || object.customMetadata?.sha256!==member.sha256) throw incomplete();
    present.push(member.key);
    if(isManifest || isEvidence) {
      if(isManifest && object.size>MiB){await verifyLarge(object,member);continue;}
      const bytes=await object.arrayBuffer();
      if(await sha256(bytes)!==member.sha256) throw incomplete();
      try {
        const document=JSON.parse(new TextDecoder().decode(bytes));
        for(const child of (isManifest ? manifestChildren(document) : dailyChildren(document))) required.add(child);
      } catch {throw incomplete();}
    }
  }
  const changes=[db.prepare(`UPDATE dataset_refreshes SET release_sha256=?,verified_pages=verified_pages+1,updated_at=${now}
    WHERE ${current} AND verified_pages=? AND (release_sha256 IS NULL OR release_sha256=?) RETURNING verified_pages`)
    .bind(sha,...leaseArgs(c),index,sha)];
  const record=(keys,flag)=>{
    for(let start=0;start<keys.length;start+=256) {
      changes.push(db.prepare(`INSERT INTO dataset_inventory_members(lease_id,object_key,present)
        SELECT ?,value,? FROM json_each(?) WHERE EXISTS(SELECT 1 FROM dataset_refreshes WHERE ${current}
          AND release_sha256=? AND verified_pages>=?)
        ON CONFLICT(lease_id,object_key) DO UPDATE SET present=MAX(present,excluded.present)`)
        .bind(lease,flag,JSON.stringify(keys.slice(start,start+256)),lease,node,sha,index+1));
    }
  };
  record([...required],0);
  record(present,1);
  const [result]=await db.batch(changes);
  const saved=result.results[0];
  if(!saved) throw state();
  return c.json(saved);
}

async function publish(c) {
  const db=c.env.DB;
  const [lease,node]=leaseArgs(c);
  const prior=()=>db.prepare("SELECT published_ref AS data_ref,outcome FROM dataset_refreshes WHERE lease_id=? AND lease_node=? AND status='succeeded'")
    .bind(lease,node).first();
  const row=await db.prepare("SELECT base_ref,release_sha256,verified_pages,stages_json FROM dataset_refreshes WHERE "+current).bind(lease,node).first();
  if(!row){const receipt=await prior();if(receipt) return c.json(receipt);throw state();}
  if(!row.release_sha256) throw incomplete();
  const stages=JSON.parse(row.stages_json);
  if(["market","benchmark","financial","industry"].some(name=>stages[name]?.status!=="succeeded")) throw incomplete();
  const {metadata,bucket}=await publication(c,row.release_sha256);
  if(row.verified_pages!==metadata.pages.length) throw incomplete();
  const ref=metadata.data_ref;
  const manifestKey="data/versions/"+ref+".json";
  const admission=await hashedJson(bucket,manifestKey,metadata.admission_sha256,4*1024*1024);
  const catalog=await hashedJson(bucket,"data/catalogs/"+metadata.catalog_ref+".json",metadata.catalog_sha256,8*1024*1024);
  if(admission.data_ref!==ref || admission.catalog_ref!==metadata.catalog_ref || catalog.catalog_ref!==metadata.catalog_ref ||
    !catalog.entries?.length || admission.generation_sha256!==metadata.generation_sha256 ||
    (admission.benchmark_sha256 ?? null)!==metadata.benchmark_sha256 || !admission.research_sessions?.length ||
    !admission.data_coverage?.published_through || !admission.field_coverage) throw incomplete();
  const coverage=await hashedJson(bucket,"data/forward-coverage/"+metadata.generation_sha256+".json",metadata.forward_coverage_sha256,4*MiB);
  if(coverage.generation_sha256!==metadata.generation_sha256 || !Array.isArray(coverage.missing_sessions) ||
     !admission.universes?.every(u=>Array.isArray(coverage.missing_universe_sessions?.[u])))throw incomplete();
  const missing=await db.prepare("SELECT 1 FROM dataset_inventory_members WHERE lease_id=? AND present=0 LIMIT 1").bind(lease).first();
  const anchors=await db.prepare("SELECT count(*) AS n FROM dataset_inventory_members WHERE lease_id=? AND present=1 AND object_key IN (?,?)")
    .bind(lease,datasetKey("manifests",metadata.generation_sha256),"data/benchmarks/"+metadata.benchmark_sha256+".json").first("n");
  if(missing || anchors!==2) throw incomplete();
  const rootKey=keyFor("data/manifests",metadata.generation_sha256)+".json";
  const generation=await hashedJson(bucket,rootKey,metadata.generation_sha256,4*1024*1024);
  const through=admission.data_coverage.published_through;
  const requiredFamilies=["market.research_calendar","market.instrument_identity","equity.eod_price","equity.adjustment_factor",
    "equity.trading_state","equity.price_limit","equity.base_pool","equity.liquidity_universe","data.field_catalog",
    "equity.financial_pit","equity.financial_indicator","equity.industry_membership"];
  const identity={};
  for(const field of ["schema_contract","data_through_session","research_sessions","field_availability","families","financial_research_readiness"]){
    if(!Object.hasOwn(generation,field))throw incomplete();
    identity[field]=generation[field];
  }
  if(generation.format!=="thesistrace-family-generation" || generation.version!==1 || generation.schema_contract!=="canonical-research" ||
    await contentHash(identity)!==generation.data_identity || generation.data_through_session!==through ||
    JSON.stringify(generation.research_sessions)!==JSON.stringify(admission.research_sessions) ||
    ["market","benchmark","financial","industry"].some(name=>stages[name].observation_through_session!==through) ||
    !Array.isArray(generation.families) || generation.families.length>32) throw incomplete();
  const families=new Set(generation.families.map(family=>family.family_id));
  if(families.size!==generation.families.length || requiredFamilies.some(name=>!families.has(name)))throw incomplete();
  for(const family of generation.families)await verifyFamily(bucket,family);
  const industryKey=datasetKey("industry/raw",generation.industry_publication_coordinate);
  if(!await db.prepare("SELECT 1 FROM dataset_inventory_members WHERE lease_id=? AND object_key=? AND present=1")
    .bind(lease,industryKey).first())throw incomplete();
  const benchmark=await hashedJson(bucket,"data/benchmarks/"+metadata.benchmark_sha256+".json",metadata.benchmark_sha256,8*1024*1024);
  if(!validBenchmark(benchmark,through,admission.research_sessions))throw incomplete();
  // The guarded insertion and its receipt commit in one D1 transaction. A different head or an expired lease admits nothing.
  const [,updated]=await db.batch([
    db.prepare(`INSERT INTO data_versions(data_ref,catalog_ref,manifest_key,published_at)
      SELECT ?,?,?,${publicationTime} FROM dataset_refreshes WHERE ${current} AND base_ref IS ${head}
      ON CONFLICT(data_ref) DO NOTHING`).bind(ref,metadata.catalog_ref,manifestKey,lease,node),
    db.prepare(`UPDATE dataset_refreshes SET status='succeeded',published_ref=?,outcome=CASE WHEN base_ref=? THEN 'no_change' ELSE 'published' END,
      phase='publication',updated_at=${now} WHERE lease_id=? AND lease_node=? AND status='running' AND
      ((changes()=1) OR (lease_expires>unixepoch() AND base_ref=? AND base_ref IS ${head}))`)
      .bind(ref,ref,lease,node,ref),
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
      base_ref=${head},lease_node=?,lease_id=?,lease_expires=unixepoch()+120,release_sha256=NULL,verified_pages=0,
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
    const schema=z.object({phase:z.enum(["market","benchmark","financial","industry"]),status:z.enum(["running","succeeded"]),
      observation_through_session:z.string().date(),counts:z.record(z.string().regex(/^[a-z_]{1,64}$/),z.number().int().nonnegative()).optional()}).strict();
    const result=schema.safeParse(await c.req.json().catch(()=>null));
    if(!result.success || Object.keys(result.data.counts ?? {}).length>32) throw new ResearchError("INVALID_INPUT","Invalid dataset progress");
    const progress=result.data;
    const updated=await c.env.DB.prepare(`UPDATE dataset_refreshes SET phase=?,stages_json=json_set(stages_json,?,json(?)),updated_at=${now}
      WHERE ${current}`).bind(progress.phase,"$."+progress.phase,JSON.stringify(progress),...leaseArgs(c)).run();
    if(!updated.meta.changes) throw state();
    return c.body(null,204);
  });
  app.post(attempt+"/verify-page",verifyPage);
  app.post(attempt+"/publish",publish);
  app.post(attempt+"/fail",async c=>{
    const result=await c.env.DB.prepare(`UPDATE dataset_refreshes SET status='failed',failure_code='DATA_REFRESH_FAILED',updated_at=${now}
      WHERE ${current}`).bind(...leaseArgs(c)).run();
    if(!result.meta.changes) throw state();
    return c.body(null,204);
  });
}
