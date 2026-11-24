import assert from "node:assert/strict";
import {mkdtemp,rm} from "node:fs/promises";
import {tmpdir} from "node:os";
import {join} from "node:path";
import { test } from "node:test";
import {fileURLToPath} from "node:url";
import { sessionEncryption } from "@workos/authkit-session";
import {exportJWK,generateKeyPair,SignJWT} from "jose";
import {createTestHarness,unstable_readConfig} from "wrangler";
import { loadMomentumReport, publishMomentumFixture } from "./momentum-fixture.mjs";
import { workspaceClient } from "./workspace-client.mjs";
import {seedReaderBoundaries,verifyReaderBoundaries} from "./reader-qualification.mjs";
import {createDelegateVerifier} from "../identity.mjs";

test("an AuthKit session and an independently authorized MCP client read the same published version", async t => {
  const { env, origin, rest, subject, account, clientFor, signed, sessionIssuer, revoke } = await workspaceClient(t);
  const wrongClient = await signed({ sid: "other_app", auth_time: Math.floor(Date.now()/1000) },
    sessionIssuer, "client_other", subject);
  const wrongSession = await sessionEncryption.sealData({
    user: { id: subject }, accessToken: wrongClient, refreshToken: "test",
  }, { password: env.WORKOS_COOKIE_PASSWORD, ttl: 0 });
  const badAudience = await rest("/api/experiments", { headers: { Cookie: "__Host-thesistrace=" + encodeURIComponent(wrongSession) } });
  assert.equal(badAudience.status, 401);
  assert.deepEqual(await (await rest("/api/researcher/bootstrap", {method:"POST"})).json(), account);
  const fixture = await loadMomentumReport();
  const { manifest, daily: page } = fixture;
  await publishMomentumFixture(env, account.researcher_id, fixture);
  const defaultTable = manifest.tables[0].name;
  const summary = await (await rest("/api/results/R1/tables/" + defaultTable)).json();
  assert.equal(summary.rows[0].values.value.toFixed(6), "0.997330");
  assert.deepEqual(await (await rest("/api/results/R1")).json(), manifest);
  assert.equal((await (await rest("/api/experiments")).json()).items[0].experiment_id, "E1");

  const discovery = await rest("/.well-known/oauth-protected-resource/mcp");
  assert.equal((await discovery.json()).resource, origin + "/mcp");
  assert.equal((await rest("/mcp",{method:"POST"})).status,401, "MCP requires its own bearer even with an owner cookie");
  const reader = await clientFor(subject, "research:read");
  const call = (client,args) => client.callTool({name:"read_result",arguments:args});
  assert.deepEqual((await call(reader,{result_ref:"R1"})).structuredContent,manifest);
  assert.deepEqual((await call(reader, {result_ref: "R1", table: defaultTable})).structuredContent, summary);
  const dailyArgs = { result_ref: "R1", table: page.table };
  const defaultDaily = await (await rest("/api/results/R1/tables/factor_daily_stats")).json();
  assert.deepEqual((await call(reader, dailyArgs)).structuredContent, defaultDaily);
  assert.deepEqual(defaultDaily.rows.map(row => row.values.horizon_sessions), Array(7).fill(5));
  assert.equal(defaultDaily.rows[1].values.reason, "sample_insufficient");
  const select = page.columns.map(col => col.name);
  const args = {result_ref:"R1",table:page.table,select};
  const fromMcp = (await call(reader,args)).structuredContent;
  const params = new URLSearchParams(select.map(col => ["select",col]));
  const fromRest = await (await rest("/api/results/R1/tables/factor_daily_stats?" + params)).json();
  assert.deepEqual(fromMcp,fromRest);
  assert.deepEqual(fromMcp.rows,page.rows);
  const admissibleCommand=await seedReaderBoundaries(env,account.researcher_id);
  await verifyReaderBoundaries(reader,env,admissibleCommand);
  const foreignOwner=await clientFor("user_qualification_other_owner","research:read");
  const tracker=await clientFor(subject,"tracking:read");
  for (const [allowed,result_ref] of [[foreignOwner,"R2"],[tracker,"FR16"]]) {
    const response=await call(allowed,{result_ref,table:"portfolio_summary"});
    assert.equal(response.isError,false);
    assert.equal(response.structuredContent.rows[0].values.value,0);
  }
  const writer=await clientFor(subject,"research:execute");
  const admitted=await writer.callTool({name:"run_experiment",arguments:admissibleCommand});
  assert.equal(admitted.isError,false);
  assert.ok(admitted.structuredContent.experiment_id);
  assert.equal((await call(await clientFor("user_other","research:read"),{result_ref:"R1"})).structuredContent.error.code,"NOT_FOUND");
  assert.equal((await call(await clientFor(subject,"tracking:read"),{result_ref:"R1"})).structuredContent.error.code,"FORBIDDEN");
  await assert.rejects(() => clientFor(subject,"research:read","https://other.example/mcp"));
  revoke();
  await assert.rejects(() => call(reader,{result_ref:"R1"}));
});

test("an unexpected MCP authorization failure leaves a redacted operational diagnostic", async t => {
  const {env,rest,origin,signed,subject}=await workspaceClient(t);
  const token=await signed({client_id:"research_assistant",scope:"research:read"},
    env.WORKOS_CONNECT_ISSUER,origin+"/mcp",subject);
  const fixtureFetch=globalThis.fetch;
  const privateDetail="sensitive fixture detail\n    at private marker:1234:5678";
  t.mock.method(globalThis,"fetch",async (input,init)=>{
    if(new URL(input instanceof Request ? input.url : input).pathname==="/oauth2/introspection"){
      throw new TypeError(privateDetail);
    }
    return fixtureFetch(input,init);
  });
  await assert.rejects(createDelegateVerifier(env)("Bearer "+token),{
    name:"TypeError",message:privateDetail,
  });
  const log=t.mock.method(console,"error",()=>{});
  const response=await rest("/mcp",{method:"POST",headers:{Authorization:"Bearer "+token}});
  assert.equal(response.status,503);
  assert.equal((await response.json()).error.code,"TEMPORARILY_UNAVAILABLE");
  const diagnostic=log.mock.calls.find(call=>call.arguments[0]==="Unexpected MCP gateway error");
  assert.ok(diagnostic);
  assert.deepEqual(diagnostic.arguments[1],{stage:"token_introspection",type:"TypeError"});
  assert.ok(!JSON.stringify(diagnostic.arguments).includes(token));
  env.RECOVERY={get:async()=>{throw new SyntaxError(privateDetail);}};
  assert.equal((await rest("/mcp",{method:"POST",headers:{Authorization:"Bearer "+token}})).status,503);
  assert.deepEqual(log.mock.calls.at(-1).arguments[1],{stage:"recovery",type:"SyntaxError"});
  assert.doesNotMatch(JSON.stringify(log.mock.calls.map(call=>call.arguments)),/sensitive fixture detail|1234:5678/);
});

test("Workerd introspects a valid bearer and rejects an upstream redirect",async t=>{
  const {compatibility_date,compatibility_flags}=unstable_readConfig({
    config:fileURLToPath(new URL("../../wrangler.jsonc",import.meta.url)),
  });
  const issuer="https://workos-fixture.invalid";
  const origin="https://workspace-fixture.invalid";
  const destination="https://redirect-fixture.invalid/";
  const subject="user_fixture";
  const gatewayClientId="client_gateway";
  const gatewayClientSecret="fixture-secret";
  const clientId="client_reader";
  const {privateKey,publicKey}=await generateKeyPair("RS256");
  const jwk={...await exportJWK(publicKey),alg:"RS256",kid:"fixture"};
  const token=await new SignJWT({scope:"research:read",client_id:clientId})
    .setProtectedHeader({alg:"RS256",kid:jwk.kid}).setIssuer(issuer)
    .setAudience(origin+"/mcp").setSubject(subject).setExpirationTime("5m").sign(privateKey);
  const grant={active:true,token_type:"access_token",iss:issuer,sub:subject,client_id:clientId};
  const introspected=new Set();
  let destinationRequests=0;
  let redirect=false;
  // Wrangler forwards outbound requests to the host after Workerd handles fetch options.
  t.mock.method(globalThis,"fetch",async (input,request)=>{
    if(input===issuer+"/oauth2/jwks")return Response.json({keys:[jwk]});
    if(input===issuer+"/oauth2/introspection"){
      const form=new URLSearchParams(await request.text());
      assert.equal(request.method,"POST");
      assert.ok(form.get("token")===token,"introspection must submit the presented bearer");
      assert.ok(form.get("client_id")===gatewayClientId &&
        form.get("client_secret")===gatewayClientSecret,"introspection must use the gateway client");
      introspected.add(redirect ? "redirected" : "accepted");
      return redirect ? Response.redirect(destination,307) : Response.json(grant);
    }
    if(input===destination){
      destinationRequests++;
      return Response.json(grant);
    }
    throw new Error("Unexpected outbound fixture request");
  });
  const root=await mkdtemp(join(tmpdir(),"thesistrace-workerd-"));
  const harness=createTestHarness({root,workers:[{config:{
    name:"workos-introspection-acceptance",
    main:fileURLToPath(new URL("./workos-introspection-worker-fixture.mjs",import.meta.url)),
    compatibility_date,compatibility_flags,
    vars:{
      THESISTRACE_PUBLIC_ORIGIN:origin,WORKOS_CONNECT_ISSUER:issuer,
      WORKOS_CONNECT_CLIENT_ID:gatewayClientId,WORKOS_CONNECT_CLIENT_SECRET:gatewayClientSecret,
    },
  }}]});
  t.after(async ()=>{
    try{await harness.close();}
    finally{await rm(root,{recursive:true,force:true});}
  });
  await harness.listen();
  const worker=harness.getWorker();
  const requestOptions={headers:{Authorization:"Bearer "+token}};
  const accepted=await worker.fetch(origin,requestOptions);
  assert.equal(accepted.status,200,await accepted.clone().text());
  assert.deepEqual(await accepted.json(),{subject,scopes:["research:read"]});
  redirect=true;
  const redirected=await worker.fetch(origin,requestOptions);
  assert.equal(redirected.status,503);
  assert.deepEqual(await redirected.json(),{error:"TEMPORARILY_UNAVAILABLE",stage:"token_introspection"});
  assert.deepEqual(introspected,new Set(["accepted","redirected"]));
  assert.equal(destinationRequests,0);
});
