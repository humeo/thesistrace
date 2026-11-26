import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { copyFile, mkdir, mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const run = promisify(execFile);
const cli = fileURLToPath(new URL("../../node_modules/wrangler/bin/wrangler.js", import.meta.url));
const source = new URL("../../migrations/", import.meta.url);

async function migrationHarness(t) {
  const dir = await mkdtemp(path.join(tmpdir(), "thesistrace-d1-upgrade-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const migrations = path.join(dir, "migrations");
  await mkdir(migrations);
  await writeFile(path.join(dir, "wrangler.json"), JSON.stringify({
    name: "upgrade-acceptance", compatibility_date: "2026-11-19",
    d1_databases: [{binding:"DB", database_name:"upgrade-acceptance", database_id:"00000000-0000-4000-a000-000000000001"}],
  }));
  const invoke = async (...args) => (await run(process.execPath, [cli, "d1", ...args, "--local"], {
    cwd: dir, env: {...process.env, CI:"true", WRANGLER_SEND_METRICS:"false"},
  })).stdout;
  const apply = () => invoke("migrations", "apply", "DB");
  const query = async sql => JSON.parse(await invoke("execute", "DB", "--command", sql, "--json"))[0].results;
  const install = name => copyFile(new URL(name, source), path.join(migrations, name));
  return {dir,migrations,invoke,apply,query,install};
}

test("Wrangler upgrades a populated D1, rolls back a failed version and applies it only once", async t => {
  const {dir,migrations,invoke,apply,query,install}=await migrationHarness(t);
  await install("0001_research_workspace.sql");
  await apply();
  await query("INSERT INTO researchers(id,workos_subject) VALUES ('owner','test-user')");
  await query("INSERT INTO published_results VALUES ('result','owner','experiment','exp','Momentum','2025-09-01','fixture/report.json')");
  await invoke("export","DB","--output","pre-upgrade.sql");
  assert.match(await readFile(path.join(dir,"pre-upgrade.sql"), "utf8"), /fixture\/report\.json/);
  await install("0002_experiment_admission.sql");
  await install("0003_usage.sql");
  await apply();
  const name = "0004_compute_leases.sql";
  // A late DDL failure must roll back the new lease columns as well as the version receipt.
  await writeFile(path.join(migrations,name), (await readFile(new URL(name,source),"utf8")) + "\nDROP TABLE deliberately_missing;\n");
  await assert.rejects(apply, error => (error.stdout + error.stderr).includes("deliberately_missing"));
  assert.equal((await query("SELECT name FROM pragma_table_info('experiments') WHERE name='lease_id'")).length,0);
  assert.equal((await query("SELECT name FROM d1_migrations")).length,3);
  await install(name);
  await apply();
  await apply();
  assert.equal((await query("SELECT name FROM d1_migrations")).length,4);
  assert.deepEqual(await query("SELECT workos_subject,plan_tier,manifest_key FROM researchers JOIN published_results ON id=researcher_id"),
    [{ workos_subject:"test-user", plan_tier:"free", manifest_key:"fixture/report.json" }]);
  assert.equal((await query("SELECT name FROM pragma_table_info('experiments') WHERE name='lease_id'")).length,1);
  const events = "0005_chat_completion_events.sql";
  await invoke("export","DB","--output","before-events.sql");
  assert.match(await readFile(path.join(dir,"before-events.sql"),"utf8"),/fixture\/report\.json/);
  await writeFile(path.join(migrations,events),(await readFile(new URL(events,source),"utf8"))+"\nDROP TABLE deliberately_missing;");
  await assert.rejects(apply,error=>(error.stdout+error.stderr).includes("deliberately_missing"));
  assert.equal((await query("SELECT name FROM pragma_table_info('experiments') WHERE name='notify_chat'")).length,0);
  assert.equal((await query("SELECT name FROM sqlite_master WHERE name='notify_experiment_finished'")).length,0);
  await install(events);
  await apply();
  await apply();
  assert.equal((await query("SELECT name FROM d1_migrations")).length,5);
  assert.deepEqual(await query("SELECT workos_subject,manifest_key FROM researchers JOIN published_results ON id=researcher_id"),
    [{workos_subject:"test-user",manifest_key:"fixture/report.json"}]);
  const refreshes="0006_dataset_refreshes.sql";
  await invoke("export","DB","--output","before-refreshes.sql");
  assert.match(await readFile(path.join(dir,"before-refreshes.sql"),"utf8"),/fixture\/report\.json/);
  await writeFile(path.join(migrations,refreshes),(await readFile(new URL(refreshes,source),"utf8"))+"\nDROP TABLE deliberately_missing;");
  await assert.rejects(apply,error=>(error.stdout+error.stderr).includes("deliberately_missing"));
  assert.equal((await query("SELECT 1 FROM sqlite_master WHERE name='dataset_refreshes'")).length,0);
  await install(refreshes);
  await apply();
  await apply();
  assert.equal((await query("SELECT name FROM d1_migrations")).length,6);
  assert.equal((await query("SELECT manifest_key FROM published_results"))[0].manifest_key,"fixture/report.json");
  const inventory="0007_dataset_inventory.sql";
  await invoke("export","DB","--output","before-inventory.sql");
  assert.match(await readFile(path.join(dir,"before-inventory.sql"),"utf8"),/fixture\/report\.json/);
  await writeFile(path.join(migrations,inventory),(await readFile(new URL(inventory,source),"utf8"))+"\nDROP TABLE deliberately_missing;");
  await assert.rejects(apply,error=>(error.stdout+error.stderr).includes("deliberately_missing"));
  assert.equal((await query("SELECT 1 FROM sqlite_master WHERE name='dataset_inventories'")).length,0);
  await install(inventory);
  await apply();
  await apply();
  assert.equal((await query("SELECT name FROM d1_migrations")).length,7);
  assert.equal((await query("SELECT manifest_key FROM published_results"))[0].manifest_key,"fixture/report.json");
  const organization="0008_research_organization.sql";
  await query("INSERT INTO published_results VALUES ('older','owner','experiment','exp','Earlier','2025-01-01','fixture/earlier.json')");
  await query("UPDATE published_results SET published_at='2025-09-01T03:00:00.000002Z' WHERE result_ref='result'");
  await query("UPDATE published_results SET published_at='2025-09-01T11:00:00.000001+08:00' WHERE result_ref='older'");
  await invoke("export","DB","--output","before-organization.sql");
  assert.match(await readFile(path.join(dir,"before-organization.sql"),"utf8"),/fixture\/report\.json/);
  await writeFile(path.join(migrations,organization),(await readFile(new URL(organization,source),"utf8"))+"\nDROP TABLE deliberately_missing;");
  await assert.rejects(apply,error=>(error.stdout+error.stderr).includes("deliberately_missing"));
  assert.equal((await query("SELECT name FROM pragma_table_info('experiments') WHERE name='deleted_at'")).length,0);
  await install(organization);
  await apply();
  await apply();
  await query("INSERT INTO published_results VALUES ('backfill','owner','experiment','exp','Backfill','2025-09-01T10:30:00+08:00','fixture/backfill.json')");
  assert.equal((await query("SELECT name FROM d1_migrations")).length,8);
  assert.deepEqual(await query("SELECT id,json_extract(fields,'$.result_ref') AS ref FROM research_list_revisions WHERE resource='experiment'"),
    [{id:"exp",ref:"result"}]);
  await query("INSERT INTO data_versions VALUES('D1','catalog','fixture/data.json','2025-09-01')");
  await query("INSERT INTO research_folders VALUES('owner','folder_default','Default','default')");
  await query(`INSERT INTO experiments(experiment_id,researcher_id,request_id,request_hash,data_ref,folder_id,kind,name,plan_ref,
    frozen_json,state,result_ref,total_sessions,quota_day,created_at,lease_id) VALUES('exp','owner','req','intent','D1','folder_default',
    'factor_evaluation','Momentum','plan','{"run":{"evidence_level":"detailed"}}','succeeded','result',1,'2025-09-01','2025-09-01','lease1')`);
  const evidence="0009_report_evidence.sql";
  await query("INSERT INTO published_results VALUES ('v1','owner','experiment','retained','First upload','2025-01-01','retained/1')");
  await query("INSERT INTO published_results VALUES ('v2','owner','experiment','retained','Second upload','2025-01-02','retained/2')");
  await invoke("export","DB","--output","before-evidence.sql");
  assert.match(await readFile(path.join(dir,"before-evidence.sql"),"utf8"),/lease1/);
  await install(evidence);
  await assert.rejects(apply,error=>(error.stdout+error.stderr).includes("all_versions_certified"));
  const versionRows=await query("SELECT result_ref,manifest_key FROM published_results");
  await query("CREATE TABLE report_upgrade_0008(result_ref TEXT PRIMARY KEY,old_key TEXT,new_key TEXT,completed_at TEXT,evidence_json TEXT)");
  for(const {result_ref,manifest_key} of versionRows){
    const rows=["older","result"].includes(result_ref)?[{ref:"scores."+result_ref,table:"factor_samples",availability:"available",key:result_ref+"/samples"}]:[];
    const stamp=result_ref==="v1"?"2025-09-03T01:30:00.000Z":"2025-09-02T01:30:00.000Z";
    await query(`INSERT INTO report_upgrade_0008 VALUES('${result_ref}','${manifest_key}','certified/${result_ref}',
      '${stamp}','${JSON.stringify(rows)}')`);
  }
  await writeFile(path.join(migrations,evidence),(await readFile(new URL(evidence,source),"utf8"))+"\nDROP TABLE deliberately_missing;");
  await assert.rejects(apply,error=>(error.stdout+error.stderr).includes("deliberately_missing"));
  assert.equal((await query("SELECT name FROM sqlite_master WHERE name='report_evidence'")).length,0);
  await install(evidence);await apply();await apply();
  assert.deepEqual(await query("SELECT evidence_ref,object_key,expires_at FROM report_evidence ORDER BY evidence_ref"),[
    {evidence_ref:"scores.older",object_key:"older/samples",expires_at:"2025-09-09T01:30:00.000Z"},
    {evidence_ref:"scores.result",object_key:"result/samples",expires_at:"2025-09-09T01:30:00.000Z"}]);
  assert.equal((await query("SELECT count(*) AS count FROM published_results WHERE manifest_key LIKE 'certified/%'"))[0].count,5);
  assert.deepEqual(await query("SELECT json_extract(fields,'$.result_ref') ref FROM research_list_revisions WHERE id='retained' ORDER BY seq"),[
    {ref:"v1"},{ref:"v2"}]);
  assert.deepEqual(await query("SELECT result_ref FROM published_results WHERE owner_id='retained' AND published_sort_time<'2025-01-02T00:00:00.' ORDER BY published_sort_time DESC"),[{result_ref:"v1"}]);
  assert.equal((await query("SELECT name FROM d1_migrations")).length,9);
  const settlement="0010_settlement_coverage.sql";
  await invoke("export","DB","--output","before-settlement.sql");
  assert.match(await readFile(path.join(dir,"before-settlement.sql"),"utf8"),/data_versions/);
  const retained=await query("SELECT data_ref,manifest_key FROM data_versions ORDER BY data_ref");
  assert.ok(retained.length);
  await install(settlement);
  await assert.rejects(apply,error=>(error.stdout+error.stderr).includes("all_settlements_certified"));
  assert.equal((await query("SELECT name FROM d1_migrations")).length,9);
  await query("CREATE TABLE settlement_upgrade_0009(data_ref TEXT PRIMARY KEY,manifest_key TEXT NOT NULL,index_sha256 TEXT NOT NULL)");
  await query("INSERT INTO settlement_upgrade_0009 SELECT data_ref,manifest_key,printf('%064x',1) FROM data_versions");
  await apply();await apply();
  assert.deepEqual(await query("SELECT data_ref,manifest_key FROM data_versions ORDER BY data_ref"),retained);
  assert.equal((await query("SELECT name FROM d1_migrations")).length,10);
  const batches="0011_research_batches.sql";
  await query("INSERT INTO research_events VALUES('pending-0011','experiment.finished','owner','request-11','experiment-11','failed',NULL,123,NULL)");
  const eventsBefore=await query("SELECT event_id,experiment_id,state,next_delivery,delivered_at FROM research_events ORDER BY event_id");
  await invoke("export","DB","--output","before-batches.sql");
  assert.match(await readFile(path.join(dir,"before-batches.sql"),"utf8"),/pending-0011/);
  await install(batches);
  await assert.rejects(apply,error=>(error.stdout+error.stderr).includes("all_memberships_certified"));
  await query("CREATE TABLE membership_upgrade_0010(data_ref TEXT PRIMARY KEY,manifest_key TEXT NOT NULL,index_sha256 TEXT NOT NULL)");
  await query("INSERT INTO membership_upgrade_0010 SELECT data_ref,manifest_key,printf('%064x',1) FROM data_versions");
  await writeFile(path.join(migrations,batches),(await readFile(new URL(batches,source),"utf8"))+"\nDROP TABLE deliberately_missing;\n");
  await assert.rejects(apply,error=>(error.stdout+error.stderr).includes("deliberately_missing"));
  assert.deepEqual(await query("SELECT event_id,experiment_id,state,next_delivery,delivered_at FROM research_events ORDER BY event_id"),eventsBefore);
  assert.equal((await query("SELECT name FROM pragma_table_info('research_events') WHERE name='batch_id'")).length,0);
  await install(batches);
  await apply();await apply();
  assert.equal((await query("SELECT name FROM d1_migrations")).length,11);
  assert.deepEqual(await query("SELECT event_id,experiment_id,state,next_delivery,delivered_at FROM research_events ORDER BY event_id"),eventsBefore);

  const tracking="0012_forward_tests.sql";
  await query("INSERT INTO published_results VALUES ('prior-track','owner','forward_test','prior','Tracked','2025-01-01','prior/manifest.json')");
  await query("INSERT INTO report_evidence(evidence_ref,result_ref,table_name,availability,object_key) VALUES ('old-event','prior-track','execution_events','available','prior/events')");
  await invoke("export","DB","--output","before-tracking.sql");
  assert.match(await readFile(path.join(dir,"before-tracking.sql"),"utf8"),/data_versions/);
  await install(tracking);
  await assert.rejects(apply,error=>(error.stdout+error.stderr).includes("all_forward_inputs_certified"));
  await query("CREATE TABLE forward_upgrade_0011(data_ref TEXT PRIMARY KEY,manifest_key TEXT NOT NULL,index_sha256 TEXT NOT NULL)");
  await query("INSERT INTO forward_upgrade_0011 SELECT data_ref,manifest_key,printf('%064x',1) FROM data_versions");
  await writeFile(path.join(migrations,tracking),(await readFile(new URL(tracking,source),"utf8"))+"\nDROP TABLE deliberately_missing;\n");
  await assert.rejects(apply,error=>(error.stdout+error.stderr).includes("deliberately_missing"));
  assert.equal((await query("SELECT name FROM sqlite_master WHERE name='forward_tests'")).length,0);
  await install(tracking);await apply();await apply();
  assert.equal((await query("SELECT name FROM d1_migrations")).length,12);
  assert.deepEqual(await query("SELECT series FROM tracking_report_segments WHERE result_ref=\u0027prior-track\u0027"),[{series:"report/prior-track"}]);
  assert.deepEqual(await query("SELECT expires_at FROM report_evidence WHERE evidence_ref=\u0027old-event\u0027"),[{expires_at:null}]);
  assert.deepEqual(await query("SELECT data_ref,manifest_key FROM data_versions ORDER BY data_ref"),retained);

  const recovery="0013_storage_recovery.sql";
  await invoke("export","DB","--output","before-reconciliation.sql");
  assert.match(await readFile(path.join(dir,"before-reconciliation.sql"),"utf8"),/prior-track/);
  await writeFile(path.join(migrations,recovery),(await readFile(new URL(recovery,source),"utf8"))+"\nDROP TABLE deliberately_missing;\n");
  await assert.rejects(apply,error=>(error.stdout+error.stderr).includes("deliberately_missing"));
  assert.equal((await query("SELECT name FROM sqlite_master WHERE name='restored_requests'")).length,0);
  await install(recovery);await apply();await apply();
  assert.equal((await query("SELECT name FROM d1_migrations")).length,13);
  assert.deepEqual(await query("SELECT data_ref,manifest_key FROM data_versions ORDER BY data_ref"),retained);
  const imported="0014_retained_research.sql";
  await invoke("export","DB","--output","before-retained.sql");
  await writeFile(path.join(migrations,imported),(await readFile(new URL(imported,source),"utf8"))+"\nDROP TABLE deliberately_missing;\n");
  await assert.rejects(apply,error=>(error.stdout+error.stderr).includes("deliberately_missing"));
  assert.equal((await query("SELECT name FROM sqlite_master WHERE name='retained_workspace_import'")).length,0);
  await install(imported);await apply();await apply();
  assert.equal((await query("SELECT name FROM d1_migrations ORDER BY id DESC LIMIT 1"))[0].name,imported);
  assert.deepEqual(await query("SELECT data_ref,manifest_key FROM data_versions ORDER BY data_ref"),retained);
  const roles = "0015_compute_node_roles.sql";
  const digest = "a".repeat(64);
  await query(`INSERT INTO compute_nodes(node_id,token_sha256) VALUES ('retained-node','${digest}')`);
  await invoke("export", "DB", "--output", "before-node-roles.sql");
  assert.ok((await readFile(path.join(dir, "before-node-roles.sql"), "utf8")).includes(digest));
  await writeFile(path.join(migrations, roles), (await readFile(new URL(roles, source), "utf8")) + "\nDROP TABLE deliberately_missing;\n");
  await assert.rejects(apply, error => (error.stdout + error.stderr).includes("deliberately_missing"));
  assert.equal((await query("SELECT name FROM d1_migrations ORDER BY id DESC LIMIT 1"))[0].name, imported);
  assert.deepEqual(await query("SELECT name FROM pragma_table_info('compute_nodes') WHERE name='role'"), []);
  await install(roles);
  await apply();
  await apply();
  assert.deepEqual(await query("SELECT token_sha256,role FROM compute_nodes WHERE node_id='retained-node'"), [{token_sha256: digest, role: null}]);
  assert.equal((await query("SELECT count(*) n FROM d1_migrations WHERE name='0015_compute_node_roles.sql'"))[0].n, 1);
  assert.deepEqual(await query("SELECT data_ref,manifest_key FROM data_versions ORDER BY data_ref"), retained);
});

test("receipt migration preserves published inventories and queued requests and rejects active legacy leases",async t=>{
  const {dir,invoke,apply,query,install}=await migrationHarness(t);
  const roles="0015_compute_node_roles.sql";
  const receipts="0016_dataset_publication_receipts.sql";
  const digest="a".repeat(64);
  for(const name of (await readdir(source)).sort()){
    if(name.endsWith(".sql") && name<=roles) await install(name);
  }
  await apply();
  await query("INSERT INTO data_versions VALUES('D1','catalog','fixture/data.json','2025-09-01')");
  const retained=await query("SELECT data_ref,manifest_key FROM data_versions ORDER BY data_ref");
  await query(`INSERT INTO dataset_refreshes(idempotency_key,as_of,requested_by,status,lease_id,lease_expires,verified_pages)
    VALUES ('old-running','2025-09-01T10:00:00Z','test-user','running','old-lease',unixepoch()+600,1),
           ('queued','2025-09-01T10:00:00Z','test-user','accepted',NULL,NULL,0),
           ('published','2025-09-01T10:00:00Z','test-user','running','published-lease',0,1)`);
  await query(`UPDATE dataset_refreshes SET status='succeeded',outcome='published',
    published_ref=(SELECT data_ref FROM data_versions ORDER BY data_ref LIMIT 1),release_sha256='${digest}'
    WHERE idempotency_key='published'`);
  await query("INSERT INTO dataset_inventory_members VALUES ('old-lease','data/old',1)");
  const inventories=await query("SELECT * FROM dataset_inventories ORDER BY data_ref");
  assert.ok(inventories.some(row=>row.lease_id==="published-lease"&&row.release_sha256===digest));
  await invoke("export","DB","--output","before-publication-receipts.sql");
  assert.match(await readFile(path.join(dir,"before-publication-receipts.sql"),"utf8"),/old-lease/);
  await install(receipts);
  await assert.rejects(apply,error=>(error.stdout+error.stderr).includes("no_active_legacy_leases"));
  assert.equal((await query("SELECT name FROM d1_migrations ORDER BY id DESC LIMIT 1"))[0].name,roles);
  assert.equal((await query("SELECT object_key FROM dataset_inventory_members WHERE lease_id='old-lease'"))[0].object_key,"data/old");
  assert.deepEqual(await query("SELECT name FROM sqlite_master WHERE name='dataset_publication_upgrade_guard'"),[]);
  await query("UPDATE dataset_refreshes SET lease_expires=0 WHERE idempotency_key='old-running'");
  await apply();
  await apply();
  assert.equal((await query("SELECT name FROM d1_migrations ORDER BY id DESC LIMIT 1"))[0].name,receipts);
  assert.deepEqual(await query("SELECT name FROM sqlite_master WHERE name='dataset_inventory_members'"),[]);
  assert.deepEqual(await query("SELECT name FROM pragma_table_info('dataset_refreshes') WHERE name='verified_pages'"),[]);
  assert.deepEqual(await query("SELECT data_ref,manifest_key FROM data_versions ORDER BY data_ref"),retained);
  assert.deepEqual(await query("SELECT * FROM dataset_inventories ORDER BY data_ref"),inventories);
  assert.deepEqual(await query("SELECT status FROM dataset_refreshes WHERE idempotency_key='queued'"),[{status:"accepted"}]);
});

test("historical report deadline upgrade leaves daily tracking alone and requires drained experiments",async t=>{
  const {dir,migrations,invoke,apply,query,install}=await migrationHarness(t);
  const target="0017_historical_report_retention.sql";
  for(const name of (await readdir(source)).filter(name=>name.endsWith(".sql") && name<target).sort()){
    await install(name);
  }
  await apply();
  await query("INSERT INTO researchers(id,workos_subject) VALUES ('owner','retention-user')");
  await query("INSERT INTO research_folders(researcher_id,id,name,kind) VALUES ('owner','folder_default','Default','default')");
  await query("INSERT INTO data_versions VALUES ('data','catalog','fixture/data.json','2025-09-01')");
  await query(`INSERT INTO experiments (experiment_id,researcher_id,request_id,request_hash,data_ref,folder_id,
    kind,name,plan_ref,frozen_json,total_sessions,quota_day,created_at)
    VALUES ('pending','owner','request','hash','data','folder_default','factor_evaluation',
    'Pending','plan','{}',1,'2025-09-01','2025-09-01T00:00:00.000Z')`);
  await query(`INSERT INTO published_results VALUES
    ('backtest','owner','experiment','old','Backtest','2025-09-01T00:00:00.000Z','fixture/backtest.json'),
    ('tracking','owner','forward_test','track','Track','2025-09-01T00:00:00.000Z','fixture/tracking.json')`);
  await query(`INSERT INTO report_evidence(evidence_ref,result_ref,table_name,availability,expires_at,object_key)
    VALUES ('historical-events','backtest','execution_events','available','2025-09-12T00:00:00.000Z','events/backtest.json'),
           ('tracking-events','tracking','execution_events','available','2025-09-13T00:00:00.000Z','events/tracking.json')`);
  await invoke("export","DB","--output","before-historical-report.sql");
  assert.match(await readFile(path.join(dir,"before-historical-report.sql"),"utf8"),/2025-09-12/);
  await install(target);
  await assert.rejects(apply,error=>(error.stdout+error.stderr).includes("no_pending_experiments"));
  const evidence=()=>query("SELECT evidence_ref,expires_at,object_key FROM report_evidence ORDER BY evidence_ref");
  const original=await evidence();
  assert.equal(original[0].expires_at,"2025-09-12T00:00:00.000Z");
  await query("UPDATE experiments SET state='cancelled' WHERE experiment_id='pending'");
  const script=await readFile(new URL(target,source),"utf8");
  await writeFile(path.join(migrations,target),script+"\nDROP TABLE deliberately_missing;\n");
  await assert.rejects(apply,error=>(error.stdout+error.stderr).includes("deliberately_missing"));
  assert.deepEqual(await evidence(),original);
  await install(target);
  await apply();
  await apply();
  assert.deepEqual(await evidence(),[{...original[0],expires_at:"2025-09-08T00:00:00.000Z"},original[1]]);
  assert.equal((await query("SELECT name FROM d1_migrations ORDER BY id DESC LIMIT 1"))[0].name,target);
});

test("tracking directory upgrade freezes existing and future names and preserves the source on rollback",async t=>{
  const {dir,migrations,invoke,apply,query,install}=await migrationHarness(t);
  const target="0018_tracking_directory.sql";
  const previous=(await readdir(source)).filter(name=>name.endsWith(".sql")&&name<target).sort();
  for(const name of previous)await install(name);
  await apply();
  await query("INSERT INTO researchers(id,workos_subject) VALUES('owner','researcher')");
  await query("INSERT INTO research_folders(researcher_id,id,name,kind) VALUES('owner','folder_default','默认','default')");
  await query("INSERT INTO data_versions VALUES('D1','catalog','fixture/data.json','2025-01-01')");
  await query("INSERT INTO published_results VALUES('R','owner','experiment','E','低波动组合','2025-01-02','fixture/r.json')");
  await query(`INSERT INTO experiments(experiment_id,researcher_id,request_id,request_hash,data_ref,folder_id,kind,name,plan_ref,frozen_json,total_sessions,quota_day,created_at,state,result_ref)
    VALUES('E','owner','start-e','hash','D1','folder_default','strategy_backtest','低波动组合','P','{}',1,'2025-01-02','2025-01-02','succeeded','R')`);
  const insert=(id,ref)=>query(`INSERT INTO forward_tests(id,researcher_id,registered_at,first_session,data_source_ref,start_key,plan_ref,frozen_json,source_scopes,state)
    VALUES('${id}','owner','2025-01-03','2025-01-03','cn_a_daily','${id}','${ref}','{"plan":{"task":{"strategy":{"policy":{"kind":"top_k_equal_weight","k":10}}}}}','[]','active')`);
  await insert("A","P");
  await invoke("export","DB","--output","before-tracking-directory.sql");
  assert.match(await readFile(path.join(dir,"before-tracking-directory.sql"),"utf8"),/低波动组合/);
  const sql=await readFile(new URL(target,source),"utf8");
  await writeFile(path.join(migrations,target),sql+"\nDROP TABLE deliberately_missing;");
  await assert.rejects(apply,error=>(error.stdout+error.stderr).includes("deliberately_missing"));
  assert.equal((await query("SELECT name FROM d1_migrations ORDER BY id DESC LIMIT 1"))[0].name,previous.at(-1));
  assert.deepEqual(await query("SELECT name FROM sqlite_master WHERE name='forward_names'"),[]);
  assert.deepEqual(await query("SELECT id FROM forward_tests"),[{id:"A"}]);
  await install(target);await apply();await apply();
  await query("UPDATE experiments SET name='后来修改的名称' WHERE experiment_id='E'");
  await insert("B","P");await insert("C","OTHER");
  assert.deepEqual(await query("SELECT * FROM forward_names ORDER BY track_id"),[
    {track_id:"A",name:"低波动组合"},{track_id:"B",name:"后来修改的名称"},{track_id:"C",name:"前 10 名等权组合"}]);
  assert.deepEqual(await query("SELECT count(*) n FROM d1_migrations WHERE name='0018_tracking_directory.sql'"),[{n:1}]);
});
