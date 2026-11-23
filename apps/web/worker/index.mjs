import { Hono } from "hono";
import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { CallToolRequestSchema, ErrorCode, ListToolsRequestSchema, McpError } from "@modelcontextprotocol/sdk/types.js";
import { toJsonSchemaCompat } from "@modelcontextprotocol/sdk/server/zod-json-schema-compat.js";
import { WebStandardStreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js";
import { z } from "zod";
import { applyAuthHeaders, createBrowserAuth, createDelegateVerifier, mountLogin, protectedResource } from "./identity.mjs";
import { ResearchError } from "./errors.mjs";
import { toolContract } from "./contract.mjs";
import { getExperiment, submitExperiment } from "./experiments.mjs";
import { ownerUsage } from "./experiment-store.mjs";
import { mountCompute } from "./compute.mjs";
import { mountWorkspace } from "./personal-workspace.mjs";
export { PersonalWorkspace } from "./personal-workspace.mjs";
import { bootstrap, publishedExperiments, readResult } from "./reports.mjs";

const id = z.string().max(128).regex(/^[a-zA-Z0-9][a-zA-Z0-9._~-]*$/);
const resultFields = { result_ref: id, table: id.optional(), select: z.array(id).min(1).max(128).optional(),
  limit: z.number().int().min(1).max(100).optional() };
const resultInput = z.object(resultFields).strict();
function validatedResult(args) {
  const parsed = resultInput.safeParse(args);
  if (!parsed.success) throw new ResearchError("INVALID_INPUT", "Invalid report query", "/" + parsed.error.issues[0].path.join("/"));
  if (!args.table && Object.keys(args).length > 1) throw new ResearchError("INVALID_INPUT", "Specify a table to read rows", "/table");
  return parsed.data;
}

const app = new Hono();
const sessions = new WeakMap();
const delegates = new WeakMap();
function browserAuth(env) {
  if (!sessions.has(env)) sessions.set(env, createBrowserAuth(env));
  return sessions.get(env);
}
app.use("*", async (c, next) => {
  c.header("Cache-Control", "no-store");
  await next();
});
mountLogin(app, browserAuth);
mountCompute(app);
app.get("/.well-known/oauth-protected-resource/mcp", c => c.json(protectedResource(c.env)));

async function authenticate(c, next) {
  const isMcp = c.req.path === "/mcp";
  if (isMcp) {
    if (c.req.header("Origin") && c.req.header("Origin") !== c.env.THESISTRACE_PUBLIC_ORIGIN) return c.body(null, 403);
    if (!delegates.has(c.env)) delegates.set(c.env, createDelegateVerifier(c.env));
    const actor = await delegates.get(c.env)(c.req.header("Authorization"));
    if (!actor) {
      const metadata = new URL("/.well-known/oauth-protected-resource/mcp", c.env.THESISTRACE_PUBLIC_ORIGIN);
      c.header("WWW-Authenticate", 'Bearer resource_metadata="' + metadata.href + '"');
      return c.body(null, 401);
    }
    c.set("actor", actor);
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
    c.set("actor", { subject: session.user.id, owner: true });
  }
  await next();
}

app.use("/api/*", authenticate);
app.use("/mcp", authenticate);
mountWorkspace(app);
app.post("/api/researcher/bootstrap", async c => c.json(await bootstrap(c.env, c.get("actor").subject)));
app.get("/api/billing/usage", async c => c.json(await ownerUsage(c.env, c.get("actor").subject)));
app.post("/api/experiments", async c => {
  let input;
  try { input = await c.req.json(); }
  catch { throw new ResearchError("INVALID_INPUT", "Expected JSON request body"); }
  return c.json(await submitExperiment(c.env, c.get("actor"), input), 202);
});
app.get("/api/experiments/:id", async c => {
  const params = c.req.query();
  if (Object.hasOwn(params, "include_plan")) {
    if (!["false", "true"].includes(params.include_plan)) throw new ResearchError("INVALID_INPUT", "Expected a Boolean", "/include_plan");
    params.include_plan = params.include_plan === "true";
  }
  if (Object.hasOwn(params, "id")) throw new ResearchError("INVALID_INPUT", "Use the experiment path to select an ID");
  return c.json(await getExperiment(c.env, c.get("actor"), { ...params, id: c.req.param("id") }));
});
app.get("/api/experiments", async c => {
  const page = await publishedExperiments(c.env, c.get("actor"));
  return c.json({ items: page.results.map(row => ({ ...row, state: "succeeded" })), next_cursor: null });
});
app.get("/api/results/:ref", async c => c.json(await readResult(c.env, c.get("actor"), validatedResult({
  ...c.req.query(), result_ref: c.req.param("ref"),
}))));
app.get("/api/results/:ref/tables/:table", async c => {
  const query = c.req.query();
  if (query.select) query.select = c.req.queries("select");
  if (query.limit !== undefined) query.limit = Number(query.limit);
  return c.json(await readResult(c.env, c.get("actor"), validatedResult({
    ...query, result_ref: c.req.param("ref"), table: c.req.param("table"),
  })));
});
app.post("/mcp", async c => {
  const server = new Server({ name: "thesistrace-research", version: "1.0.0" }, { capabilities: { tools: {} } });
  const actor = c.get("actor");
  const commands = new Map([
    ["get_experiment", { scopes: ["research:read"], execute: getExperiment }],
    ["run_experiment", { scopes: ["research:execute"], execute: submitExperiment }],
    ["read_result", { scopes: ["research:read", "tracking:read"],
      execute: (env, actor, args) => readResult(env, actor, validatedResult(args)) }],
  ]);
  const allowed = command => command.scopes.some(scope => actor.scopes.has(scope));
  server.setRequestHandler(ListToolsRequestSchema, () => ({ tools: [...commands]
    .filter(([, command]) => allowed(command)).map(([name]) => name === "read_result"
      ? { name, description: "读取已发布报告清单或结果表。", inputSchema: toJsonSchemaCompat(resultInput) }
      : toolContract(name).descriptor) }));
  server.setRequestHandler(CallToolRequestSchema, async ({ params }) => {
    const command = commands.get(params.name);
    if (!command) throw new McpError(ErrorCode.InvalidParams, "Unknown tool");
    let result, isError = false;
    try {
      if (!allowed(command)) throw new ResearchError("FORBIDDEN", "Delegated permission does not cover this operation");
      result = await command.execute(c.env, actor, params.arguments ?? {});
    } catch (error) {
      if (!(error instanceof ResearchError)) throw error;
      isError = true;
      result = error.body;
    }
    return { isError, structuredContent: result, content: [{ type: "text", text: JSON.stringify(result) }] };
  });
  const transport = new WebStandardStreamableHTTPServerTransport({ sessionIdGenerator: undefined, enableJsonResponse: true });
  await server.connect(transport);
  try { return await transport.handleRequest(c.req.raw); }
  finally { await server.close(); }
});
app.notFound(c => c.body(null, 404));
app.onError((err, c) => {
  if (err instanceof ResearchError) return c.json(err.body, err.status);
  return c.json({ error: { code: "TEMPORARILY_UNAVAILABLE", message: "Workspace service unavailable", retryable: true } }, 503);
});
export default app;
