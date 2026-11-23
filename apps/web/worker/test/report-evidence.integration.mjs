import assert from "node:assert/strict";
import {test} from "node:test";
import {workspaceClient} from "./workspace-client.mjs";
import {loadMomentumReport,publishMomentumFixture} from "./momentum-fixture.mjs";
import contract from "../../../core/src/thesistrace/research-api.schema.json" with {type:"json"};
import {purgeExpiredSamples} from "../reports.mjs";
import {execFile} from "node:child_process";
import {promisify} from "node:util";
import {mkdtemp,readFile,rm} from "node:fs/promises";
import {tmpdir} from "node:os";
import path from "node:path";
import {fileURLToPath} from "node:url";

test("an immutable report page survives a newer publication, with access checked on each continuation",async t=>{
  const {env,account,subject,rest,clientFor,revoke}=await workspaceClient(t);
  const fixture=await loadMomentumReport();
  await publishMomentumFixture(env,account.researcher_id,fixture);
  const client=await clientFor(subject,"research:read");
  const args={result_ref:"R1",table:"factor_daily_stats",select:["session","rank_ic"],limit:2,where:{horizon_sessions:5}};
  const first=(await client.callTool({name:"read_result",arguments:args})).structuredContent;
  assert.equal(first.rows.length,2);
  assert.ok(first.next_cursor);
  const newer=structuredClone(fixture);
  for(const file of [newer.manifest,newer.daily,newer.summary])file.result_ref="new-version";
  await publishMomentumFixture(env,account.researcher_id,newer);
  const next=await rest("/api/results/R1/tables/factor_daily_stats?"+new URLSearchParams([
    ["select","session"],["select","rank_ic"],["limit","2"],["where",JSON.stringify(args.where)],["cursor",first.next_cursor]]));
  assert.equal(next.status,200);
  const second=await next.json();
  assert.equal(second.result_ref,"R1");
  assert.equal(second.rows[0].values.session,fixture.daily.rows[2].values.session);
  const mismatched=(await client.callTool({name:"read_result",arguments:{...args,result_ref:"new-version",cursor:first.next_cursor}}));
  assert.equal(mismatched.structuredContent.error.code,"INVALID_INPUT");
  revoke();
  await assert.rejects(client.callTool({name:"read_result",arguments:{...args,cursor:first.next_cursor}}));
});

test("factor samples expire at the completion deadline while the original report stays accessible",async t=>{
  const {env,account,subject,rest,clientFor}=await workspaceClient(t);
  const fixture=await loadMomentumReport();
  const spec=contract["x-tools"].read_result["x-examples"][0].result.tables.find(t=>t.name==="factor_samples");
  const name=spec.name,ref="samples-tested";
  const stage="2020-01-01T00:00:00Z",completed=new Date().toISOString();
  fixture.manifest.tables.push({...spec,evidence_ref:ref,expires_at:stage,availability:"available"});
  fixture.manifest.published_at=completed;
  await publishMomentumFixture(env,account.researcher_id,fixture);
  const key="qualification/R1/samples";
  const doc=await (await env.REPORTS.get("qualification/R1/manifest")).json();
  doc.table_files[name]=key;
  const values=["A01","A02","A03"].map((asset,i)=>({values:{session:"2025-09-01",asset,horizon_sessions:5,
    score:i,forward_return:null,label_status:"not_mature",reason:null}}));
  const stored=await env.REPORTS.put(key,JSON.stringify({table:name,result_ref:"R1",rows:values,next_cursor:null}));
  doc.files[name]={bytes:stored.size,etag:stored.etag};
  await env.REPORTS.put("qualification/R1/manifest",JSON.stringify(doc));
  await env.DB.prepare("INSERT INTO report_evidence(evidence_ref,result_ref,table_name,availability,expires_at,object_key) VALUES(?,'R1',?,'available',?,?)")
    .bind(ref,name,new Date(Date.parse(completed)+7*86400000).toISOString(),key).run();
  const reader=await clientFor(subject,"research:read");
  const scope=await clientFor(subject,"tracking:read");
  const args={evidence_ref:ref,select:["asset","score"],limit:1};
  const first=(await reader.callTool({name:"read_evidence",arguments:args})).structuredContent;
  assert.deepEqual(first.rows[0].values,{asset:"A01",score:0});
  assert.ok(first.next_cursor);
  assert.equal((await scope.callTool({name:"read_evidence",arguments:args})).structuredContent.error.code,"FORBIDDEN");
  if(process.env.THESISTRACE_TEST_DESKTOP==="1"){
    const {checkEvidenceDesktop}=await import("./workspace-desktop.mjs");
    await checkEvidenceDesktop(t,rest,"R1");
  }
  await env.DB.prepare("UPDATE report_evidence SET expires_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE evidence_ref=?").bind(ref).run();
  const expired=(await reader.callTool({name:"read_evidence",arguments:{...args,cursor:first.next_cursor}})).structuredContent;
  assert.deepEqual([expired.availability,expired.rows,expired.next_cursor],["expired",[],null]);
  const wrong=await reader.callTool({name:"read_evidence",arguments:{...args,where:{asset:"A02"},cursor:first.next_cursor}});
  assert.equal(wrong.structuredContent.error.code,"INVALID_INPUT");
  assert.ok(await env.REPORTS.head(key));
  assert.equal((await (await rest("/api/evidence/"+ref)).json()).availability,"expired");
  const manifest=await (await rest("/api/results/R1")).json();
  assert.equal(manifest.tables.find(t=>t.name===name).availability,"expired");
  assert.equal((await rest("/api/results/R1/tables/factor_summary")).status,200);
  await purgeExpiredSamples(env);
  assert.equal(await env.REPORTS.head(key),null);
  assert.equal((await (await rest("/api/evidence/"+ref)).json()).availability,"expired");
  assert.equal((await rest("/api/results/R1/tables/factor_summary")).status,200);
});

for(const format of ["current","retained"])test(format+" report narrows a date and asset query to bounded R2 ranges with compute offline",async t=>{
  const {env,account,rest}=await workspaceClient(t);
  const root=fileURLToPath(new URL("../../../../",import.meta.url));
  const dir=await mkdtemp(path.join(tmpdir(),"published-score-range-"));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  await promisify(execFile)("uv",["run","--project","apps/core","python","apps/core/tests/acceptance/prepare_cloud_report_table.py",dir,format],
    {cwd:root,env:{...process.env,PYTHONPATH:path.join(root,"apps/core/src")}});
  const {file,last}=JSON.parse(await readFile(path.join(dir,"receipt.json"),"utf8"));
  assert.ok(file.row_index.groups.length>1);
  const fixture=await loadMomentumReport();
  await publishMomentumFixture(env,account.researcher_id,fixture);
  const bucket=env.REPORTS;
  const recordKey="qualification/R1/manifest";
  const envelope=await (await bucket.get(recordKey)).json();
  const info=contract["x-tools"].read_result["x-examples"][0].result.tables.find(t=>t.name==="factor_samples");
  const expiry=new Date(Date.now()+86400000).toISOString();
  envelope.manifest.tables.push({...info,evidence_ref:"scores",availability:"available",expires_at:expiry});
  const key="factor_samples.json",indexKey=file.row_index.key;
  envelope.table_files.factor_samples=key;
  envelope.files.factor_samples=file;
  for(const name of [key,indexKey])await bucket.put(name,await readFile(path.join(dir,name)));
  await bucket.put(recordKey,JSON.stringify(envelope));
  await env.DB.prepare("INSERT INTO report_evidence(evidence_ref,result_ref,table_name,availability,expires_at,object_key) VALUES('scores','R1','factor_samples','available',?,?)")
    .bind(expiry,key).run();
  const measured=[];
  env.REPORTS={async get(name,options){
    const obj=await bucket.get(name,options);
    measured.push({name,offset:options?.range?.offset,bytes:obj.range?.length??obj.size});
    return obj;
  }};
  const query=new URLSearchParams([["select","score"],["where",JSON.stringify({session:last,asset:"A239"})]]);
  const response=await rest("/api/evidence/scores?"+query);
  assert.equal(response.status,200,await response.clone().text());
  const result=await response.json();
  assert.deepEqual(result.rows,[{values:{score:239}}]);
  const indices=measured.filter(r=>r.name===indexKey);
  assert.ok(indices.every(read=>read.offset>0));
  assert.ok(indices.reduce((sum,read)=>sum+read.bytes,0)<file.row_index.bytes/2);
  const bytes=measured.filter(r=>r.name===key).reduce((sum,part)=>sum+part.bytes,0);
  assert.ok(bytes>0 && bytes<file.bytes/20);
  console.log("Published score range",JSON.stringify({table_bytes:file.bytes,reads:measured}));
});
