import assert from "node:assert/strict";
import {test} from "node:test";
import {createHash} from "node:crypto";
import app from "../index.mjs";
import {workspaceClient} from "./workspace-client.mjs";
import {publishRunFixture} from "./admission-fixture.mjs";

test("a new experiment selects current data while a replay and a leased job keep the original snapshot",async t=>{
  const {env,rest,clientFor,subject}=await workspaceClient(t);
  const {input,manifest}=await publishRunFixture(env);
  delete input.run.data_ref;
  const client=await clientFor(subject,"research:read research:execute");
  const call=async (name,args)=>{
    const response=await client.callTool({name,arguments:args});
    assert.equal(response.isError,false,JSON.stringify(response.structuredContent));
    return response.structuredContent;
  };
  const idFor=async receipt=>(await call("get_experiment",{id:receipt.experiment_id})).run.data_ref;
  const viaRest=async command=>{
    const response=await rest("/api/experiments",{method:"POST",body:JSON.stringify(command)});
    assert.equal(response.status,202,await response.clone().text());
    return response.json();
  };
  const first=await viaRest(input);
  assert.equal(await idFor(first),"D1");
  const nodeToken=crypto.randomUUID();
  await env.DB.prepare("INSERT INTO compute_nodes VALUES (?,?)").bind("test-node",createHash("sha256").update(nodeToken).digest("hex")).run();
  const claim=async ()=>(await app.fetch(new Request("https://product.example/internal/compute/claim",{
    method:"POST",headers:{Authorization:"Bearer "+nodeToken}}),env)).json();
  const original=await claim();
  assert.equal(original.experiment_id,first.experiment_id);
  const version={...manifest,data_ref:"D2"};
  const key="data/D2/admission.json";
  await env.REPORTS.put(key,JSON.stringify(version));
  await env.DB.prepare("INSERT INTO data_versions VALUES(?,?,?,?)")
    .bind(version.data_ref,version.catalog_ref,key,new Date().toISOString()).run();
  assert.deepEqual(await call("run_experiment",input),{...first,replayed:true});
  const newRun={...input,request_id:"run-with-latest"};
  const second=await call("run_experiment",newRun);
  assert.notEqual(second.experiment_id,first.experiment_id);
  assert.equal(await idFor(second),"D2");
  assert.deepEqual(await viaRest(newRun),{...second,replayed:true});
  await env.DB.prepare("UPDATE experiments SET lease_expires=0 WHERE experiment_id=?").bind(first.experiment_id).run();
  const resumed=await claim();
  assert.equal(resumed.experiment_id,first.experiment_id);
  assert.notEqual(resumed.lease_id,original.lease_id);
  assert.equal(resumed.frozen.run.data_ref,"D1");
  assert.deepEqual(resumed.frozen,original.frozen);
  const pinned=await viaRest({...input,request_id:"explicit-D1",run:{...input.run,data_ref:"D1"}});
  assert.notEqual(pinned.experiment_id,first.experiment_id);
  assert.equal(await idFor(pinned),"D1");
  const partial={...version,data_ref:"D3",research_sessions:version.research_sessions.slice(-5)};
  const partialKey="data/D3/admission.json";
  await env.REPORTS.put(partialKey,JSON.stringify(partial));
  await env.DB.prepare("INSERT INTO data_versions VALUES(?,?,?,?)")
    .bind("D3",version.catalog_ref,partialKey,new Date().toISOString()).run();
  assert.equal(await idFor(await viaRest({...input,request_id:"newest-eligible"})),"D2");
});
