import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import {join} from "node:path";
import {test} from "node:test";
import {unstable_splitSqlQuery} from "wrangler";
import {workspaceClient} from "./workspace-client.mjs";

const folder=process.env.THESISTRACE_RETAINED_PACKAGE;
test("original research and tracking accounts survive interrupted import and one-time cutover", {skip:!folder}, async t=>{
  const read=name=>readFile(join(folder,name));
  const doc=JSON.parse(await read("package.json")), expected=JSON.parse(await read("expected.json"));
  const commands=unstable_splitSqlQuery((await read("import.sql")).toString());
  const {env,restFor,clientFor}=await workspaceClient(t,undefined,async ({DB,REPORTS})=>{
    for(const [key,proof] of Object.entries(doc.objects)){
      const saved=await REPORTS.put(key,await read(join("objects",key)),{customMetadata:{sha256:proof.sha256}});
      assert.equal(saved.etag,proof.etag);
    }
    const prepare=sql=>DB.prepare(sql);
    // The test harness applies migration files directly. Wrangler maintains this ledger in deployment.
    await DB.batch([prepare("CREATE TABLE d1_migrations(id INTEGER PRIMARY KEY,name TEXT NOT NULL)"),
      prepare("INSERT INTO d1_migrations VALUES(14,\x270014_retained_research.sql\x27)")]);
    const interrupted=commands.map(prepare);
    const half=commands.findIndex(s=>s.startsWith("INSERT INTO forward_publications"));
    assert.ok(half>0 && half<commands.length-1);
    interrupted.splice(half+1,0,
      prepare("INSERT INTO retained_import_guard VALUES(0)"));
    await assert.rejects(DB.batch(interrupted));
    for(const table of ["researchers","research_batches","forward_tests","published_results","retained_workspace_import"])
      assert.equal(await prepare("SELECT COUNT(*) n FROM "+table).first("n"),0,table);
    const publish=()=>DB.batch(commands.map(prepare));
    await publish();
    const revision=await prepare("SELECT COUNT(*) n FROM research_list_revisions").first("n");
    await publish();
    assert.equal(await prepare("SELECT COUNT(*) n FROM research_list_revisions").first("n"),revision);
    assert.equal(await prepare("SELECT COUNT(*) n FROM published_results").first("n"),doc.reports.length);
  });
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
  const evidence=expected.reports[e.result_ref].tables.find(x=>x.name==="factor_samples");
  const live=await call("read_evidence",{evidence_ref:evidence.evidence_ref,limit:1});
  assert.equal(live.availability,"available");assert.equal(live.rows.length,1);
  t.mock.timers.enable({apis:["Date"],now:Date.parse(evidence.expires_at)+1});
  const after=await restFor("user_retained"),expired=await after("/api/evidence/"+evidence.evidence_ref);
  assert.equal((await expired.json()).availability,"expired");assert.equal((await after("/api/results/"+e.result_ref)).status,200);
  assert.equal(await env.DB.prepare("SELECT COUNT(*) n FROM retained_workspace_import").first("n"),1);
});
