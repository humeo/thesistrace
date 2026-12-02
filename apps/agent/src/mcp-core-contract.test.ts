import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { createOpenAI } from "@ai-sdk/openai";
import { Agent } from "@mastra/core/agent";
import { RequestContext } from "@mastra/core/request-context";
import { noopObserve } from "@mastra/core/tools";
import { noopLogger } from "@mastra/core/logger";
import { MCPClient } from "@mastra/mcp";
import { expect, it } from "vitest";

import type { AgentSettings } from "./config.js";
import { AGENT_LIMITS } from "./guarded-language-model.js";
import { createMcpRunFactory } from "./mcp-run.js";
import { McpSchemaValidator } from "./mcp-schema-validator.js";
import { openAIToolProvider } from "../test-fixtures/openai-tool-provider.js";
import { createResearchCodeModeHost } from "./research-code-mode.js";

it("consumes Core instructions, recoverable rejections and bounded Result pages through the real SDKs", async () => {
  const core = fileURLToPath(new URL("../../core/", import.meta.url));
  let discoveryFailure: string | undefined;
  const factory = createMcpRunFactory({
    authInternalOrigin: "http://auth.fixture", mcpClockSkewSeconds: 30,
    mcpInternalUrl: "http://core.fixture/mcp", runMaxWallSeconds: 30,
  } as AgentSettings, {
    fetch: async () => Response.json({ access_token: "fixture", token_type: "Bearer", expires_in: 360 }),
    mcpClient: options => {
      const server = options.servers.thesistrace;
      const client = new MCPClient({ ...options, servers: { thesistrace: {
        command: "uv", args: ["run", "--project", core, "--no-sync", "python",
          `${core}tests/architecture/research_agent_stdio_fixture.py`],
        forwardInstructions: server.forwardInstructions,
        instructionsMaxLength: server.instructionsMaxLength,
        onToolError: server.onToolError,
        protocolVersion: server.protocolVersion,
        jsonSchemaValidator: server.jsonSchemaValidator,
      } } });
      // This discovery budget includes starting the Python fixture.
      return {
        __setLogger: logger => client.__setLogger(logger),
        disconnect: () => client.disconnect(),
        listToolsetsWithErrors: async discovery => {
          const result = await client.listToolsetsWithErrors({ ...discovery, perServerTimeoutMs: 20_000 });
          discoveryFailure = result.errors.thesistrace;
          return result;
        },
      };
    },
  });
  const run = await factory(new Headers(), "core-contract").catch(error => {
    if (discoveryFailure) throw new Error("Core MCP fixture discovery failed: " + discoveryFailure, { cause: error });
    throw error;
  });
  const options = (toolCallId: string) => ({ agent: { toolCallId } } as never);
  try {
    const contract = JSON.parse(readFileSync(new URL("../../../docs/research-api.schema.json", import.meta.url), "utf8"));
    expect(Object.keys(run.tools).sort()).toEqual(Object.keys(contract["x-tools"]).sort());
    const submit = run.tools.run_experiment;
    const result = run.tools.read_result;
    expect(submit).toBeDefined();
    expect(result).toBeDefined();
    expect(submit.mcpMetadata).toMatchObject({
      forwardInstructions: true, instructionsMaxLength: 4096,
    });
    expect(submit.mcpMetadata?.serverInstructions).toContain("validate_plan");
    expect(submit.mcpMetadata?.serverInstructions).toContain("request_id");
    expect(submit.mcpMetadata?.serverInstructions).toContain("read_result");
    const provider = openAIToolProvider([]);
    const agent = new Agent({
      id: "core-schema", name: "Core schema", instructions: "Use the available research tools.",
      model: createOpenAI({ apiKey: "fixture-only", fetch: provider.fetch })("gpt-6.1-sol"),
      tools: run.tools, maxRetries: 0,
    });
    agent.__setLogger(noopLogger);
    const stream = await agent.stream("Describe the research workflow.", { maxSteps: 2 });
    await stream.consumeStream();
    const request = provider.requests[0];
    expect(JSON.stringify(request?.input)).toContain(submit.mcpMetadata?.serverInstructions);
    const schema = request?.tools?.find((tool) => tool.name === "run_experiment")?.parameters;
    expect(schema).toBeDefined();
    const validate = new McpSchemaValidator().getValidator(JSON.parse(JSON.stringify(schema)));
    const command = contract["x-tools"].run_experiment["x-examples"][0].arguments;
    expect(validate(command).valid).toBe(true);
    const { run: _run, ...missingRun } = command;
    expect(validate(missingRun).valid).toBe(false);
    const validateBatch = new McpSchemaValidator().getValidator(JSON.parse(JSON.stringify(
      request?.tools?.find(tool => tool.name === "submit_research_batch")?.parameters,
    )));
    const batch = contract["x-tools"].submit_research_batch["x-examples"][0].arguments;
    expect(validateBatch(batch).valid).toBe(true);
    expect(validateBatch({ ...batch, combinations: "all" }).valid).toBe(false);
    const rejected = await submit.execute?.(command, options("rejected"));
    expect(rejected).toMatchObject({ error: { code: "INVALID_PLAN" } });
    expect(run.toolFailure("rejected")).toMatchObject({ code: "TOOL_REJECTION", fatal: false });
    const query = {result_ref: "R1", table: "factor_daily_stats", limit: 1};
    const first = await result.execute?.(query, options("first")) as Record<string, unknown>;
    expect(Buffer.byteLength(JSON.stringify(first))).toBeLessThan(AGENT_LIMITS.toolResultBytes);
    const next = await result.execute?.({ ...query, cursor: first.next_cursor }, options("next")) as Record<string, unknown>;
    expect(next).toMatchObject({ result_ref: "R1", next_cursor: null });
    expect(next.rows).not.toEqual(first.rows);
    expect(run.hasFatalToolFailure()).toBe(false);
    const failures: string[] = [];
    const scope = createResearchCodeModeHost().forRun({ mcpRun: run, signal: new AbortController().signal,
      deadline: performance.now() + 30_000, onFatal: code => failures.push(code), onActivity: () => {} });
    const codeOptions = (toolCallId: string) => ({
      requestContext: new RequestContext(), observe: noopObserve,
      agent: { agentId: "core-code-contract", toolCallId, messages: [], suspend: async () => {} },
    });
    expect(Object.keys(scope.tools).sort()).toEqual([
      "cancel_experiment", "cancel_research_batch", "execute_typescript", "refresh_forward_test",
      "run_experiment", "start_forward_test", "stop_forward_test", "submit_research_batch",
    ]);
    const combined = await scope.tools.execute_typescript.execute!({ code: `
      const query = {result_ref: "R1", table: "factor_daily_stats", limit: 1};
      const first = await external_read_result(query);
      const second = await external_read_result({...query, cursor: first.next_cursor});
      return [first.result_ref, first.rows[0].values.session, second.rows[0].values.session, second.next_cursor];
    ` }, codeOptions("combined"));
    expect(combined).toMatchObject({ success: true, result: ["R1", "2025-09-01", "2025-09-02", null] });
    expect(failures).toEqual([]);
  } finally {
    await run.close();
  }
}, 45_000);
