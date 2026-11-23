import assert from "node:assert/strict";
import {test} from "node:test";
import {publishRunFixture} from "./admission-fixture.mjs";
import {workspaceClient} from "./workspace-client.mjs";

test("preflight and admission use the same momentum expression, cutoff, lookback and snapshot",async t=>{
  const {rest,clientFor,subject,env}=await workspaceClient(t);
  const {input}=await publishRunFixture(env);
  delete input.run.data_ref;
  const reader=await clientFor(subject,"research:read");
  const preview={plan:input.plan,context:{mode:"historical",run:input.run}};
  const validate=body=>rest("/api/research-plans/validate",{method:"POST",body:JSON.stringify(body)});
  const response=await validate(preview);
  assert.equal(response.status,200);
  const value=await response.json();
  const fromMcp=await reader.callTool({name:"validate_plan",arguments:preview});
  assert.deepEqual(fromMcp.structuredContent,value);
  assert.equal(value.valid,true);
  assert.equal(value.warmup_sessions,20);
  assert.equal(value.last_label_matures_at,"2025-09-17T09:30:00+08:00");
  assert.deepEqual(value.dependencies,[
    {stage:"signal",fields:["close"],rule_refs:["top300"]},
    {stage:"label",fields:["adjusted_open"],rule_refs:[]},
  ]);
  assert.equal(value.estimate.sessions,27);
  assert.equal(await env.DB.prepare("SELECT count(*) AS n FROM experiments").first("n"),0);
  const post=body=>rest("/api/experiments",{method:"POST",body:JSON.stringify(body)});
  const accepted=await post({...input,expected_compile_hash:value.compile_hash});
  assert.equal(accepted.status,202,await accepted.clone().text());
  const changed=structuredClone(preview);
  changed.plan.task.signal.expression="rank(pct_change(close, 10))";
  const conflict=await post({...input,request_id:"changed-expression",plan:changed.plan,expected_compile_hash:value.compile_hash});
  assert.equal((await conflict.json()).error.code,"COMPILE_HASH_MISMATCH");
  changed.plan.task.signal.expression="rank(pct_change(close, 250))";
  const invalid=await validate(changed);
  assert.equal(invalid.status,200);
  const issues=await invalid.json();
  assert.equal(issues.valid,false);
  assert.match(issues.issues[0].path,/decision_from$/);
  const bad=await post({...input,request_id:"too-short",plan:changed.plan});
  assert.equal(bad.status,422);
  const draft={plan:{task:{signal:{expression:"rank(pct_change(close,20))"}}},context:{mode:"draft"}};
  assert.deepEqual(await (await validate(draft)).json(),{valid:true,scope:"draft",issues:[]});
  draft.plan.task.signal.expression="pct_change(close,0)";
  assert.equal((await (await validate(draft)).json()).valid,false);
});
