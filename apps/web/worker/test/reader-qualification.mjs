import assert from "node:assert/strict";
import contract from "../../../core/src/thesistrace/research-api.schema.json" with {type:"json"};
import {bootstrap} from "../reports.mjs";

export async function seedReaderBoundaries(env, researcherId) {
  const other = await bootstrap(env, "user_qualification_other_owner");
  const examples = contract["x-tools"].read_result["x-examples"].map(example => example.result);
  for (const [owner, id] of [[other.researcher_id, "R2"], [researcherId, "FR16"]]) {
    const manifest = examples.find(item => item.view === "manifest" && item.result_ref === id);
    const key = "qualification/" + id + "/manifest";
    await env.REPORTS.put(key, JSON.stringify({manifest, table_files:{}}));
    await env.DB.prepare("INSERT INTO published_results VALUES (?,?,?,?,?,?,?)").bind(
      id, owner, manifest.owner.kind, manifest.owner.experiment_id ?? manifest.owner.forward_test_id,
      id, manifest.published_at, key,
    ).run();
  }
}

export async function verifyReaderBoundaries(client, db) {
  async function denied(name, args, expected) {
    const response = await client.callTool({name, arguments:args});
    assert.equal(response.isError, true);
    assert.equal(response.structuredContent.error.code, expected);
    return response.structuredContent.error.code;
  }
  const checks = {
    foreign_report:await denied("read_result", {result_ref:"R2"}, "NOT_FOUND"),
    tracking_report:await denied("read_result", {result_ref:"FR16"}, "FORBIDDEN"),
    run_experiment:await denied("run_experiment", contract["x-tools"].run_experiment["x-examples"][0].arguments, "FORBIDDEN"),
    admitted_experiments:await db.prepare("SELECT COUNT(*) AS n FROM experiments").first("n"),
  };
  assert.equal(checks.admitted_experiments, 0);
  return checks;
}
