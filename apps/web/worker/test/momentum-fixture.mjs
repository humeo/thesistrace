import { readFile } from "node:fs/promises";

// The published fixture has exactly the summary and daily tables advertised in its manifest.
export async function loadMomentumReport() {
  const schemaUrl = new URL("../../../core/src/thesistrace/research-api.schema.json", import.meta.url);
  const schema = JSON.parse(await readFile(schemaUrl, "utf8"));
  const examples = schema["x-tools"].read_result["x-examples"].map(example => example.result);
  const original = examples.find(result => result.view === "manifest" && result.result_ref === "R1");
  const daily = examples.find(result => result.result_ref === "R1" && result.table === "factor_daily_stats");
  const tables = original.tables.filter(table => ["factor_summary", daily.table].includes(table.name));
  const manifest = { ...original, tables, metrics: original.metrics.filter(metric => metric.key.id === "mean_daily_rank_ic") };
  const summaryTable = tables.find(table => table.name === "factor_summary");
  const observations = daily.rows.map(row => row.values.rank_ic).filter(Number.isFinite);
  const value = observations.reduce((total, observation) => total + observation, 0) / observations.length;
  const summary = { ...daily, table: summaryTable.name, columns: summaryTable.columns,
    rows: [{ values: { metric_id: "mean_daily_rank_ic", metric_version: "1", horizon_sessions: 5,
      period_from: daily.coverage.window.from, period_to: daily.coverage.window.to, value,
      unit: "ratio", valid_sessions: observations.length, reason: null } }] };
  return { manifest, daily, summary };
}

export async function publishMomentumFixture(env, researcherId, report) {
  const { manifest, daily, summary } = report;
  const files = {};
  for (const page of [summary, daily]) {
    const key = "qualification/" + manifest.result_ref + "/" + page.table;
    await env.REPORTS.put(key, JSON.stringify(page));
    files[page.table] = key;
  }
  const manifestKey = "qualification/" + manifest.result_ref + "/manifest";
  await env.REPORTS.put(manifestKey, JSON.stringify({ manifest, table_files: files }));
  await env.DB.prepare("INSERT INTO published_results VALUES (?,?,?,?,?,?,?)")
    .bind(manifest.result_ref, researcherId, "experiment", manifest.owner.experiment_id, "20 日动量",
      manifest.published_at, manifestKey).run();
}
