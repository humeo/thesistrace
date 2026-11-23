import assert from "node:assert/strict";
import contract from "../../../core/src/thesistrace/research-api.schema.json" with {type:"json"};
import {bootstrap} from "../reports.mjs";
import {publishRunFixture} from "./admission-fixture.mjs";

export async function seedReaderBoundaries(env, researcherId) {
  const other = await bootstrap(env, "user_qualification_other_owner");
  const examples = contract["x-tools"].read_result["x-examples"].map(example => example.result);
  for (const [owner, id] of [[other.researcher_id, "R2"], [researcherId, "FR16"]]) {
    const example = examples.find(item => item.view === "manifest" && item.result_ref === id);
    const table = example.tables.find(item => item.name === "portfolio_summary");
    const metric = example.metrics.find(item => item.key.id === "total_return");
    // A cash-only portfolio with an unchanged balance has zero return throughout the example period.
    const manifest = {...example, tables:[table], metrics:[metric],
      account_snapshot:{...example.account_snapshot,cash:example.return_baseline.net_asset_value}};
    const key = "qualification/" + id + "/manifest";
    const summaryKey = "qualification/" + id + "/" + table.name;
    const window = manifest.coverage.window;
    const summary = {view:"rows",result_ref:id,table:table.name,coverage:manifest.coverage,columns:table.columns,
      rows:[{values:{metric_id:metric.key.id,metric_version:metric.key.version,period_from:window.from,
        period_to:window.to,unit:metric.unit,value:0,reason:null}}],next_cursor:null};
    const stored=await env.REPORTS.put(summaryKey, JSON.stringify(summary));
    await env.REPORTS.put(key, JSON.stringify({manifest, table_files:{[table.name]:summaryKey},files:{[table.name]:{bytes:stored.size,etag:stored.etag}}}));
    await env.DB.prepare("INSERT INTO published_results VALUES (?,?,?,?,?,?,?)").bind(
      id, owner, manifest.owner.kind, manifest.owner.experiment_id ?? manifest.owner.forward_test_id,
      id, manifest.published_at, key,
    ).run();
  }
  const {input} = await publishRunFixture(env);
  return input;
}

export async function verifyReaderBoundaries(client, env, input) {
  async function denied(name, args, expected) {
    const response = await client.callTool({name, arguments:args});
    assert.equal(response.isError, true);
    assert.equal(response.structuredContent.error.code, expected);
    return response.structuredContent.error.code;
  }
  const checks = {
    foreign_report:await denied("read_result", {result_ref:"R2"}, "NOT_FOUND"),
    tracking_report:await denied("read_result", {result_ref:"FR16"}, "FORBIDDEN"),
    run_experiment:await denied("run_experiment", input, "FORBIDDEN"),
    admitted_experiments:await env.DB.prepare("SELECT COUNT(*) AS n FROM experiments").first("n"),
  };
  assert.equal(checks.admitted_experiments, 0);
  return checks;
}
