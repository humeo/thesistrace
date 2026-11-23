import {startForward,refreshForward,getForward,listForward,stopForward} from "./forward-tests.mjs";
import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { CallToolRequestSchema, ErrorCode, ListToolsRequestSchema, McpError } from "@modelcontextprotocol/sdk/types.js";
import { WebStandardStreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js";
import { toolContract,validateInput } from "./contract.mjs";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import { ResearchError } from "./errors.mjs";
import { cancelExperiment, cancelExperimentOutcome, getExperiment, submitExperiment, validatePlan } from "./experiments.mjs";
import {submitBatch,getBatch,listBatches,cancelBatch} from "./research-batches.mjs";
import { readResult } from "./reports.mjs";
import {lookupCatalog} from "./catalog.mjs";
import {listExperiments,listResearchFolders} from "./research-lists.mjs";

export const validatedResult=args=>validateInput("read_result",args);

export function researchToolDescriptor(name) {
  return toolContract(name).descriptor;
}

export function researchServer(env,actor) {
  const server = new Server({ name: "thesistrace-research", version: "1.0.0" }, { capabilities: { tools: {} } });
  const commands = new Map([
    ["start_forward_test",{scopes:["tracking:execute"],execute:startForward}],
    ["refresh_forward_test",{scopes:["tracking:execute"],execute:refreshForward}],
    ["list_forward_tests",{scopes:["tracking:read"],execute:listForward}],
    ["get_forward_test",{scopes:["tracking:read"],execute:getForward}],
    ["stop_forward_test",{scopes:["tracking:stop"],execute:stopForward}],
    ["submit_research_batch",{scopes:["research:execute"],execute:submitBatch}],
    ["get_research_batch",{scopes:["research:read"],execute:getBatch}],
    ["list_research_batches",{scopes:["research:read"],execute:listBatches}],
    ["cancel_research_batch",{scopes:["research:cancel"],execute:cancelBatch}],
    ["lookup_catalog",{scopes:["research:read"],execute:lookupCatalog}],
    ["list_experiments",{scopes:["research:read"],execute:listExperiments}],
    ["list_research_folders",{scopes:["research:read"],execute:listResearchFolders}],
    ["get_experiment", { scopes: ["research:read"], execute: getExperiment }],
    ["validate_plan", { scopes: ["research:read"], execute: validatePlan }],
    ["run_experiment", { scopes: ["research:execute"], execute: submitExperiment }],
    ["cancel_experiment", { scopes: ["research:cancel"], execute: cancelExperiment, chatOutcome:cancelExperimentOutcome }],
    ["read_evidence",{scopes:["research:read","tracking:read"],
      execute:(env,actor,args)=>readResult(env,actor,validateInput("read_evidence",args))}],
    ["read_result", { scopes: ["research:read", "tracking:read"],
      execute: (env, actor, args) => readResult(env, actor, validatedResult(args)) }],
  ]);
  const allowed = command => actor.owner || command.scopes.some(scope => actor.scopes.has(scope));
  server.setRequestHandler(ListToolsRequestSchema, () => ({ tools: [...commands]
    .filter(([, command]) => allowed(command)).map(([name]) => researchToolDescriptor(name)) }));
  server.setRequestHandler(CallToolRequestSchema, async ({ params }) => {
    const command = commands.get(params.name);
    if (!command) throw new McpError(ErrorCode.InvalidParams, "Unknown tool");
    let result, metadata, isError = false;
    try {
      if (!allowed(command)) throw new ResearchError("FORBIDDEN", "Delegated permission does not cover this operation");
      if(actor.owner && actor.source==="chat" && command.chatOutcome){
        const outcome=await command.chatOutcome(env,actor,params.arguments??{});
        result=outcome.receipt;
        metadata={current:outcome.current};
      }else result=await command.execute(env, actor, params.arguments ?? {});
    } catch (error) {
      if (!(error instanceof ResearchError)) throw error;
      isError = true;
      result = error.body;
    }
    return { isError, ...(metadata && {_meta:metadata}), structuredContent: result, content: [{ type: "text", text: JSON.stringify(result) }] };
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
