import assert from "node:assert/strict";
import {createHash,randomBytes} from "node:crypto";
import {mkdtemp,readFile,rm,writeFile} from "node:fs/promises";
import {tmpdir} from "node:os";
import path from "node:path";
import {test} from "node:test";
import {unstable_splitSqlQuery} from "wrangler";
import {workspaceClient} from "./workspace-client.mjs";
import {nodeBridge} from "./cloud-node-bridge.mjs";
import {researchPoll} from "./compute-market.mjs";

const folder=process.env.THESISTRACE_RETAINED_PACKAGE;
test("a historical account trades with its certified original cost and keeps its v1 key", {skip:!folder},async t=>{
  const read=name=>readFile(path.join(folder,name));
  const doc=JSON.parse(await read("package.json")),expected=JSON.parse(await read("expected.json"));
  const {env,restFor,clientFor}=await workspaceClient(t,undefined,async({DB,REPORTS})=>{
    for(const [key,proof] of Object.entries(doc.objects)){
      const saved=await REPORTS.put(key,await read(path.join("objects",key)),{customMetadata:{sha256:proof.sha256}});
      assert.equal(saved.etag,proof.etag);
    }
    await DB.batch([DB.prepare("CREATE TABLE d1_migrations(id INTEGER PRIMARY KEY,name TEXT NOT NULL)"),
      DB.prepare("INSERT INTO d1_migrations VALUES(14,'0014_retained_research.sql')")]);
    const statements=unstable_splitSqlQuery((await read("import.sql")).toString());
    await DB.batch(statements.map(s=>DB.prepare(s)));
  });
  t.mock.timers.enable({apis:["Date"],now:Date.parse(expected.day+"T16:00:00+08:00")});
  const rest=await restFor("user_archived"),client=await clientFor("user_archived","research:read research:execute tracking:read");
  const old=await client.callTool({name:"read_result",arguments:{result_ref:expected.old_ref}});
  assert.equal(old.structuredContent.valuation_basis,"post_open");
  const exp=await (await rest("/api/experiments/"+expected.experiment+"?include_plan=true")).json();
  const reused=await client.callTool({name:"run_experiment",arguments:{request_id:expected.key,plan:exp.plan,run:exp.run}});
  assert.equal(reused.structuredContent.error.code,"IDEMPOTENCY_CONFLICT");

  const erased=await client.callTool({name:"run_experiment",arguments:{request_id:expected.deleted_key,plan:exp.plan,run:exp.run}});
  assert.equal(erased.structuredContent.error.code,"IDEMPOTENCY_CONFLICT");
  for(const route of ["/api/experiments/"+expected.erased_id,"/api/results/"+expected.erased_ref])
    assert.equal((await rest(route)).status,404);
  const track="/api/forward-tests/"+expected.track;
  const admitted=await (await rest(track+"/refresh",{method:"POST",body:JSON.stringify({request_id:"advance"})})).json();
  assert.equal(admitted.outcome,"queued",JSON.stringify(admitted));
  const node=randomBytes(32).toString("hex");
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256,role) VALUES(?,?,'research')").bind("archived",createHash("sha256").update(node).digest("hex")).run();
  const cache=await mkdtemp(path.join(tmpdir(),"archived-strategy-"));
  t.after(()=>rm(cache,{recursive:true,force:true}));
  const worker=await researchPoll(await nodeBridge(t,env),process.env,cache,node)();
  const advanced=await (await rest(track)).json();
  assert.equal(advanced.decision_through,expected.day,JSON.stringify(advanced.last_advance)+worker.stderr);
  const {structuredContent:report}=await client.callTool({name:"read_result",arguments:{result_ref:advanced.result_ref}});
  assert.equal(report.valuation_basis,"session_close");
  assert.equal(report.account_snapshot.cash,expected.cash);
  const holdings=await (await rest("/api/results/"+advanced.result_ref+"/tables/terminal_holdings")).json();
  assert.deepEqual(holdings.rows,expected.positions);
  const rerun=await client.callTool({name:"run_experiment",arguments:{
    request_id:"repeat-with-certified-cost",plan:{plan_ref:exp.plan_ref},run:exp.run}});
  assert.ok(!rerun.isError,JSON.stringify(rerun.structuredContent));
  assert.notEqual(rerun.structuredContent.experiment_id,expected.experiment);
  const evidence={source_backup:doc.backup,source_schema:doc.source,target_schema:doc.target,original_v1_key:expected.key,retired_deleted_key:expected.deleted_key,
    old:expected.old_ref,next:advanced.result_ref,through:advanced.decision_through,cash:report.account_snapshot.cash,
    positions:holdings.rows,slippage_bps:"10",rerun:rerun.structuredContent.experiment_id};
  t.diagnostic(JSON.stringify(evidence));
  if(process.env.THESISTRACE_RETAINED_EVIDENCE)await writeFile(
    path.join(process.env.THESISTRACE_RETAINED_EVIDENCE,"archived-"+expected.experiment+".json"),JSON.stringify(evidence));
});
