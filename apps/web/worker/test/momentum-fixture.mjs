import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import schema from "../../../core/src/thesistrace/research-api.schema.json" with { type:"json" };

// The published fixture has exactly the summary and daily tables advertised in its manifest.
export async function loadMomentumReport() {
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

export async function stageMomentumAttempt(bucket,claim,{rankIC,omit=[],defer,previousTable}={}) {
  const report=await loadMomentumReport(),ref="result_"+claim.lease_id;
  const owner={kind:"experiment",experiment_id:claim.experiment_id};
  const required=new Set(claim.frozen.evidence_policy.tables.map(t=>t.table));
  const example=schema["x-tools"].read_result["x-examples"].map(e=>e.result).find(r=>r.view==="manifest" && r.result_ref==="R1");
  const tables=[...required].filter(name=>!omit.includes(name)).map(name=>{
    const {kind,columns,primary_key,default_select}=schema["x-table-contracts"][name];
    return {name,kind,columns,primary_key,default_select,
      window:example.coverage.window,availability:"available",evidence_ref:null,expires_at:null};
  });
  const manifest={...report.manifest,tables,owner,result_ref:ref,plan_ref:claim.frozen.plan_ref,data_ref:claim.frozen.run.data_ref};
  if(rankIC!==undefined){
    report.summary.rows[0].values.value=rankIC;
    report.daily.rows[0].values.rank_ic=rankIC;
  }
  const files={},table_files={};
  const write=(key,body)=>bucket.put(key,JSON.stringify(body),{onlyIf:{etagDoesNotMatch:"*"}});
  for(const table of tables){
    const page=table.name==="factor_summary"?report.summary:table.name==="factor_daily_stats"?report.daily:
      {...report.daily,table:table.name,columns:table.columns,rows:[]};
    Object.assign(page,{result_ref:page.table===previousTable?"result_previous_attempt":ref,owner});
    const key=claim.publish_prefix+table.name+".json";
    table_files[table.name]=key;
    if(defer?.name===table.name){
      const bytes=Buffer.from(JSON.stringify(page));
      files[table.name]={bytes:bytes.length,etag:createHash("md5").update(bytes).digest("hex")};
      defer.write=()=>write(key,page);
    }else{
      const file=await write(key,page);
      assert.ok(file);
      files[table.name]={bytes:file.size,etag:file.etag};
    }
  }
  assert.ok(await write(claim.publish_prefix+"manifest.json",{manifest,files,table_files}));
  return ref;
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
