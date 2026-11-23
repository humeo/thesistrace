import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { CfWorkerJsonSchemaValidator } from "@modelcontextprotocol/sdk/validation/cfworker";
import { getPlatformProxy } from "wrangler";
import schema from "../../../core/src/thesistrace/research-api.schema.json" with { type: "json" };
import { toolContract } from "../contract.mjs";
import { experimentIntent } from "../experiment-intent.mjs";
import { admitExperiment, experimentDetail, previousReceipt } from "../experiment-store.mjs";
import { bootstrap } from "../reports.mjs";
import { applyMigrations } from "./apply-migrations.mjs";

const submit = schema["x-tools"].run_experiment["x-examples"][0].arguments;
const detail = schema["x-tools"].get_experiment["x-examples"][0].result;
const frozen = {
  plan: detail.plan, plan_ref: detail.plan_ref, run: detail.run, signals: detail.signals,
  resolved_signals: detail.resolved_signals, evidence_policy: detail.evidence_policy,
  total_sessions: detail.progress.total, source_scopes: [],
};
const noSources = scopes => assert.deepEqual(scopes, []);
const hasCode = code => error => error.body?.error.code === code;

test("equivalent caller intent has one fingerprint before storage is consulted", async () => {
  const input = structuredClone(submit);
  delete input.run.evidence_level;
  input.plan.task.label.holding_sessions = [5, 1];
  const equivalent = structuredClone(input);
  equivalent.request_id = "second-key";
  equivalent.folder_id = "folder_default";
  equivalent.run.evidence_level = "standard";
  equivalent.run.period.observe_through = "2025-09-09T07:00:00Z";
  equivalent.plan.task.label.holding_sessions.reverse();
  equivalent.plan.task.metrics.reverse();
  assert.equal((await experimentIntent(input)).hash, (await experimentIntent(equivalent)).hash);
  assert.deepEqual(input.plan.task.label.holding_sessions, [5, 1]);
  equivalent.run.data_ref = "D2";
  assert.notEqual((await experimentIntent(input)).hash, (await experimentIntent(equivalent)).hash);
  await assert.rejects(experimentIntent({ ...input, unknown: true }), hasCode("INVALID_INPUT"));
});

test("D1 accepts one frozen experiment and reserves one run even after a response is lost", async t => {
  const platform = await getPlatformProxy({
    configPath: fileURLToPath(new URL("../../wrangler.jsonc", import.meta.url)), envFiles: [], persist: false, remoteBindings: false,
  });
  t.after(() => platform.dispose());
  const { DB: db } = platform.env;
  await applyMigrations(db);
  const { researcher_id: owner } = await bootstrap(platform.env, "user_researcher");
  const { researcher_id: other } = await bootstrap(platform.env, "user_other");
  await db.prepare("INSERT INTO data_versions VALUES (?,?,?,?)").bind("D1","C1","data/D1/manifest","2025-09-10").run();
  const { command, hash } = await experimentIntent(submit);
  const [left, right] = await Promise.all([1, 2].map(() => admitExperiment(db, owner, command, hash, frozen, noSources)));
  assert.equal(left.experiment_id, right.experiment_id);
  assert.deepEqual([left.replayed, right.replayed].sort(), [false, true]);
  assert.deepEqual(await previousReceipt(db, owner, command.request_id, hash, noSources), { ...left, replayed: true });
  await assert.rejects(admitExperiment(db, owner, command, "conflicting", frozen, noSources), hasCode("IDEMPOTENCY_CONFLICT"));
  assert.equal(await db.prepare("SELECT COUNT(*) FROM experiments WHERE quota_state='reserved'").first("COUNT(*)"), 1);
  const queued = await experimentDetail(db, owner, { id: left.experiment_id, include_plan: true });
  assert.equal(queued.state, "queued");
  assert.equal(queued.result_ref, null);
  assert.deepEqual(queued.run, frozen.run);
  assert.deepEqual(queued.resolved_signals, frozen.resolved_signals);
  for (const [name, response] of [["run_experiment", left], ["get_experiment", queued]]) {
    const validator = new CfWorkerJsonSchemaValidator().getValidator(toolContract(name).descriptor.outputSchema);
    const check = validator(response);
    assert.equal(check.valid, true, check.errorMessage);
  }
  await assert.rejects(experimentDetail(db, other, { id: left.experiment_id }), hasCode("NOT_FOUND"));
  assert.equal(await previousReceipt(db, other, command.request_id, hash, noSources), null);
  for (let i=1; i<10; i++) await admitExperiment(db, owner, { ...command, request_id: "quota-" + i }, hash, frozen, noSources);
  await assert.rejects(admitExperiment(db, owner, { ...command, request_id: "eleventh" }, hash, frozen, noSources), hasCode("QUOTA_EXCEEDED"));
  assert.equal((await admitExperiment(db, owner, command, hash, frozen, noSources)).replayed, true);
});
