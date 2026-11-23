import schema from "../../../core/src/thesistrace/research-api.schema.json" with { type: "json" };

export async function publishRunFixture(env) {
  const input = structuredClone(schema["x-tools"].run_experiment["x-examples"][0].arguments);
  input.plan.task.signal.universe_ref = "top300";
  const sessions = Array.from({length: 55}, (_, i) => new Date(Date.UTC(2025,7,i+1)))
    .filter(d => d.getUTCDay() > 0 && d.getUTCDay() < 6).map(d => d.toISOString().slice(0,10));
  const manifest = { data_ref: input.run.data_ref, catalog_ref: input.plan.catalog_ref, research_sessions: sessions,
    universes: ["top300"], fields: { close: "equity.eod_price" }, family_coverage: { "equity.eod_price": { start: sessions[0], end: sessions.at(-1) } },
    operators: { rank: { parameters: ["numeric_series"], result: "numeric_series", lookback: "identity", base_work: 1, window_work: 0 },
      pct_change: { parameters: ["temporal_series","window"], result: "same_as_first", lookback: "historical", base_work: 1, window_work: 0 } },
    metrics: ["mean_daily_rank_ic", "quintile_returns"], limits: { nodes: 256, depth: 32, lookback: 252, work: 4096, common_work: 5 } };
  const key = "data/D1/admission.json";
  await env.REPORTS.put(key, JSON.stringify(manifest));
  await env.DB.prepare("INSERT INTO data_versions(data_ref,catalog_ref,manifest_key,published_at) VALUES (?,?,?,?)")
    .bind(manifest.data_ref,manifest.catalog_ref,key,new Date().toISOString()).run();
  return {input,manifest,key};
}
