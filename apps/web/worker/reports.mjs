import {visibleOwner,requireVerifiedReport} from "./recovery-visibility.mjs";
import { ResearchError } from "./errors.mjs";
import {collectionPage} from "./collection-page.mjs";
import {tableQuery} from "./report-query.mjs";
import {matchingRows} from "./report-parts.mjs";

export async function reportReferences(env,actor,cursor) {
  const page=await collectionPage(env,actor.subject,"workspace-report-versions",{},cursor,3600);
  const version=page.position?.version??String(await env.DB.prepare("SELECT COALESCE(MAX(rowid),0) AS seq FROM published_results").first("seq"));
  const after=page.position?.after;
  const statement=`SELECT r.owner_id AS experiment_id,COALESCE(e.name,r.name) AS name,r.result_ref,r.published_sort_time FROM published_results r
    JOIN researchers u ON u.id=r.researcher_id LEFT JOIN experiments e ON e.researcher_id=r.researcher_id AND e.experiment_id=r.owner_id
    WHERE u.workos_subject=? AND r.owner_kind='experiment' AND e.deleted_at IS NULL AND ${visibleOwner} AND r.rowid<=?
    ${after?"AND (r.published_sort_time<? OR (r.published_sort_time=? AND r.result_ref>?))":""}
    ORDER BY r.published_sort_time DESC,r.result_ref ASC LIMIT 21`;
  const {results}=await env.DB.prepare(statement).bind(actor.subject,Number(version),...(after?[after[0],after[0],after[1]]:[])).all();
  return page.render(results.map(({published_sort_time,...item})=>({key:[published_sort_time,item.result_ref],item})),20,version,
    (items,next_cursor)=>({items,next_cursor}));
}

export async function bootstrap(env, subject) {
  const db = env.DB;
  const statements = [
    db.prepare("INSERT INTO researchers (id, workos_subject) VALUES (?, ?) ON CONFLICT(workos_subject) DO NOTHING")
      .bind(crypto.randomUUID(), subject),
    ...[["folder_default", "Default", "default"], ["folder_batch_research", "Batch Research", "batch_system"]]
      .map(([id, name, kind]) => db.prepare(
        "INSERT INTO research_folders (researcher_id,id,name,kind) SELECT id,?,?,? FROM researchers WHERE workos_subject=? ON CONFLICT(researcher_id,id) DO NOTHING"
      ).bind(id, name, kind, subject)),
    db.prepare("SELECT id FROM researchers WHERE workos_subject=?").bind(subject),
  ];
  const results = await db.batch(statements);
  return {
    researcher_id: results.at(-1).results[0].id,
    system_folders: { default: "folder_default", batch_research: "folder_batch_research" },
  };
}

export async function purgeExpiredSamples(env) {
  const due=await env.DB.prepare(`SELECT evidence_ref,object_key FROM report_evidence
    WHERE table_name IN ('factor_samples','execution_events')
    AND expires_at<=strftime('%Y-%m-%dT%H:%M:%fZ','now') AND purged_at IS NULL ORDER BY expires_at LIMIT 20`).all();
  for(const row of due.results){
    await env.REPORTS.delete([row.object_key,row.object_key+".index.jsonl"]);
    await env.DB.prepare("UPDATE report_evidence SET purged_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE evidence_ref=? AND purged_at IS NULL")
      .bind(row.evidence_ref).run();
  }
}

async function readObject(bucket, key) {
  const object = await bucket.get(key);
  if (!object) throw new ResearchError("TEMPORARILY_UNAVAILABLE", "Published report file is unavailable");
  return object.json();
}

export async function readResult(env, actor, query) {
  const evidence=Object.hasOwn(query,"evidence_ref");
  const record = await env.DB.prepare(
    "SELECT r.* FROM published_results r JOIN researchers u ON u.id=r.researcher_id " +
    (evidence?"JOIN report_evidence ev ON ev.result_ref=r.result_ref ":"")+
    "WHERE u.workos_subject=? AND "+(evidence?"ev.evidence_ref":"r.result_ref")+"=? AND (r.owner_kind<>'experiment' OR NOT EXISTS "+
    "(SELECT 1 FROM experiments e WHERE e.experiment_id=r.owner_id AND e.researcher_id=r.researcher_id AND e.deleted_at IS NOT NULL)) "+
    "AND NOT EXISTS (SELECT 1 FROM forward_tests f WHERE r.owner_kind='forward_test' AND f.id=r.owner_id AND f.deleted_at IS NOT NULL) "+
    "AND "+visibleOwner
  ).bind(actor.subject,evidence?query.evidence_ref:query.result_ref).first();
  if (!record) throw new ResearchError("NOT_FOUND", "Published report was not found");
  const scope = record.owner_kind === "experiment" ? "research:read" : "tracking:read";
  if (!actor.owner && !actor.scopes.has(scope)) throw new ResearchError("FORBIDDEN", "Operation requires " + scope);
  await requireVerifiedReport(env.DB,record.result_ref);
  const { manifest, table_files,files } = await readObject(env.REPORTS, record.manifest_key);
  const ownerKey = record.owner_kind === "experiment" ? "experiment_id" : "forward_test_id";
  if (manifest.result_ref !== record.result_ref || manifest.owner.kind !== record.owner_kind ||
      manifest.owner[ownerKey] !== record.owner_id) {
    throw new ResearchError("TEMPORARILY_UNAVAILABLE", "Published report identity does not match its index");
  }
  manifest.published_at=record.published_at;
  const declaredEvidence=manifest.tables.filter(t=>t.kind==="evidence");
  if(declaredEvidence.length){
    const {results}=await env.DB.prepare("SELECT * FROM report_evidence WHERE result_ref=?").bind(record.result_ref).all();
    if(results.length!==declaredEvidence.length)throw new ResearchError("TEMPORARILY_UNAVAILABLE","Report evidence index is incomplete");
    for(const entry of results){
      const declared=declaredEvidence.find(t=>t.name===entry.table_name && t.evidence_ref===entry.evidence_ref);
      if(!declared || entry.object_key!==(table_files[entry.table_name]??null))throw new ResearchError("TEMPORARILY_UNAVAILABLE","Evidence identity does not match its report");
      declared.expires_at=entry.expires_at;
      declared.availability=entry.purged_at || (entry.expires_at && Date.now()>=Date.parse(entry.expires_at))?"expired":entry.availability;
    }
  }
  if(!evidence && !query.table)return manifest;
  const table=evidence?manifest.tables.find(t=>t.kind==="evidence" && t.evidence_ref===query.evidence_ref):
    manifest.tables.find(t=>t.name===query.table && t.kind==="result");
  if(evidence && !table)throw new ResearchError("NOT_FOUND","Evidence was not found");
  if (!table) throw new ResearchError("INVALID_INPUT", "Unknown result table", "/table");
  const selection=tableQuery(table,query);
  const render=(rows,next_cursor)=>({result_ref:record.result_ref,table:table.name,columns:selection.columns,
    coverage:manifest.coverage,rows,next_cursor,...(evidence?{availability:table.availability,evidence_ref:table.evidence_ref}:{view:"rows"})});
  const paging=await collectionPage(env,actor.subject,evidence?"evidence":"result-table",
    {ref:record.result_ref,table:table.name,select:selection.selected,where:query.where??{}},query.cursor);
  if(evidence && table.availability!=="available")return render([],null);
  const limit=query.limit??20;
  if(record.owner_kind==="forward_test" && ["portfolio_daily_account","input_versions"].includes(table.name)){
    const pairs=[];
    const filter=query.where?.session;
    const exact=typeof filter==="string"?[filter]:filter?.in;
    const ordered=exact?.toSorted(),lo=ordered?.[0]??filter?.gte??null,hi=ordered?.at(-1)??filter?.lte??null;
    let seq=paging.position?.after[0]??0,ordinal=paging.position?.after[1];
    while(pairs.length<=limit){
      const {results}=await env.DB.prepare(`SELECT p.seq,r.manifest_key,p.result_ref FROM tracking_report_segments p JOIN published_results r USING(result_ref)
        JOIN tracking_report_segments last ON p.series=last.series AND p.seq<=last.seq
        WHERE last.result_ref=? AND p.seq>=? AND (p.through_session IS NULL OR ? IS NULL OR p.through_session>=?)
        AND (p.from_session IS NULL OR ? IS NULL OR p.from_session<=?)
        AND (p.from_session IS NULL OR ? IS NULL OR EXISTS (SELECT 1 FROM json_each(?) WHERE value BETWEEN p.from_session AND p.through_session))
        ORDER BY p.seq LIMIT 16`)
        .bind(record.result_ref,seq,lo,lo,hi,hi,exact?JSON.stringify(exact):null,exact?JSON.stringify(exact):null).all();
      for(const part of results){
        const output=await readObject(env.REPORTS,part.manifest_key);
        const rows=await matchingRows(env.REPORTS,{key:output.table_files[table.name],file:output.files[table.name],ref:part.result_ref,table:table.name},
          selection,ordinal===undefined?undefined:[ordinal],limit-pairs.length);
        for(const row of rows)pairs.push({key:[part.seq,...row.key],item:row.item});
        ordinal=undefined;seq=part.seq+1;
        if(pairs.length>limit)break;
      }
      if(results.length<16)break;
    }
    return paging.render(pairs,limit,record.result_ref,render);
  }
  const fixedExecution=evidence && table.name==="execution_events" && record.owner_kind==="experiment";
  let pairs;
  try{
    pairs=await matchingRows(env.REPORTS,{key:table_files[table.name],file:files?.[table.name],ref:record.result_ref,table:table.name},
      selection,paging.position?.after,limit);
  }catch(error){
    if(!fixedExecution || Date.now()<Date.parse(table.expires_at))throw error;
  }
  if(fixedExecution && (!pairs || Date.now()>=Date.parse(table.expires_at))){
    table.availability="expired";
    return render([],null);
  }
  const page=await paging.render(pairs,limit,record.result_ref,render);
  if(evidence && table.name==="execution_events" && record.owner_kind==="forward_test" && table.expires_at){
    const renewed=await env.DB.prepare(`UPDATE report_evidence SET expires_at=strftime('%Y-%m-%dT%H:%M:%fZ','now','+7 days')
      WHERE evidence_ref=? AND availability='available' AND purged_at IS NULL AND expires_at>strftime('%Y-%m-%dT%H:%M:%fZ','now')`).bind(table.evidence_ref).run();
    if(!renewed.meta.changes){table.availability="expired";return render([],null);}
  }
  return page;
}
