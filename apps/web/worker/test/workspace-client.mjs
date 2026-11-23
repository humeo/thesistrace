import assert from "node:assert/strict";
import { applyMigrations } from "./apply-migrations.mjs";
import { fileURLToPath } from "node:url";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { sessionEncryption } from "@workos/authkit-session";
import { generateKeyPair, exportJWK, SignJWT } from "jose";
import { getPlatformProxy } from "wrangler";
import app from "../index.mjs";

const origin = "https://product.example";
const issuer = "https://tenant.authkit.app";
const sessionIssuer = "https://api.workos.com";

export async function workspaceClient(t) {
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
  await applyMigrations(env.DB);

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
  return { env, origin, rest, subject, account, clientFor, signed, sessionIssuer, revoke: () => { active = false; } };
}
