import { ResearchError } from "./errors.mjs";
import {collectionPage} from "./collection-page.mjs";
import {tableQuery} from "./report-query.mjs";

export async function reportReferences(env,actor,cursor) {
  const page=await collectionPage(env,actor.subject,"workspace-report-versions",{},cursor,3600);
  const version=page.position?.version??String(await env.DB.prepare("SELECT COALESCE(MAX(rowid),0) AS seq FROM published_results").first("seq"));
  const after=page.position?.after;
  const statement=`SELECT r.owner_id AS experiment_id,COALESCE(e.name,r.name) AS name,r.result_ref,r.published_sort_time FROM published_results r
    JOIN researchers u ON u.id=r.researcher_id LEFT JOIN experiments e ON e.researcher_id=r.researcher_id AND e.experiment_id=r.owner_id
    WHERE u.workos_subject=? AND r.owner_kind='experiment' AND e.deleted_at IS NULL AND r.rowid<=?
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

async function readObject(bucket, key) {
  const object = await bucket.get(key);
  if (!object) throw new ResearchError("TEMPORARILY_UNAVAILABLE", "Published report file is unavailable");
  return object.json();
}

export async function readResult(env, actor, query) {
  const record = await env.DB.prepare(
    "SELECT r.* FROM published_results r JOIN researchers u ON u.id=r.researcher_id " +
    "WHERE u.workos_subject=? AND r.result_ref=? AND (r.owner_kind<>'experiment' OR NOT EXISTS "+
    "(SELECT 1 FROM experiments e WHERE e.experiment_id=r.owner_id AND e.researcher_id=r.researcher_id AND e.deleted_at IS NOT NULL))"
  ).bind(actor.subject, query.result_ref).first();
  if (!record) throw new ResearchError("NOT_FOUND", "Published report was not found");
  const scope = record.owner_kind === "experiment" ? "research:read" : "tracking:read";
  if (!actor.owner && !actor.scopes.has(scope)) throw new ResearchError("FORBIDDEN", "Operation requires " + scope);
  const { manifest, table_files } = await readObject(env.REPORTS, record.manifest_key);
  const ownerKey = record.owner_kind === "experiment" ? "experiment_id" : "forward_test_id";
  if (manifest.result_ref !== record.result_ref || manifest.owner.kind !== record.owner_kind ||
      manifest.owner[ownerKey] !== record.owner_id) {
    throw new ResearchError("TEMPORARILY_UNAVAILABLE", "Published report identity does not match its index");
  }
  if (!query.table) return manifest;
  const table = manifest.tables.find(t => t.name === query.table && t.kind === "result");
  if (!table) throw new ResearchError("INVALID_INPUT", "Unknown result table", "/table");
  const selection=tableQuery(table,query);
  const paging=await collectionPage(env,actor.subject,"result-table",
    {ref:record.result_ref,table:table.name,select:selection.selected,where:query.where??{}},query.cursor);
  const page = await readObject(env.REPORTS, table_files[table.name]);
  if (page.result_ref !== record.result_ref || page.table !== table.name) {
    throw new ResearchError("TEMPORARILY_UNAVAILABLE", "Result table identity does not match its index");
  }
  const pairs=[],limit=query.limit??20;
  for(let i=(paging.position?.after[0]??-1)+1;i<page.rows.length && pairs.length<=limit;i++){
    const row=page.rows[i];
    if(selection.matches(row.values))pairs.push({key:[i],item:selection.project(row)});
  }
  return paging.render(pairs,limit,record.result_ref,(rows,next_cursor)=>({view:"rows",result_ref:record.result_ref,
    table:table.name,columns:selection.columns,coverage:manifest.coverage,rows,next_cursor}));
}
