import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { parseEnv } from "node:util";
import { decodeJwt } from "jose";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { exchangeAuthorization, startAuthorization } from "@modelcontextprotocol/sdk/client/auth.js";
import { getPlatformProxy } from "wrangler";
import app from "../worker/index.mjs";
import { createBrowserAuth, createDelegateVerifier } from "../worker/identity.mjs";
import { Hono } from "hono";
import { createHash } from "node:crypto";
import { loadMomentumReport, publishMomentumFixture } from "../worker/test/momentum-fixture.mjs";
import { bootstrap } from "../worker/reports.mjs";
import { applyMigrations } from "../worker/test/apply-migrations.mjs";
import {seedReaderBoundaries,verifyReaderBoundaries} from "../worker/test/reader-qualification.mjs";

const origin = "http://localhost:8976";
const resource = new URL("/mcp", origin);
const redirectUri = origin + "/oauth/callback";
const executor = process.argv.includes("--executor");
const role = executor ? "executor" : "reader";
const scopes = executor ? ["research:read","research:execute"] : ["research:read"];
const setting = "THESISTRACE_STAGING_"+role.toUpperCase()+"_CLIENT_ID";
const clientId = process.env[setting];
if (!clientId) throw Error("Set "+setting+" to the registered public PKCE client");
const clientInformation = { client_id: clientId, token_endpoint_auth_method: "none" };
const folder = new URL("../", import.meta.url);
const platform = await getPlatformProxy({ configPath: fileURLToPath(new URL("wrangler.jsonc",folder)), persist:false, remoteBindings:false });
const env = {
  ...platform.env,
  ...parseEnv(await readFile(new URL(".dev.vars",folder),"utf8")),
  THESISTRACE_PUBLIC_ORIGIN:origin,
  ASSETS: { fetch: request => productAsset(new URL(request.url).pathname) },
};
await applyMigrations(env.DB);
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
let admissibleCommand;
let researcherTag;
const pseudonym = value => createHash("sha256").update(value).digest("hex").slice(0,16);
async function seedFor(subject) {
  if (preparedFor === subject) return;
  if (preparedFor) throw Error("Restart with an empty acceptance database for a different researcher");
  const user = await bootstrap(env,subject);
  await publishMomentumFixture(env,user.researcher_id,fixture);
  admissibleCommand=await seedReaderBoundaries(env,user.researcher_id);
  researcherTag = pseudonym(user.researcher_id);
  preparedFor = subject;
}
let pending, checkRevocation;
async function verifyClient(code, state) {
  if (!pending || state !== pending.state || Date.now()-pending.created > 15*60_000) throw Error("Unexpected or expired callback");
  const {codeVerifier} = pending;
  pending = undefined;
  const {access_token} = await exchangeAuthorization(issuer,{metadata,clientInformation,resource,authorizationCode:code,codeVerifier,redirectUri});
  const authHeader = "Bearer " + access_token;
  const actor = await createDelegateVerifier(env)(authHeader);
  assert.ok(actor);
  assert.equal(decodeJwt(access_token).client_id,clientId);
  const grantedResearchScopes=discovered.scopes_supported.filter(scope=>actor.scopes.has(scope));
  assert.deepEqual(grantedResearchScopes.sort(),scopes.toSorted(),"Consent must match the registered product scopes");
  await seedFor(actor.subject);
  const client = new Client({name:"thesistrace-staging-"+role,version:"1"});
  await client.connect(new StreamableHTTPClientTransport(resource,{requestInit:{headers:{Authorization:authHeader}},fetch:gateway}));
  try {
    const read = args => client.callTool({name:"read_result",arguments:{result_ref:ref,...args}});
    const report = (await read({})).structuredContent;
    const rows = (await read({table:"factor_daily_stats",select:["rank_ic"]})).structuredContent;
    assert.equal(report.owner.experiment_id,experimentId);
    assert.equal(report.result_ref,ref);
    assert.equal(rows.result_ref,report.result_ref);
    assert.equal(rows.rows[0].values.rank_ic,rankIC);
    let checks;
    if (executor) {
      const submitted=await client.callTool({name:"run_experiment",arguments:admissibleCommand});
      assert.ok(!submitted.isError);
      const id=submitted.structuredContent.experiment_id;
      const detail=await client.callTool({name:"get_experiment",arguments:{id}});
      assert.equal(detail.structuredContent.experiment_id,id);
      const page={table:"factor_daily_stats",select:["rank_ic"],limit:1};
      const first=(await read(page)).structuredContent;
      assert.ok(first.next_cursor);
      const next={...page,cursor:first.next_cursor};
      assert.equal((await read(next)).structuredContent.rows.length,1);
      const deadline=decodeJwt(access_token).exp*1000;
      const probe=async()=>{
        if(!(Date.now()<deadline))throw Error("Repeat authorization with an unexpired credential");
        // Introspection must confirm revocation while the signed access token is still current.
        const introspection = await fetch(metadata.introspection_endpoint, {
          method:"POST", redirect:"error",
          body:new URLSearchParams({client_id:env.WORKOS_CONNECT_CLIENT_ID,
            client_secret:env.WORKOS_CONNECT_CLIENT_SECRET, token:access_token, token_type_hint:"access_token"})
        });
        assert.equal(introspection.status,200);
        const {active} = await introspection.json();
        if(active === true) return false;
        assert.equal(active,false);
        const request=new Request(resource,{method:"POST",headers:{Authorization:authHeader,
          "Content-Type":"application/json",Accept:"application/json, text/event-stream"},
          body:JSON.stringify({jsonrpc:"2.0",id:1,method:"tools/call",params:{name:"read_result",arguments:{result_ref:ref,...next}}})});
        assert.equal((await gateway(request)).status,401);
        console.info(JSON.stringify({via:"mcp",client_id:clientId,subject_hash:pseudonym(actor.subject),researcher:researcherTag,revoked_continuation:401}));
        return true;
      };
      checkRevocation=probe;
      checks={admitted_experiment:id,state:detail.structuredContent.state,continuation_before_revocation:"available"};
    }else{
      checks=await verifyReaderBoundaries(client,env,admissibleCommand);
    }
    console.info(JSON.stringify({via:"mcp",client_id:clientId,scopes:[...actor.scopes],subject_hash:pseudonym(actor.subject),researcher:researcherTag,
      result_ref:report.result_ref,experiment_id:report.owner.experiment_id,rank_ic:rows.rows[0].values.rank_ic,checks}));
  } finally { await client.close(); }
}
const webAuth = createBrowserAuth(env);
const browserEvidence = new Hono();
const verifiedSessions = new Set();
browserEvidence.get("/api/results/:ref/tables/factor_summary", async c => {
  const response = await gateway(c.req.raw);
  if (!response.ok) return response;
  const { auth } = await webAuth.withAuth(c);
  assert.equal(auth.user.id,preparedFor);
  const currentAccount = await bootstrap(env,auth.user.id);
  const currentResearcherTag = pseudonym(currentAccount.researcher_id);
  assert.equal(currentResearcherTag,researcherTag);
  const report = await (await gateway(new URL("/api/results/" + ref, origin), { headers: c.req.raw.headers })).json();
  const summary = await response.clone().json();
  assert.equal(report.owner.experiment_id,experimentId);
  assert.equal(summary.result_ref,report.result_ref);
  assert.equal(summary.rows[0].values.value,rankIC);
  verifiedSessions.add(pseudonym(auth.sessionId));
  console.info(JSON.stringify({via:"web",researcher:currentResearcherTag,result_ref:report.result_ref,
    experiment_id:report.owner.experiment_id,rank_ic:summary.rows[0].values.value,distinct_logins:verifiedSessions.size}));
  return response;
});
browserEvidence.all("*", c => gateway(c.req.raw));
const staticTypes = {js:"application/javascript",css:"text/css",html:"text/html",svg:"image/svg+xml",woff2:"font/woff2",png:"image/png",webp:"image/webp"};
const productPages = new Set(["/", "/workspace", "/research", "/terms", "/privacy", "/refunds", "/pricing"]);
function isProductAsset(path) {
  return productPages.has(path) || /^\/(assets|brand|fonts)\/[A-Za-z0-9_.-]+\.(js|css|svg|woff2|png|webp)$/.test(path);
}
async function productAsset(path) {
  if (!isProductAsset(path)) return new Response(null, { status:404 });
  const file = productPages.has(path) ? "index.html" : path.slice(1);
  const type = staticTypes[file.split(".").at(-1)];
  try {
    const body = await readFile(new URL("dist/"+file,folder));
    return new Response(body, { headers: { "Content-Type":type } });
  } catch (error) {
    if (error.code === "ENOENT") return new Response(null, { status:404 });
    throw error;
  }
}
const server = createServer(async (req,res) => {
  try {
    if (req.headers.host !== "localhost:8976") {res.writeHead(400).end(); return;}
    const url = new URL(req.url,origin);
    if (url.pathname === "/start" && req.method === "GET") {
      const state = crypto.randomUUID();
      const request = await startAuthorization(issuer,{metadata,clientInformation,redirectUrl:redirectUri,scope:scopes.join(" "),resource,state});
      pending = {state,codeVerifier:request.codeVerifier,created:Date.now()};
      res.writeHead(302,{Location:request.authorizationUrl.href,"Cache-Control":"no-store"}).end(); return;
    }
    if (url.pathname === "/oauth/callback" && req.method === "GET") {
      if (url.searchParams.has("error")) throw Error("WorkOS consent failed: " + url.searchParams.get("error"));
      await verifyClient(url.searchParams.get("code"),url.searchParams.get("state"));
      res.writeHead(303,{Location:"/research?report="+ref,"Cache-Control":"no-store"}).end(); return;
    }
    if (url.pathname === "/check-revocation" && req.method === "GET" && checkRevocation) {
      const revoked=await checkRevocation();
      if(revoked)checkRevocation=undefined;
      res.writeHead(revoked?200:409,{"Content-Type":"text/plain; charset=utf-8","Cache-Control":"no-store"})
        .end(revoked?"WorkOS 已撤权，旧游标的读取请求返回 401。":"WorkOS 仍报告有效授权。");
      return;
    }
    const request = new Request(url,{method:req.method,headers:req.headers,...(!["GET","HEAD"].includes(req.method) && {body:req,duplex:"half"})});
    const response = isProductAsset(url.pathname) ? await productAsset(url.pathname) : await browserEvidence.fetch(request,env);
    const headers = Object.fromEntries(response.headers);
    if (response.headers.has("set-cookie")) headers["set-cookie"]=response.headers.getSetCookie();
    res.writeHead(response.status,headers).end(Buffer.from(await response.arrayBuffer()));
  } catch(error) {
    console.error("Qualification request failed", error.name, error.code??error.status??"","(see the preceding public verification step)");
    res.writeHead(502,{"Content-Type":"text/plain; charset=utf-8","Cache-Control":"no-store"}).end("开发环境授权未完成，详见本地验收记录。");
  }
});
await new Promise(resolve => server.listen(8976,"127.0.0.1",resolve));
console.log("Open http://localhost:8976/start for the PKCE client and /research for browser authentication.");
for (const signal of ["SIGINT","SIGTERM"]) process.once(signal,()=>server.close(async()=>{await platform.dispose();process.exit(0);}));
