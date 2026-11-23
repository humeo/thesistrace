import { readFile } from "node:fs/promises";

// The published fixture has exactly the summary and daily tables advertised in its manifest.
export async function loadMomentumReport() {
  const schemaUrl = new URL("../../../core/src/thesistrace/research-api.schema.json", import.meta.url);
  const schema = JSON.parse(await readFile(schemaUrl, "utf8"));
  const examples = schema["x-tools"].read_result["x-examples"].map(example => example.result);
  const original = examples.find(result => result.view === "manifest" && result.result_ref === "R1");
  const dailyExample = examples.find(result => result.result_ref === "R1" && result.table === "factor_daily_stats");
  const tables = original.tables.filter(table => ["factor_summary", dailyExample.table].includes(table.name));
  const coverage = { ...original.coverage, valid_sessions: 1 };
  const manifest = { ...original, tables, coverage, metrics: original.metrics.filter(metric => metric.key.id === "mean_daily_rank_ic") };
  // Full rows of the seven-session, thirty-stock case in test_momentum_research.py.
  // The API example above only selects three columns and shows the first two sessions.
  const dates = ["2025-09-01", "2025-09-02", "2025-09-03", "2025-09-04", "2025-09-05", "2025-09-08", "2025-09-09"];
  const daily = { ...dailyExample, coverage, columns: tables.find(table => table.name === dailyExample.table).columns,
    rows: dates.map((session, index) => ({ values: {
      session, horizon_sessions: 5, eligible: 30, scored: 30, labeled: index === 0 ? 30 : 0,
      paired: index === 0 ? 30 : 0, rank_ic: index === 0 ? dailyExample.rows[0].values.rank_ic : null,
      reason: index === 0 ? null : "sample_insufficient",
    } })) };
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
  const files = {},table_files={};
  for (const page of [summary, daily]) {
    const key = "qualification/" + manifest.result_ref + "/" + page.table;
    const stored=await env.REPORTS.put(key, JSON.stringify(page));
    table_files[page.table] = key;
    files[page.table]={bytes:stored.size,etag:stored.etag};
  }
  const manifestKey = "qualification/" + manifest.result_ref + "/manifest";
  await env.REPORTS.put(manifestKey, JSON.stringify({ manifest, table_files, files }));
  await env.DB.prepare("INSERT INTO published_results VALUES (?,?,?,?,?,?,?)")
    .bind(manifest.result_ref, researcherId, "experiment", manifest.owner.experiment_id, "20 日动量",
      manifest.published_at, manifestKey).run();
}
