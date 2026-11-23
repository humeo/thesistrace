import assert from "node:assert/strict";
import { test } from "node:test";
import schema from "../../../core/src/thesistrace/research-api.schema.json" with { type: "json" };
import { workspaceClient } from "./workspace-client.mjs";

test("MCP and REST recover the same offline experiment in both directions", async t => {
  const { env, rest, subject, clientFor } = await workspaceClient(t);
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
  const execute = await clientFor(subject,"research:execute");
  const reader = await clientFor(subject,"research:read");
  const outsider = await clientFor("user_other","research:read");
  const remote = async (client,name,args) => (await client.callTool({name,arguments:args})).structuredContent;
  const post = body => rest("/api/experiments", {method:"POST", body:JSON.stringify(body)});
  const readUsage = async () => (await (await rest("/api/billing/usage")).json()).research;
  assert.equal((await remote(reader, "run_experiment", input)).error.code, "FORBIDDEN");
  assert.equal((await readUsage()).reserved, 0);
  const tools = (await execute.listTools()).tools;
  assert.deepEqual(tools.map(t => t.name), ["run_experiment"]);
  assert.ok(tools[0].inputSchema.$defs.RunExperimentInput);
  const receipt = await remote(execute, "run_experiment", input);
  assert.ok(receipt.experiment_id, JSON.stringify(receipt));
  assert.equal(receipt.replayed, false);
  const restReplay = await post(input);
  assert.equal(restReplay.status, 202);
  assert.deepEqual(await restReplay.json(), { ...receipt, replayed: true });
  const detail = await (await rest("/api/experiments/" + receipt.experiment_id + "?include_plan=true")).json();
  assert.equal(detail.run.period.observe_through, input.run.period.decision_to + "T15:00:00+08:00");
  assert.equal(detail.run.data_ref, manifest.data_ref);
  assert.deepEqual(detail.resolved_signals.subject.definition, input.plan.task.signal);
  assert.equal(detail.plan.task.signal.signal_ref, receipt.signals.subject);
  assert.equal(detail.state, "queued");
  assert.equal(detail.result_ref, null);
  assert.deepEqual(await remote(reader, "get_experiment", { id: receipt.experiment_id, include_plan: true }), detail);
  assert.equal((await remote(outsider, "get_experiment", { id: receipt.experiment_id })).error.code, "NOT_FOUND");
  const changed = { ...input, name: "another hypothesis" };
  assert.equal((await post(changed)).status,409);
  assert.equal((await remote(execute,"run_experiment",changed)).error.code,"IDEMPOTENCY_CONFLICT");

  const second = { ...input, request_id: "rest-first" };
  const fromRest = await post(second);
  assert.equal(fromRest.status, 202);
  const secondReceipt = await fromRest.json();
  assert.notEqual(receipt.experiment_id, secondReceipt.experiment_id);
  const equivalent = structuredClone(second);
  equivalent.folder_id = "folder_default";
  equivalent.plan.task.metrics.reverse();
  equivalent.run.period.observe_through = "2025-09-09T07:00:00Z";
  assert.deepEqual(await remote(execute,"run_experiment",equivalent), { ...secondReceipt, replayed:true });
  const missing = { ...input, request_id:"missing", run: { ...input.run, data_ref:"unpublished" } };
  assert.equal((await remote(execute,"run_experiment",missing)).error.code,"DATA_REF_UNAVAILABLE");
  const invalid = structuredClone(input);
  invalid.request_id = "bad-window";
  invalid.plan.task.signal.expression = "rank(pct_change(close, 251))";
  assert.equal((await remote(execute,"run_experiment",invalid)).error.code,"INVALID_PLAN");
  for (const source of ["pct_change(close,020)", "close + 1__0", " pct_change(close,20)"]) {
    invalid.plan.task.signal.expression = source;
    assert.equal((await remote(execute,"run_experiment",invalid)).error?.code,"INVALID_PLAN",source);
  }
  assert.deepEqual(await readUsage(), { actual:0, reserved:2, limit:10, remaining:8 });
  invalid.request_id = "valid-decimal";
  invalid.plan.task.signal.expression = "close + 2.";
  assert.ok((await remote(execute,"run_experiment",invalid)).experiment_id);

  await env.DB.prepare("UPDATE experiments SET state='failed',error_json=? WHERE experiment_id=?")
    .bind(JSON.stringify({code:"EXECUTION_FAILED",message:"Experiment execution failed",retryable:false}),receipt.experiment_id).run();
  const failed = await reader.callTool({name:"get_experiment",arguments:{id:receipt.experiment_id}});
  assert.equal(failed.isError,false);
  assert.deepEqual(failed.structuredContent,await (await rest("/api/experiments/" + receipt.experiment_id)).json());

  // A retry of an accepted inline request only needs its durable receipt.
  await env.REPORTS.delete(key);
  assert.deepEqual(await remote(execute,"run_experiment",equivalent), { ...secondReceipt, replayed:true });
});
