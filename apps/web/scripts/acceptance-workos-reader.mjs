import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { parseEnv } from "node:util";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { exchangeAuthorization, startAuthorization } from "@modelcontextprotocol/sdk/client/auth.js";
import { getPlatformProxy } from "wrangler";
import app from "../worker/index.mjs";
import { createDelegateVerifier } from "../worker/identity.mjs";
import { loadMomentumReport, publishMomentumFixture } from "../worker/test/momentum-fixture.mjs";
import { bootstrap } from "../worker/reports.mjs";

const origin = "http://localhost:8976";
const resource = new URL("/mcp", origin);
const redirectUri = origin + "/oauth/callback";
const clientId = process.env.THESISTRACE_STAGING_READER_CLIENT_ID;
if (!clientId) throw Error("Set THESISTRACE_STAGING_READER_CLIENT_ID to the registered PKCE client");
const clientInformation = { client_id: clientId, token_endpoint_auth_method: "none" };
const folder = new URL("../", import.meta.url);
const platform = await getPlatformProxy({ configPath: fileURLToPath(new URL("wrangler.jsonc",folder)), persist:false, remoteBindings:false });
const env = { ...platform.env, ...parseEnv(await readFile(new URL(".dev.vars",folder),"utf8")), THESISTRACE_PUBLIC_ORIGIN:origin };
const ddl = await readFile(new URL("migrations/0001_research_workspace.sql",folder),"utf8");
await env.DB.batch(ddl.split(";").map(s => s.trim()).filter(Boolean).map(s => env.DB.prepare(s)));
const gateway = (url, init) => app.fetch(new Request(url, init), env);
const discovered = await (await gateway(origin + "/.well-known/oauth-protected-resource/mcp")).json();
assert.equal(discovered.resource,resource.href);
const [issuer] = discovered.authorization_servers;
const metadataResponse = await fetch(new URL("/.well-known/oauth-authorization-server",issuer));
assert.equal(metadataResponse.status,200);
const metadata = await metadataResponse.json();
assert.equal(metadata.issuer,issuer);

const fixture = await loadMomentumReport();
const ref = fixture.manifest.result_ref;
const experimentId = fixture.manifest.owner.experiment_id;
const rankIC = fixture.daily.rows[0].values.rank_ic;
let preparedFor;
async function seedFor(subject) {
  if (preparedFor === subject) return;
  if (preparedFor) throw Error("Restart with an empty acceptance database for a different researcher");
  const user = await bootstrap(env,subject);
  await publishMomentumFixture(env,user.researcher_id,fixture);
  preparedFor = subject;
}
let pending;
async function verifyReader(code, state) {
  if (!pending || state !== pending.state || Date.now()-pending.created > 15*60_000) throw Error("Unexpected or expired callback");
  const {codeVerifier} = pending;
  pending = undefined;
  const {access_token} = await exchangeAuthorization(issuer,{metadata,clientInformation,resource,authorizationCode:code,codeVerifier,redirectUri});
  const authHeader = "Bearer " + access_token;
  const actor = await createDelegateVerifier(env)(authHeader);
  assert.ok(actor);
  assert.ok(actor.scopes.has("research:read"));
  assert.ok(!actor.scopes.has("research:execute"));
  await seedFor(actor.subject);
  const client = new Client({name:"thesistrace-staging-reader",version:"1"});
  await client.connect(new StreamableHTTPClientTransport(resource,{requestInit:{headers:{Authorization:authHeader}},fetch:gateway}));
  try {
    const read = args => client.callTool({name:"read_result",arguments:{result_ref:ref,...args}});
    const report = (await read({})).structuredContent;
    const rows = (await read({table:"factor_daily_stats",select:["rank_ic"]})).structuredContent;
    assert.equal(report.owner.experiment_id,experimentId);
    assert.equal(rows.rows[0].values.rank_ic,rankIC);
    console.info(JSON.stringify({oauth:"verified",client_id:clientId,scopes:[...actor.scopes],result_ref:ref,experiment_id:experimentId,rank_ic:rankIC}));
  } finally { await client.close(); }
}
const staticTypes = {js:"application/javascript",css:"text/css",html:"text/html",svg:"image/svg+xml",woff2:"font/woff2"};
const server = createServer(async (req,res) => {
  try {
    if (req.headers.host !== "localhost:8976") {res.writeHead(400).end(); return;}
    const url = new URL(req.url,origin);
    if (url.pathname === "/start" && req.method === "GET") {
      const state = crypto.randomUUID();
      const request = await startAuthorization(issuer,{metadata,clientInformation,redirectUrl:redirectUri,scope:"research:read",resource,state});
      pending = {state,codeVerifier:request.codeVerifier,created:Date.now()};
      res.writeHead(302,{Location:request.authorizationUrl.href,"Cache-Control":"no-store"}).end(); return;
    }
    if (url.pathname === "/oauth/callback" && req.method === "GET") {
      if (url.searchParams.has("error")) throw Error("WorkOS consent failed: " + url.searchParams.get("error"));
      await verifyReader(url.searchParams.get("code"),url.searchParams.get("state"));
      res.writeHead(303,{Location:"/research?report="+ref,"Cache-Control":"no-store"}).end(); return;
    }
    if (url.pathname === "/research" || url.pathname === "/" || url.pathname.startsWith("/assets/")) {
      const path = url.pathname.startsWith("/assets/") ? url.pathname.slice(1) : "index.html";
      if (!/^(index\.html|assets\/[A-Za-z0-9_.-]+)$/.test(path)) {res.writeHead(404).end();return;}
      const body = await readFile(new URL("dist/"+path,folder));
      res.writeHead(200,{"Content-Type":staticTypes[path.split(".").at(-1)]??"application/octet-stream"}).end(body);return;
    }
    const response = await gateway(url,{method:req.method,headers:req.headers,...(!["GET","HEAD"].includes(req.method) && {body:req,duplex:"half"})});
    const headers = Object.fromEntries(response.headers);
    if (response.headers.has("set-cookie")) headers["set-cookie"]=response.headers.getSetCookie();
    res.writeHead(response.status,headers).end(Buffer.from(await response.arrayBuffer()));
  } catch(error) {
    console.error("Qualification request failed", error.name, error.code??error.status??"","(see the preceding public verification step)");
    res.writeHead(502,{"Content-Type":"text/plain; charset=utf-8","Cache-Control":"no-store"}).end("开发环境授权未完成，详见本地验收记录。");
  }
});
await new Promise(resolve => server.listen(8976,"127.0.0.1",resolve));
console.log("Open http://localhost:8976/start for the PKCE client and /research for hosted login.");
for (const signal of ["SIGINT","SIGTERM"]) process.once(signal,()=>server.close(async()=>{await platform.dispose();process.exit(0);}));
