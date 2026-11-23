import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { CallToolRequestSchema, ErrorCode, ListToolsRequestSchema, McpError } from "@modelcontextprotocol/sdk/types.js";
import { toJsonSchemaCompat } from "@modelcontextprotocol/sdk/server/zod-json-schema-compat.js";
import { WebStandardStreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js";
import { z } from "zod";
import { toolContract } from "./contract.mjs";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import { ResearchError } from "./errors.mjs";
import { cancelExperiment, getExperiment, submitExperiment, validatePlan } from "./experiments.mjs";
import { readResult } from "./reports.mjs";
import {lookupCatalog} from "./catalog.mjs";
import {listExperiments,listResearchFolders} from "./research-lists.mjs";

const id = z.string().max(128).regex(/^[a-zA-Z0-9][a-zA-Z0-9._~-]*$/);
const resultFields = { result_ref: id, table: id.optional(), select: z.array(id).min(1).max(128).optional(),
  limit: z.number().int().min(1).max(100).optional() };
const resultInput = z.object(resultFields).strict();
export function validatedResult(args) {
  const parsed = resultInput.safeParse(args);
  if (!parsed.success) throw new ResearchError("INVALID_INPUT", "Invalid report query", "/" + parsed.error.issues[0].path.join("/"));
  if (!args.table && Object.keys(args).length > 1) throw new ResearchError("INVALID_INPUT", "Specify a table to read rows", "/table");
  return parsed.data;
}

export function researchToolDescriptor(name) {
  return name === "read_result"
    ? {name,description:"读取已发布报告清单或结果表。",inputSchema:toJsonSchemaCompat(resultInput)}
    : toolContract(name).descriptor;
}

export function researchServer(env,actor) {
  const server = new Server({ name: "thesistrace-research", version: "1.0.0" }, { capabilities: { tools: {} } });
  const commands = new Map([
    ["lookup_catalog",{scopes:["research:read"],execute:lookupCatalog}],
    ["list_experiments",{scopes:["research:read"],execute:listExperiments}],
    ["list_research_folders",{scopes:["research:read"],execute:listResearchFolders}],
    ["get_experiment", { scopes: ["research:read"], execute: getExperiment }],
    ["validate_plan", { scopes: ["research:read"], execute: validatePlan }],
    ["run_experiment", { scopes: ["research:execute"], execute: submitExperiment }],
    ["cancel_experiment", { scopes: ["research:cancel"], execute: cancelExperiment }],
    ["read_result", { scopes: ["research:read", "tracking:read"],
      execute: (env, actor, args) => readResult(env, actor, validatedResult(args)) }],
  ]);
  const allowed = command => actor.owner || command.scopes.some(scope => actor.scopes.has(scope));
  server.setRequestHandler(ListToolsRequestSchema, () => ({ tools: [...commands]
    .filter(([, command]) => allowed(command)).map(([name]) => researchToolDescriptor(name)) }));
  server.setRequestHandler(CallToolRequestSchema, async ({ params }) => {
    const command = commands.get(params.name);
    if (!command) throw new McpError(ErrorCode.InvalidParams, "Unknown tool");
    let result, isError = false;
    try {
      if (!allowed(command)) throw new ResearchError("FORBIDDEN", "Delegated permission does not cover this operation");
      result = await command.execute(env, actor, params.arguments ?? {});
    } catch (error) {
      if (!(error instanceof ResearchError)) throw error;
      isError = true;
      result = error.body;
    }
    return { isError, structuredContent: result, content: [{ type: "text", text: JSON.stringify(result) }] };
  });
  return server;
}

export async function httpMcp(request,env,actor) {
  const server = researchServer(env,actor);
  const transport = new WebStandardStreamableHTTPServerTransport({ sessionIdGenerator: undefined, enableJsonResponse: true });
  await server.connect(transport);
  try { return await transport.handleRequest(request); }
  finally { await server.close(); }
}

export async function callChatTool(env,actor,name,args) {
  const server = researchServer(env,actor);
  const client = new Client({name:"thesistrace-chat",version:"1"});
  const [caller,callee] = InMemoryTransport.createLinkedPair();
  try {
    await server.connect(callee);
    await client.connect(caller);
    return await client.callTool({name,arguments:args});
  } finally {
    await Promise.all([client.close(),server.close()]);
  }
}
