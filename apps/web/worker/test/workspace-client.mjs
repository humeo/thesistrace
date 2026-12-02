import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { applyMigrations } from "./apply-migrations.mjs";
import { fileURLToPath } from "node:url";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { sessionEncryption } from "@workos/authkit-session";
import { generateKeyPair, exportJWK, SignJWT } from "jose";
import { createTestHarness } from "wrangler";
import {fixtureDatasetBinding} from "./dataset-fixture-binding.mjs";
import app from "../index.mjs";

const origin = "https://product.example";
const issuer = "https://tenant.authkit.app";
const sessionIssuer = "https://api.workos.com";

export async function workspaceClient(t,bindings,initialize = env => applyMigrations(env.DB)) {
  if (!bindings) {
    const config = JSON.parse(readFileSync(new URL("../../wrangler.jsonc",import.meta.url),"utf8"));
    // API fixtures need the real Worker bindings. The desktop suite builds and serves the web assets.
    delete config.assets;
    delete config.env;
    const root = fileURLToPath(new URL("../../",import.meta.url));
    const platform = createTestHarness({root,workers:[{config}]});
    t.after(() => platform.close());
    await platform.listen();
    bindings = await platform.getWorker().getEnv();
  }
  const env = { ...bindings,
    THESISTRACE_PUBLIC_ORIGIN: origin,
    WORKOS_CLIENT_ID: "client_workspace",
    WORKOS_SESSION_ISSUER: sessionIssuer,
    WORKOS_CONNECT_ISSUER: issuer,
    WORKOS_CONNECT_CLIENT_ID: "first_party",
    WORKOS_CONNECT_CLIENT_SECRET: "test-introspection",
    WORKOS_COOKIE_PASSWORD: crypto.randomUUID(),
  };
  env.DATASETS=fixtureDatasetBinding(env.REPORTS);
  await initialize(env);

  const { privateKey, publicKey } = await generateKeyPair("RS256");
  const jwk = { ...await exportJWK(publicKey), alg: "RS256", kid: "fixture" };
  let active = true;
  const clientId = "research_assistant";
  const subject = "user_researcher";
  const grants = new Map(),tokens=new WeakMap(),revoked=new Set();
  t.mock.method(globalThis, "fetch", async (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    if (url.href === issuer + "/oauth2/jwks" || url.href === "https://api.workos.com/sso/jwks/client_workspace") {
      return Response.json({ keys: [jwk] });
    }
    if (url.href === issuer + "/oauth2/introspection") {
      assert.equal(init.body.get("client_secret"), env.WORKOS_CONNECT_CLIENT_SECRET);
      return Response.json({ active:active && !revoked.has(init.body.get("token")), iss: issuer, sub: grants.get(init.body.get("token")), client_id: clientId, token_type: "access_token" });
    }
    throw new Error("Unexpected external request: " + url.origin + url.pathname);
  });
  const signed = (claims, iss, aud, sub) => new SignJWT(claims).setIssuer(iss).setAudience(aud)
    .setSubject(sub).setIssuedAt().setExpirationTime("10m").setProtectedHeader({ alg: "RS256", kid: "fixture" }).sign(privateKey);
  async function restFor(user, organizationClaims={}) {
    const token = await signed({ sid: crypto.randomUUID(), auth_time: Math.floor(Date.now()/1000), ...organizationClaims }, sessionIssuer, env.WORKOS_CLIENT_ID, user);
    const seal = await sessionEncryption.sealData({ user: { id: user, email: user + "@example.test", firstName: "测试", lastName: "研究员" }, accessToken: token, refreshToken: "test" }, {
      password: env.WORKOS_COOKIE_PASSWORD, ttl: 0,
    });
    const headers = { Cookie: "__Host-thesistrace=" + encodeURIComponent(seal), Origin: origin };
    return (path, opts = {}) => app.fetch(new Request(origin + path, { ...opts, headers:{...headers,...opts.headers} }), env);
  }
  const rest = await restFor(subject);
  const setup = await rest("/api/researcher/bootstrap", { method: "POST" });
  assert.equal(setup.status, 200, "first-party session must initialize the account");
  const account = await setup.json();
  async function clientFor(sub, scope, aud = origin + "/mcp") {
    const bearer = await signed({ client_id:clientId, scope, jti:crypto.randomUUID() },issuer,aud,sub);
    grants.set(bearer, sub);
    const transport = new StreamableHTTPClientTransport(new URL(origin + "/mcp"), {
      requestInit:{headers:{ Authorization: "Bearer " + bearer }},
      fetch: (url, opts) => app.fetch(new Request(url,opts), env),
    });
    const client = new Client({name:"research-client",version:"1"});
    await client.connect(transport);
    tokens.set(client,bearer);
    t.after(() => client.close());
    return client;
  }
  return { env, origin, rest, restFor, subject, account, clientFor, signed, sessionIssuer, revoke: client => { if(client)revoked.add(tokens.get(client));else active=false; } };
}
