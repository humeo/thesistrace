import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { sessionEncryption } from "@workos/authkit-session";
import { generateKeyPair, exportJWK, SignJWT } from "jose";
import { getPlatformProxy } from "wrangler";
import app from "../index.mjs";
import { loadMomentumReport, publishMomentumFixture } from "./momentum-fixture.mjs";

const origin = "https://product.example";
const issuer = "https://tenant.authkit.app";
const sessionIssuer = "https://api.workos.com";

test("an AuthKit session and an independently authorized MCP client read the same published version", async t => {
  const platform = await getPlatformProxy({
    configPath: fileURLToPath(new URL("../../wrangler.jsonc", import.meta.url)),
    envFiles: [],
    persist: false,
    remoteBindings: false,
  });
  t.after(() => platform.dispose());
  const env = { ...platform.env,
    THESISTRACE_PUBLIC_ORIGIN: origin,
    WORKOS_CLIENT_ID: "client_workspace",
    WORKOS_SESSION_ISSUER: sessionIssuer,
    WORKOS_CONNECT_ISSUER: issuer,
    WORKOS_CONNECT_CLIENT_ID: "first_party",
    WORKOS_CONNECT_CLIENT_SECRET: "test-introspection",
    WORKOS_COOKIE_PASSWORD: crypto.randomUUID(),
  };
  const ddl = await readFile(new URL("../../migrations/0001_research_workspace.sql", import.meta.url), "utf8");
  await env.DB.batch(ddl.split(";").map(s => s.trim()).filter(Boolean).map(s => env.DB.prepare(s)));

  const { privateKey, publicKey } = await generateKeyPair("RS256");
  const jwk = { ...await exportJWK(publicKey), alg: "RS256", kid: "fixture" };
  let active = true;
  const clientId = "research_assistant";
  const subject = "user_researcher";
  const grants = new Map();
  t.mock.method(globalThis, "fetch", async (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    if (url.href === issuer + "/oauth2/jwks" || url.href === "https://api.workos.com/sso/jwks/client_workspace") {
      return Response.json({ keys: [jwk] });
    }
    if (url.href === issuer + "/oauth2/introspection") {
      assert.equal(init.body.get("client_secret"), env.WORKOS_CONNECT_CLIENT_SECRET);
      return Response.json({ active, iss: issuer, sub: grants.get(init.body.get("token")), client_id: clientId, token_type: "access_token" });
    }
    throw new Error("Unexpected external request: " + url.origin + url.pathname);
  });
  const signed = (claims, iss, aud, sub) => new SignJWT(claims).setIssuer(iss).setAudience(aud)
    .setSubject(sub).setIssuedAt().setExpirationTime("10m").setProtectedHeader({ alg: "RS256", kid: "fixture" }).sign(privateKey);
  const token = await signed({ sid: "session_one", auth_time: Math.floor(Date.now()/1000) }, sessionIssuer, env.WORKOS_CLIENT_ID, subject);
  const seal = await sessionEncryption.sealData({ user: { id: subject }, accessToken: token, refreshToken: "test" }, {
    password: env.WORKOS_COOKIE_PASSWORD, ttl: 0,
  });
  const headers = { Cookie: "__Host-thesistrace=" + encodeURIComponent(seal), Origin: origin };
  const rest = (path, opts = {}) => app.fetch(new Request(origin + path, { headers, ...opts }), env);
  const setup = await rest("/api/researcher/bootstrap", { method: "POST" });
  assert.equal(setup.status, 200, "first-party session must initialize the account");
  const account = await setup.json();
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
  async function clientFor(sub, scope, aud = origin + "/mcp") {
    const bearer = await signed({ client_id:clientId, scope },issuer,aud,sub);
    grants.set(bearer, sub);
    const transport = new StreamableHTTPClientTransport(new URL(origin + "/mcp"), {
      requestInit:{headers:{ Authorization: "Bearer " + bearer }},
      fetch: (url, opts) => app.fetch(new Request(url,opts), env),
    });
    const client = new Client({name:"research-client",version:"1"});
    await client.connect(transport);
    t.after(() => client.close());
    return client;
  }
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
  assert.equal((await call(await clientFor("user_other","research:read"),{result_ref:"R1"})).structuredContent.error.code,"NOT_FOUND");
  assert.equal((await call(await clientFor(subject,"tracking:read"),{result_ref:"R1"})).structuredContent.error.code,"FORBIDDEN");
  await assert.rejects(() => clientFor(subject,"research:read","https://other.example/mcp"));
  active = false;
  await assert.rejects(() => call(reader,{result_ref:"R1"}));
});
