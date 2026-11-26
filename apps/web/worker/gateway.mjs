import {mountForwardDirectory} from "./forward-directory.mjs";
import {requireOpen} from "./recovery-records.mjs";
import {deleteForward,startForward,refreshForward,getForward,listForward,stopForward} from "./forward-tests.mjs";
import { httpMcp, validatedResult } from "./research-mcp.mjs";
import { Hono } from "hono";
import { applyAuthHeaders, createBrowserAuth, createDelegateVerifier, mountLogin, protectedResource } from "./identity.mjs";
import { ResearchError } from "./errors.mjs";
import { cancelExperiment, getExperiment, submitExperiment, validatePlan } from "./experiments.mjs";
import {submitBatch,getBatch,listBatches,cancelBatch} from "./research-batches.mjs";
import { ownerUsage } from "./experiment-store.mjs";
import {dataOverview,lookupCatalog} from "./catalog.mjs";
import {mountDataOperations} from "./operator-data.mjs";
import {mountOrganization} from "./research-organization.mjs";
import {validateInput} from "./contract.mjs";
import { mountCompute } from "./compute.mjs";
import { mountWorkspace } from "./personal-workspace.mjs";
import { mountFeedback } from "./feedback.mjs";
import { bootstrap,readResult } from "./reports.mjs";
import {listExperiments,listResearchFolders} from "./research-lists.mjs";

const app = new Hono();
const sessions = new WeakMap();
const delegates = new WeakMap();
function browserAuth(env) {
  if (!sessions.has(env)) sessions.set(env, createBrowserAuth(env));
  return sessions.get(env);
}
app.use("*", async (c, next) => {
  c.header("Cache-Control", "no-store");
  if(c.req.path.startsWith("/api/") || c.req.path.startsWith("/internal/") || c.req.path==="/mcp")await requireOpen(c.env);
  await next();
});
mountLogin(app, browserAuth);
mountCompute(app);
app.get("/.well-known/oauth-protected-resource/mcp", c => c.json(protectedResource(c.env)));

async function authenticate(c, next) {
  const isMcp = c.req.path === "/mcp";
  if (isMcp) {
    if (c.req.header("Origin") && c.req.header("Origin") !== c.env.THESISTRACE_PUBLIC_ORIGIN) return c.body(null, 403);
    c.set("mcpStage","authorization");
    if (!delegates.has(c.env)) delegates.set(c.env, createDelegateVerifier(c.env));
    const actor = await delegates.get(c.env)(c.req.header("Authorization"),stage=>c.set("mcpStage",stage));
    if (!actor) {
      const metadata = new URL("/.well-known/oauth-protected-resource/mcp", c.env.THESISTRACE_PUBLIC_ORIGIN);
      c.header("WWW-Authenticate", 'Bearer resource_metadata="' + metadata.href + '"');
      return c.body(null, 401);
    }
    c.set("actor", actor);
    c.set("mcpStage","protocol");
  } else {
    const auth = browserAuth(c.env);
    const { auth: session, refreshedSessionData } = await auth.withAuth(c);
    if (!session.user) return c.body(null, 401);
    // AuthKit verifies the signature against this application's JWKS and checks the issuer.
    const claims = session.claims;
    const audiences = Array.isArray(claims.aud) ? claims.aud : [claims.aud];
    if (claims.sub !== session.user.id || !Number.isFinite(claims.exp) || claims.exp <= Date.now() / 1000 ||
        (claims.aud !== undefined && !audiences.includes(c.env.WORKOS_CLIENT_ID))) return c.body(null, 401);
    if (refreshedSessionData) applyAuthHeaders(c, (await auth.saveSession(undefined, refreshedSessionData)).headers);
    if (!["GET", "HEAD"].includes(c.req.method) && c.req.header("Origin") !== c.env.THESISTRACE_PUBLIC_ORIGIN) return c.body(null, 403);
    const dataOperator=Boolean(c.env.WORKOS_OPERATOR_ORGANIZATION_ID) &&
      session.organizationId===c.env.WORKOS_OPERATOR_ORGANIZATION_ID && session.permissions?.includes("data:manage")===true;
    c.set("actor", {
      subject: session.user.id, sessionId: session.sessionId, expiresAt: claims.exp,
      owner: true, dataOperator, email: session.user.email,
      name: [session.user.firstName, session.user.lastName].filter(Boolean).join(" "),
    });
  }
  await next();
}

app.use("/api/*", authenticate);
app.use("/mcp", authenticate);
mountFeedback(app);
mountForwardDirectory(app);
app.get("/api/workspace/records",async c=>{
  const {page="1",snapshot,...query}=listQuery(c);
  if (!/^[1-9][0-9]{0,6}$/.test(page) || ![10,25,50].includes(query.limit) || query.cursor!==undefined)
    throw new ResearchError("INVALID_INPUT","Invalid record page");
  return c.json(await listExperiments(c.env,c.get("actor"),{...query,...(snapshot && {cursor:snapshot})},Number(page)));
});
app.get("/api/workspace/account", async c => {
  const {subject, name, email} = c.get("actor");
  const {researcher_id} = await bootstrap(c.env, subject);
  const plan = await c.env.DB.prepare("SELECT plan_tier FROM researchers WHERE id=?").bind(researcher_id).first("plan_tier");
  return c.json({researcher_id, name, email, plan});
});
mountWorkspace(app);
mountDataOperations(app);
mountOrganization(app);
app.get("/api/data",async c=>c.json(await dataOverview(c.env,c.get("actor"),c.req.query("view")==="directory")));
app.get("/api/catalog/entries",async c=>{
  const query=c.req.query();
  for (const key of ["ids","kinds"]) if (Object.hasOwn(query,key)) query[key]=c.req.queries(key);
  if (Object.hasOwn(query,"limit")) query.limit=Number(query.limit);
  return c.json(await lookupCatalog(c.env,c.get("actor"),query));
});
app.post("/api/researcher/bootstrap", async c => c.json(await bootstrap(c.env, c.get("actor").subject)));
app.get("/api/billing/usage", async c => c.json(await ownerUsage(c.env, c.get("actor").subject)));
app.post("/api/experiments", async c => {
  let input;
  try { input = await c.req.json(); }
  catch { throw new ResearchError("INVALID_INPUT", "Expected JSON request body"); }
  return c.json(await submitExperiment(c.env, c.get("actor"), input), 202);
});
app.post("/api/research-plans/validate",async c=>c.json(await validatePlan(c.env,c.get("actor"),
  await c.req.json().catch(()=>null))));
app.get("/api/experiments/:id", async c => {
  const params = c.req.query();
  if (Object.hasOwn(params, "include_plan")) {
    if (!["false", "true"].includes(params.include_plan)) throw new ResearchError("INVALID_INPUT", "Expected a Boolean", "/include_plan");
    params.include_plan = params.include_plan === "true";
  }
  if (Object.hasOwn(params, "id")) throw new ResearchError("INVALID_INPUT", "Use the experiment path to select an ID");
  return c.json(await getExperiment(c.env, c.get("actor"), { ...params, id: c.req.param("id") }));
});
app.post("/api/experiments/:id/cancel",async c=>{
  const input = await c.req.json().catch(()=>null);
  if (!input || typeof input!=="object" || Array.isArray(input) || Object.hasOwn(input,"id")) {
    throw new ResearchError("INVALID_INPUT","Expected cancellation request");
  }
  return c.json(await cancelExperiment(c.env,c.get("actor"),{...input,id:c.req.param("id")}));
});
function listQuery(c) {
  const query=c.req.query();
  for(const key of ["filters","order_by","metric","where"])if(Object.hasOwn(query,key)){
    try{query[key]=JSON.parse(query[key]);}catch{throw new ResearchError("INVALID_INPUT","Expected a JSON query parameter","/"+key);}
  }
  if(Object.hasOwn(query,"select"))query.select=c.req.queries("select");
  if(Object.hasOwn(query,"limit"))query.limit=Number(query.limit);
  return query;
}
app.post("/api/forward-tests",async c=>c.json(await startForward(c.env,c.get("actor"),await c.req.json().catch(()=>null)),201));
app.get("/api/forward-tests",async c=>c.json(await listForward(c.env,c.get("actor"),listQuery(c))));
app.get("/api/forward-tests/:id",async c=>{
  const query=listQuery(c);
  if(Object.hasOwn(query,"id"))throw new ResearchError("INVALID_INPUT","Use the tracking path to select an ID");
  if(Object.hasOwn(query,"include_plan")){
    if(!["true","false"].includes(query.include_plan))throw new ResearchError("INVALID_INPUT","Expected a Boolean","/include_plan");
    query.include_plan=query.include_plan==="true";
  }
  return c.json(await getForward(c.env,c.get("actor"),{...query,id:c.req.param("id")}));
});
for(const [action,apply] of [["refresh",refreshForward],["stop",stopForward]]){
  app.post("/api/forward-tests/:id/"+action,async c=>{
    const body=await c.req.json().catch(()=>null);
    if(!body || typeof body!=="object" || Array.isArray(body) || Object.hasOwn(body,"id"))throw new ResearchError("INVALID_INPUT","Expected a tracking command");
    return c.json(await apply(c.env,c.get("actor"),{...body,id:c.req.param("id")}));
  });
}
app.delete("/api/forward-tests/:id",async c=>{
  await deleteForward(c.env,c.get("actor"),{id:c.req.param("id"),request_id:c.req.header("Idempotency-Key")??null});
  return c.body(null,204);
});
app.post("/api/research-batches",async c=>c.json(await submitBatch(c.env,c.get("actor"),await c.req.json().catch(()=>null)),202));
app.get("/api/research-batches",async c=>c.json(await listBatches(c.env,c.get("actor"),listQuery(c))));
app.get("/api/research-batches/:id",async c=>{
  if(Object.hasOwn(c.req.query(),"id"))throw new ResearchError("INVALID_INPUT","Use the batch path to select an ID");
  return c.json(await getBatch(c.env,c.get("actor"),{...c.req.query(),id:c.req.param("id")}));
});
app.post("/api/research-batches/:id/cancel",async c=>{
  const data=await c.req.json().catch(()=>null);
  if(!data || typeof data!=="object" || Object.hasOwn(data,"id"))throw new ResearchError("INVALID_INPUT","Expected cancellation request");
  return c.json(await cancelBatch(c.env,c.get("actor"),{...data,id:c.req.param("id")}));
});
app.get("/api/experiments",async c=>c.json(await listExperiments(c.env,c.get("actor"),listQuery(c))));
app.get("/api/research-folders",async c=>c.json(await listResearchFolders(c.env,c.get("actor"),listQuery(c))));
app.get("/api/results/:ref", async c => c.json(await readResult(c.env, c.get("actor"), validatedResult({
  ...c.req.query(), result_ref: c.req.param("ref"),
}))));
app.get("/api/evidence/:ref",async c=>c.json(await readResult(c.env,c.get("actor"),
  validateInput("read_evidence",{...listQuery(c),evidence_ref:c.req.param("ref")}))));
app.get("/api/results/:ref/tables/:table", async c => {
  const query = listQuery(c);
  return c.json(await readResult(c.env, c.get("actor"), validatedResult({
    ...query, result_ref: c.req.param("ref"), table: c.req.param("table"),
  })));
});
app.post("/mcp",c=>httpMcp(c.req.raw,c.env,c.get("actor")));
app.notFound(c => c.body(null, 404));
app.onError((err, c) => {
  if (err instanceof ResearchError) return c.json(err.body, err.status);
  if(c.req.path==="/mcp"){
    console.error("Unexpected MCP gateway error", {
      stage:c.get("mcpStage") ?? "recovery",
      type:err instanceof TypeError ? "TypeError" : err instanceof SyntaxError ? "SyntaxError" : "Error",
    });
  }
  return c.json({ error: { code: "TEMPORARILY_UNAVAILABLE", message: "Workspace service unavailable", retryable: true } }, 503);
});
export default app;
