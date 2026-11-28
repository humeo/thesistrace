import schema from "../../../core/src/thesistrace/research-api.schema.json" with { type: "json" };
import {registerFixtureRelease} from "./dataset-fixture-binding.mjs";

export async function publishRunFixture(env) {
  const input = structuredClone(schema["x-tools"].run_experiment["x-examples"][0].arguments);
  input.plan.task.signal.universe_ref = "top300";
  const sessions = Array.from({length: 55}, (_, i) => new Date(Date.UTC(2025,7,i+1)))
    .filter(d => d.getUTCDay() > 0 && d.getUTCDay() < 6).map(d => d.toISOString().slice(0,10));
  const coverage={available_from:sessions[0],available_to:sessions.at(-1),published_through:sessions.at(-1),known_gaps:[]};
  const manifest = { data_ref: "D1", catalog_ref: input.plan.catalog_ref, generation_sha256:"1".repeat(64), research_sessions: sessions,
    data_coverage:coverage,field_coverage:{"equity.eod_price":coverage},
    universes: ["top300"], fields: { close: "equity.eod_price" }, family_coverage: { "equity.eod_price": { start: sessions[0], end: sessions.at(-1) } },
    operators: { rank: { parameters: ["numeric_series"], result: "numeric_series", lookback: "identity", base_work: 1, window_work: 0 },
      pct_change: { parameters: ["temporal_series","window"], result: "same_as_first", lookback: "historical", base_work: 1, window_work: 0 } },
    metrics: ["mean_daily_rank_ic", "quintile_returns"], limits: { nodes: 256, depth: 32, lookback: 252, work: 4096, common_work: 5 } };
  const key = "data/D1/admission.json";
  await env.REPORTS.put(key, JSON.stringify(manifest));
  await env.REPORTS.put("data/catalogs/"+manifest.catalog_ref+".json",JSON.stringify({catalog_ref:manifest.catalog_ref,entries:[
    {kind:"market_rules",id:"market",detail:{definition_ref:"cn_a_daily_lots_v1"}},
    {kind:"cost_model",id:"commission",detail:{definition_ref:"cn_a_commission_3bp_v1"}},
    {kind:"runtime",id:"python",detail:{definition_ref:"python.daily.v5"}},
  ]}));
  await env.REPORTS.put("data/forward-coverage/"+manifest.generation_sha256+".json",JSON.stringify({
    generation_sha256:manifest.generation_sha256,missing_sessions:[],missing_universe_sessions:{top300:[]},
  }));
  const release=await registerFixtureRelease(env.REPORTS,key);
  return {input,manifest,key,release};
}
