import { ResearchError } from "./errors.mjs";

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

export function publishedExperiments(env, actor) {
  return env.DB.prepare(
    "SELECT r.owner_id AS experiment_id, r.name, r.result_ref FROM published_results r " +
    "JOIN researchers u ON r.researcher_id=u.id WHERE u.workos_subject=? AND r.owner_kind='experiment' " +
    "ORDER BY r.published_at DESC, r.result_ref LIMIT 20"
  ).bind(actor.subject).all();
}

async function readObject(bucket, key) {
  const object = await bucket.get(key);
  if (!object) throw new ResearchError("TEMPORARILY_UNAVAILABLE", "Published report file is unavailable");
  return object.json();
}

export async function readResult(env, actor, query) {
  const record = await env.DB.prepare(
    "SELECT r.* FROM published_results r JOIN researchers u ON u.id=r.researcher_id " +
    "WHERE u.workos_subject=? AND r.result_ref=?"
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
  const selected = query.select ?? table.default_select;
  const columns = selected.map((name, index) => {
    const col = table.columns.find(c => c.name === name);
    if (!col) throw new ResearchError("INVALID_INPUT", "Unknown column", "/select/" + index);
    return col;
  });
  const page = await readObject(env.REPORTS, table_files[table.name]);
  if (page.result_ref !== record.result_ref || page.table !== table.name) {
    throw new ResearchError("TEMPORARILY_UNAVAILABLE", "Result table identity does not match its index");
  }
  if (page.next_cursor || page.rows.length > (query.limit ?? 20)) {
    throw new ResearchError("TEMPORARILY_UNAVAILABLE", "A paginated result index is required for this table");
  }
  const rows = page.rows.map(row => {
    const values = {};
    for (const name of selected) {
      if (!Object.hasOwn(row.values, name)) throw new ResearchError("TEMPORARILY_UNAVAILABLE", "A published column is missing");
      values[name] = row.values[name];
    }
    return { ...row, values };
  });
  return { view: "rows", result_ref: record.result_ref, table: table.name, columns,
    coverage: manifest.coverage, rows, next_cursor: null };
}
