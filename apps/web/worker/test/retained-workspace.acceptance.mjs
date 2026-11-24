import assert from "node:assert/strict";
import {appendFile,readFile} from "node:fs/promises";
import {createHash, randomBytes} from "node:crypto";
import {nodeBridge} from "./cloud-node-bridge.mjs";
import {researchPoll} from "./compute-market.mjs";
import {mountedDatasetBinding} from "./mounted-dataset-server.mjs";
import {join} from "node:path";
import {test} from "node:test";
import {unstable_splitSqlQuery} from "wrangler";
import {retainedWorkspaceClient} from "./retained-workspace-client.mjs";

const folder=process.env.THESISTRACE_RETAINED_PACKAGE;
const mount=process.env.THESISTRACE_RETAINED_DATA_MOUNT;
test("original research and tracking accounts survive interrupted import and one-time cutover", {skip:!folder}, async t=>{
  const wallClock=Date;
  const record=(phase,data)=>appendFile(process.env.THESISTRACE_RETAINED_LOG,JSON.stringify({time:new wallClock().toISOString(),phase,...data})+"\n");
  const read=name=>readFile(join(folder,name));
  const doc=JSON.parse(await read("package.json")), expected=JSON.parse(await read("expected.json"));
  const commands=unstable_splitSqlQuery((await read("import.sql")).toString());
  const {env,restFor,clientFor}=await retainedWorkspaceClient(t,async ({DB,REPORTS})=>{
    for(const [key,proof] of Object.entries(doc.objects)){
      if(key.startsWith("data/") || key.startsWith("data-refresh/"))continue;
      const saved=await REPORTS.put(key,await read(join("objects",key)),{customMetadata:{sha256:proof.sha256}});
      assert.equal(saved.etag,proof.etag);
    }
    const latest = await DB.prepare("SELECT name FROM d1_migrations ORDER BY id DESC LIMIT 1").first("name");
    assert.equal(doc.target, "workspace-d1-" + latest.split("_")[0]);
    const prepare=sql=>DB.prepare(sql);
    const interrupted=commands.map(prepare);
    const half=commands.findIndex(s=>s.startsWith("INSERT INTO forward_publications"));
    assert.ok(half>0 && half<commands.length-1);
    interrupted.splice(half+1,0,
      prepare("INSERT INTO retained_import_guard VALUES(0)"));
    await assert.rejects(DB.batch(interrupted));
    for(const table of ["researchers","research_batches","forward_tests","published_results","retained_workspace_import"])
      assert.equal(await prepare("SELECT COUNT(*) n FROM "+table).first("n"),0,table);
    await record("injected_interruption_rolled_back",{after_statement:half+1,visible_owners:0,visible_reports:0});
    const publish=()=>DB.batch(commands.map(prepare));
    await publish();
    const revision=await prepare("SELECT COUNT(*) n FROM research_list_revisions").first("n");
    await publish();
    assert.equal(await prepare("SELECT COUNT(*) n FROM research_list_revisions").first("n"),revision);
    assert.equal(await prepare("SELECT COUNT(*) n FROM published_results").first("n"),doc.reports.length);
    const ledger=await prepare("SELECT * FROM retained_workspace_import").first();
    assert.equal(ledger.backup_sha256,doc.backup);
    // Report availability can change while the same archive is being prepared again.
    const rePrepared=commands.map(cmd=>cmd.replaceAll(ledger.package_sha256,"f".repeat(64)));
    await DB.batch(rePrepared.map(prepare));
    assert.deepEqual(await prepare("SELECT * FROM retained_workspace_import").first(),ledger);
    const differentBackup=commands.map(cmd=>cmd.replaceAll(doc.backup,"a".repeat(64)));
    await assert.rejects(DB.batch(differentBackup.map(prepare)));
    await record("target_import_replayed",{backup:ledger.backup_sha256,source:ledger.source_version,
      target:ledger.target_version,counts:JSON.parse(ledger.counts_json),list_revision:revision});
  }, async previous => {
    const latest = await previous.prepare("SELECT name FROM d1_migrations ORDER BY id DESC LIMIT 1").first("name");
    await assert.rejects(previous.batch(commands.map(sql => previous.prepare(sql))), /CHECK constraint failed: ok=1/);
    assert.equal(await previous.prepare("SELECT count(*) n FROM researchers").first("n"), 0);
    assert.equal(await previous.prepare("SELECT count(*) n FROM retained_workspace_import").first("n"), 0);
    await record("older_destination_refused", { latest, target: doc.target });
  });
  env.DATASETS=await mountedDatasetBinding(t,mount);
  const rest=await restFor("user_retained"),client=await clientFor("user_retained","research:read tracking:read");
  async function get(path){const r=await rest(path);assert.equal(r.status,200,path+" "+await r.clone().text());return r.json();}
  async function call(name,args){const r=await client.callTool({name,arguments:args});assert.ok(!r.isError,JSON.stringify(r.structuredContent));return r.structuredContent;}
  const e=expected.detail,b=expected.batch,f=expected.track;
  assert.deepEqual(await get("/api/experiments/"+e.experiment_id),e);
  assert.deepEqual(await call("get_experiment",{id:e.experiment_id}),e);
  assert.equal((await get("/api/research-folders")).items.find(x=>x.folder_id===e.folder_id).name,"迁移样本");
  // The new API uses a common progress label for all terminal batch outcomes.
  const batch={...b,progress:{...b.progress,stage:"finished"}};
  assert.deepEqual(await get("/api/research-batches/"+b.batch_id),batch);
  assert.deepEqual(await call("get_research_batch",{id:b.batch_id}),batch);
  assert.deepEqual(await get("/api/forward-tests/"+f.forward_test_id),f);
  assert.deepEqual(await call("get_forward_test",{id:f.forward_test_id}),f);
  const pubs=await call("get_forward_test",{id:f.forward_test_id,view:"publications"});
  assert.deepEqual(pubs.items.map(p=>p.result_ref),Object.keys(expected.track_rows));
  for(const [ref,report] of Object.entries(expected.reports)){
    assert.deepEqual(await get("/api/results/"+ref),report);
    assert.deepEqual(await call("read_result",{result_ref:ref}),report);
  }
  for(const [ref,tables] of Object.entries(expected.track_rows)){
    for(const [table,rows] of Object.entries(tables)){
      assert.deepEqual((await get("/api/results/"+ref+"/tables/"+table)).rows,rows);
      assert.deepEqual((await call("read_result",{result_ref:ref,table})).rows,rows);
    }
  }
  assert.ok(expected.track_rows[f.result_ref].terminal_holdings.some(r=>r.values.sellable_shares>0));
  assert.deepEqual((await call("read_result",{result_ref:e.result_ref,table:"factor_summary"})).rows,expected.factor_rows);
  assert.equal(expected.factor_rows[0].values.value.toFixed(6),"0.997330");
  const erased=b.items.find(x=>x.item_key==="deleted");
  for(const path of ["/api/experiments/"+erased.experiment_id,"/api/results/"+erased.result_ref])
    assert.equal((await rest(path)).status,404);
  const other=await restFor("user_other");
  assert.equal((await other("/api/results/"+e.result_ref)).status,404);
  const second=doc.experiments.find(x=>x.owner!==doc.tracks[0].owner);
  assert.equal((await other("/api/results/"+second.detail.result_ref)).status,200);
  const writer=await clientFor("user_retained","research:execute research:read tracking:execute tracking:read");
  async function write(name,args){
    const r=await writer.callTool({name,arguments:args});assert.ok(!r.isError,JSON.stringify(r.structuredContent));return r.structuredContent;
  }
  for(const command of expected.admissions){
    const receipt=await write(command.operation,command.arguments);
    assert.equal(receipt.replayed,true);
    if(command.arguments.request_id==="deleted-strategy")assert.equal(receipt.experiment_id,expected.erased_strategy);
  }
  const replay=await write("refresh_forward_test",{id:f.forward_test_id,request_id:"2025-09-02"});
  assert.equal(replay.replayed,true);
  assert.equal(await env.DB.prepare("SELECT COUNT(*) n FROM forward_advances").first("n"),0);
  // Continue from the last imported checkpoint on the actual compute entry point.
  t.mock.timers.enable({apis:["Date"],now:Date.parse("2025-09-04T16:00:00+08:00")});
  const clockRest=await restFor("user_retained");
  const fresh=await clockRest("/api/forward-tests/"+f.forward_test_id+"/refresh",{method:"POST",body:JSON.stringify({request_id:"after-cutover"})});
  const advance=await fresh.json();assert.equal(advance.outcome,"queued",JSON.stringify(advance));
  const token=randomBytes(32).toString("hex");
  await env.DB.prepare("INSERT INTO compute_nodes(node_id,token_sha256,role) VALUES(?,?,'research')").bind("migration-node",createHash("sha256").update(token).digest("hex")).run();
  const polled=await researchPoll(await nodeBridge(t,env),process.env,mount,token)();
  const advanced=await (await clockRest("/api/forward-tests/"+f.forward_test_id)).json();
  assert.equal(advanced.decision_through,"2025-09-04",JSON.stringify(advanced.last_advance)+polled.stderr);
  assert.notEqual(advanced.result_ref,f.result_ref);
  const freshReport=await (await clockRest("/api/results/"+advanced.result_ref+"/tables/terminal_holdings")).json();
  assert.equal(freshReport.rows[0].values.shares,expected.track_rows[f.result_ref].terminal_holdings[0].values.shares);
  await record("target_researcher_read_and_resume",{experiments:doc.experiments.map(x=>x.detail.experiment_id),
    checked_reports:Object.keys(expected.reports),rank_ic:expected.factor_rows[0].values.value,
    source: {through:f.decision_through,ref:f.result_ref,holdings:expected.track_rows[f.result_ref].terminal_holdings.map(r=>r.values),
      cash:expected.reports[f.result_ref].account_snapshot.cash},
    resumed:{through:advanced.decision_through,ref:advanced.result_ref,holdings:freshReport.rows.map(r=>r.values)}});
  t.mock.timers.reset();
  const evidence=expected.reports[e.result_ref].tables.find(x=>x.name==="factor_samples");
  const live=await call("read_evidence",{evidence_ref:evidence.evidence_ref,limit:1});
  assert.equal(live.availability,"available");assert.equal(live.rows.length,1);
  t.mock.timers.enable({apis:["Date"],now:Date.parse(evidence.expires_at)+1});
  const after=await restFor("user_retained"),expired=await after("/api/evidence/"+evidence.evidence_ref);
  assert.equal((await expired.json()).availability,"expired");assert.equal((await after("/api/results/"+e.result_ref)).status,200);
  assert.equal(await env.DB.prepare("SELECT COUNT(*) n FROM retained_workspace_import").first("n"),1);
  await record("target_evidence_expiry",{reference:evidence.evidence_ref,expires_at:evidence.expires_at,observed:"expired"});
});
