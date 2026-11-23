import { RequestContext } from "@mastra/core/request-context";
import { createTool, noopObserve } from "@mastra/core/tools";
import { describe, expect, it, vi } from "vitest";
import { z } from "zod";
import type { AgentSettings } from "./config.js";
import { createMcpRunFactory, type McpRun, type McpToolFailure, type DiscoveredMcpTools } from "./mcp-run.js";
import { createResearchCodeModeHost } from "./research-code-mode.js";
import type { CodeModeActivity } from "./code-mode-activity.js";

describe("Research Code Mode", () => {
  it("offers authenticated reads through code while preserving direct business commands", () => {
    const tool = (id: string) => createTool({ id, description: "Fixture", inputSchema: z.object({}), execute: async () => ({ value: 42 }) });
    const run: McpRun = { tools: { list_research_folders: tool("list_research_folders"),
      run_experiment: tool("run_experiment"), stop_forward_test: tool("stop_forward_test"),
      unknown_tool: tool("unknown_tool") }, close: async () => {},
      hasFatalToolFailure: () => false, toolFailure: () => undefined };
    const scope = createResearchCodeModeHost().forRun({ mcpRun: run,
      signal: new AbortController().signal, deadline: performance.now() + 30_000,
      onFatal: () => {}, onActivity: () => {} });
    expect(Object.keys(scope.tools).sort()).toEqual(["execute_typescript", "run_experiment", "stop_forward_test"]);
    expect(scope.instructions).toContain("external_list_research_folders");
    expect(scope.instructions).not.toContain("external_run_experiment");
    expect(scope.instructions).not.toContain("external_stop_forward_test");
  });

  it("keeps actual resource references when a program calculates the input and returns only a state", async () => {
    const get = createTool({ id: "get_experiment", description: "Read an experiment", inputSchema: z.object({ id: z.string() }),
      execute: async ({ id }) => ({ experiment_id: id, state: "succeeded", hypothesis: "private text" }) });
    const { scope } = fixture({ get_experiment: get });
    const result = await scope.tools.execute_typescript.execute!({
      code: 'const id = ["run", "01234567890123456789"].join("_"); const detail = await external_get_experiment({id}); return detail.state;',
    }, invocation());
    expect(result).toMatchObject({ success: true, result: "succeeded",
      "thesistrace/research-reads": [{ experiment_id: "run_01234567890123456789", state: "succeeded" }] });
    expect(JSON.stringify(result)).not.toContain("private text");
    for (const [id, retained] of [["abc~1", true], ["abc:1", false]] as const) {
      const page = await scope.tools.execute_typescript.execute!({
        code: `const detail = await external_get_experiment({id: ${JSON.stringify(id)}}); return detail.state;`,
      }, invocation());
      expect("thesistrace/research-reads" in page).toBe(retained);
    }
  });

  it("computes across reads with independent call identities and the original request context", async () => {
    const ids: string[] = [];
    const request = new RequestContext();
    const read = createTool({ id: "server-prefixed-name", description: "Read a value", inputSchema: z.object({ value: z.number() }),
      execute: async (input, context) => {
        expect(context.requestContext).toBe(request);
        ids.push(context.agent!.toolCallId);
        return { value: input.value };
      } });
    const { scope, activity } = fixture({ lookup_catalog: read });
    const result = await scope.tools.execute_typescript.execute!({ code: 'const rows = await Promise.all([19, 23].map(value => external_lookup_catalog({value}))); return rows.reduce((sum, row) => sum + row.value, 0);' }, invocation("outer", request));
    expect(result).toMatchObject({ success: true, result: 42 });
    expect(new Set(ids).size).toBe(2);
    expect(ids.every(id => /^[a-f0-9-]{36}:external:[12]$/.test(id))).toBe(true);
    expect(activity.filter(item => item.status === "complete")).toHaveLength(2);
  });

  it("lets a Run correct locally rejected MCP arguments and finish the diagnostics", async () => {
    const diagnose = vi.fn(async () => ({
      valid: true,
      issues: [],
      _meta: { "thesistrace/tool-outcome": "succeeded" },
    }));
    const createRun = createMcpRunFactory({
      authInternalOrigin: "http://auth:8200",
      mcpInternalUrl: "http://api:8100/mcp",
      mcpClockSkewSeconds: 30,
      runMaxWallSeconds: 300,
    } as AgentSettings, {
      fetch: async () => Response.json({ access_token: "fixture-token", expires_in: 360, token_type: "Bearer" }),
      mcpClient: () => ({
        __setLogger() {},
        disconnect: async () => undefined,
        listToolsetsWithErrors: async () => ({
          errors: {},
          errorDetails: {},
          toolsets: { thesistrace: { validate_plan: createTool({
            id: "thesistrace_validate_plan",
            description: "Validate a research specification",
            inputSchema: z.strictObject({ spec: z.strictObject({ holdings_count: z.number().int().positive() }) }),
            execute: diagnose,
          }) } },
        }),
      }),
    });
    const mcpRun = await createRun(new Headers(), "diagnosis-run");
    const activity: CodeModeActivity[] = [];
    const onFatal = vi.fn();
    const scope = createResearchCodeModeHost().forRun({ mcpRun,
      signal: new AbortController().signal, deadline: performance.now() + 30_000,
      onFatal, onActivity: value => activity.push(value) });
    try {
      const rejected = await scope.tools.execute_typescript.execute!({
        code: 'return await Promise.all([20, 25, 30, 35, 40].map(holdings_count => external_validate_plan({spec: {holdings_count, name: "extra"}})));',
      }, invocation());
      expect(rejected).toMatchObject({ success: false, code: "TOOL_REJECTION", error: { message: expect.stringContaining("name") } });
      expect(activity).toContainEqual(expect.objectContaining({
        name: "validate_plan", status: "failed", failureCode: "TOOL_REJECTION",
      }));
      expect(mcpRun.hasFatalToolFailure()).toBe(false);
      expect(onFatal).not.toHaveBeenCalled();
      expect(diagnose).not.toHaveBeenCalled();

      await expect(scope.tools.execute_typescript.execute!({
        code: 'const results = await Promise.all([20, 25, 30, 35, 40].map(holdings_count => external_validate_plan({spec: {holdings_count}}))); return results.map(result => result.valid);',
      }, invocation("corrected"))).resolves.toMatchObject({ success: true, result: [true, true, true, true, true] });
    } finally {
      await mcpRun.close();
    }
  });

  it("does not let program error handling swallow a fatal MCP failure", async () => {
    const failures = new Map<string, McpToolFailure>();
    const read = createTool({ id: "list_research_folders", description: "Read", inputSchema: z.object({}), execute: async (_args, context) => {
      failures.set(context.agent!.toolCallId, { code: "MCP_AUTHENTICATION", fatal: true });
      return { code: "FORBIDDEN" };
    } });
    const { scope, onFatal } = fixture({ list_research_folders: read }, failures);
    const result = await scope.tools.execute_typescript.execute!({ code: 'try { await external_list_research_folders({}); } catch {} return {success: true};' }, invocation());
    expect(result).toMatchObject({ success: false, code: "MCP_AUTHENTICATION" });
    expect(scope.toolFailure("outer")).toEqual({ code: "MCP_AUTHENTICATION", fatal: true });
    expect(onFatal).toHaveBeenCalledWith("MCP_AUTHENTICATION");
  });

  it("limits actual parallel reads and stops a program that exceeds the call budget", async () => {
    let active = 0, peak = 0;
    const read = createTool({ id: "list_research_folders", description: "Read", inputSchema: z.object({}), execute: async () => {
      active++; peak = Math.max(peak, active);
      await new Promise<void>(resolve => setImmediate(resolve)); active--;
      return 1;
    } });
    const { scope } = fixture({ list_research_folders: read });
    await expect(scope.tools.execute_typescript.execute!({ code: 'const values = await Promise.all(Array.from({length: 9}, () => external_list_research_folders({}))); return values.reduce((a,b) => a+b, 0);' }, invocation()))
      .resolves.toMatchObject({ success: true, result: 9 });
    expect(peak).toBeLessThanOrEqual(4);
    await expect(scope.tools.execute_typescript.execute!({ code: 'for (let i=0; i<33; i++) await external_list_research_folders({}); return 33;' }, invocation("too-many")))
      .resolves.toMatchObject({ success: false, code: "AGENT_LIMIT" });
  });

  it.each([
    'return await external_run_experiment({});',
    'return await external_execute_typescript({code: "return 42"});',
    'return await external_unknown_tool({});',
  ])("keeps commands, recursion and undiscovered capabilities outside the program: %s", async code => {
    const read = createTool({ id: "list_research_folders", description: "Read", inputSchema: z.object({}), execute: async () => 42 });
    const { scope } = fixture({ list_research_folders: read });
    await expect(scope.tools.execute_typescript.execute!({ code }, invocation()))
      .resolves.toMatchObject({ success: false, code: "TOOL_REJECTION" });
    expect(scope.hasFatalToolFailure()).toBe(false);
  });

  it("retains successful reads when another read has a recoverable business rejection", async () => {
    const failures = new Map<string, McpToolFailure>();
    const read = createTool({ id: "list_research_folders", description: "Read", inputSchema: z.object({ missing: z.boolean() }),
      execute: async (input, context) => {
        if (!input.missing) return { value: 42 };
        failures.set(context.agent!.toolCallId, { code: "TOOL_REJECTION", fatal: false });
        return { isError: true, code: "NOT_FOUND" };
      } });
    const { scope, activity, onFatal } = fixture({ list_research_folders: read }, failures);
    await expect(scope.tools.execute_typescript.execute!({ code: 'const rows = await Promise.all([false, true].map(missing => external_list_research_folders({missing}))); return rows.filter(row => !row.isError);' }, invocation()))
      .resolves.toMatchObject({ success: true, result: [{ value: 42 }] });
    expect(activity.filter(item => item.status === "complete")).toHaveLength(1);
    expect(activity.filter(item => item.status === "failed")).toHaveLength(1);
    expect(onFatal).not.toHaveBeenCalled();
  });

  it("preserves the failure of an unchanged rejected read returned by the program", async () => {
    const failures = new Map<string, McpToolFailure>();
    const read = createTool({ id: "list_research_folders", description: "Read", inputSchema: z.object({}),
      execute: async (_input, context) => {
        failures.set(context.agent!.toolCallId, { code: "MCP_TRANSIENT", fatal: false });
        return { isError: true, code: "TEMPORARILY_UNAVAILABLE", retry_after_seconds: 3 };
      } });
    const { scope, onFatal } = fixture({ list_research_folders: read }, failures);
    await expect(scope.tools.execute_typescript.execute!({ code: 'return await external_list_research_folders({});' }, invocation()))
      .resolves.toMatchObject({ code: "MCP_TRANSIENT", "thesistrace/agent-tool-outcome": "failed" });
    expect(scope.toolFailure("outer")).toEqual({ code: "MCP_TRANSIENT", fatal: false });
    expect(onFatal).not.toHaveBeenCalled();
  });

  it.each([
    "/*" + "x".repeat(64 * 1024) + "*/ return 1;",
    'return "x".repeat(256 * 1024);',
    'try { await external_list_research_folders({value: "x".repeat(70000)}); } catch {} return 42;',
    'for (let i = 0; i < 17; i++) await external_list_research_folders({}); return 42;',
  ])("makes source, final-result and cumulative read budgets fatal", async code => {
    const read = createTool({ id: "list_research_folders", description: "Read", inputSchema: z.object({}), execute: async () => "x".repeat(512 * 1024 - 32) });
    const { scope, onFatal } = fixture({ list_research_folders: read });
    await expect(scope.tools.execute_typescript.execute!({ code }, invocation()))
      .resolves.toMatchObject({ success: false, code: "AGENT_LIMIT" });
    expect(scope.hasFatalToolFailure()).toBe(true);
    expect(onFatal).toHaveBeenCalledWith("AGENT_LIMIT");
  });

  it("cancels active and queued reads on Stop without starting additional requests", async () => {
    let started = 0;
    let ready!: () => void;
    const fourStarted = new Promise<void>(resolve => { ready = resolve; });
    const read = createTool({ id: "list_research_folders", description: "Read", inputSchema: z.object({}),
      execute: async (_input, context) => {
        if (++started === 4) ready();
        return new Promise((_resolve, reject) => context.abortSignal!.addEventListener("abort", () => reject(context.abortSignal!.reason), { once: true }));
      } });
    const { scope, controller, activity, onFatal } = fixture({ list_research_folders: read });
    const result = scope.tools.execute_typescript.execute!({ code: 'return await Promise.all(Array.from({length: 12}, () => external_list_research_folders({})));' }, invocation());
    const stopped = expect(result).rejects.toMatchObject({ code: "AGENT_RUN_INTERRUPTED" });
    await fourStarted;
    controller.abort();
    await stopped;
    expect(started).toBe(4);
    expect(activity.filter(item => item.status === "failed")).toHaveLength(4);
    expect(onFatal).not.toHaveBeenCalled();
  });

  it("admits at most eight programs on a Host and releases capacity after Stop", async () => {
    const host = createResearchCodeModeHost();
    const controllers = Array.from({ length: 8 }, () => new AbortController());
    let started = 0;
    let ready!: () => void;
    const allStarted = new Promise<void>(resolve => { ready = resolve; });
    const blocked = createTool({ id: "list_research_folders", description: "Read", inputSchema: z.object({}),
      execute: async (_input, context) => {
        if (++started === 8) ready();
        return new Promise((_resolve, reject) => context.abortSignal!.addEventListener("abort", () => reject(context.abortSignal!.reason), { once: true }));
      } });
    const tools = { list_research_folders: blocked };
    const forRun = (controller: AbortController) => host.forRun({ mcpRun: { tools, close: async () => {},
      toolFailure: () => undefined, hasFatalToolFailure: () => false }, signal: controller.signal,
      deadline: performance.now() + 30_000, onFatal: () => {}, onActivity: () => {} });
    const executions = controllers.map((controller, index) => forRun(controller).tools.execute_typescript.execute!({ code: 'return await external_list_research_folders({});' }, invocation(`outer-${index}`)));
    const settled = Promise.allSettled(executions);
    try {
      await allStarted;
      await expect(forRun(new AbortController()).tools.execute_typescript.execute!({ code: "return 42;" }, invocation("overflow")))
        .resolves.toMatchObject({ success: false, code: "AGENT_CAPACITY" });
      expect(started).toBe(8);
    } finally {
      controllers.forEach(controller => controller.abort());
      await settled;
    }
    await expect(forRun(new AbortController()).tools.execute_typescript.execute!({ code: "return 42;" }, invocation("available")))
      .resolves.toMatchObject({ success: true, result: 42 });
  });

  it("rejects a second simultaneous program in one Run and cancels its active program", async () => {
    let ready!: () => void;
    const started = new Promise<void>(resolve => { ready = resolve; });
    const read = createTool({ id: "list_research_folders", description: "Read", inputSchema: z.object({}),
      execute: async (_input, context) => {
        ready();
        return new Promise((_resolve, reject) => context.abortSignal!.addEventListener("abort", () => reject(context.abortSignal!.reason), { once: true }));
      } });
    const { scope, onFatal } = fixture({ list_research_folders: read });
    const first = scope.tools.execute_typescript.execute!({ code: 'return await external_list_research_folders({});' }, invocation("first"));
    await started;
    await expect(scope.tools.execute_typescript.execute!({ code: "return 42;" }, invocation("second")))
      .resolves.toMatchObject({ code: "AGENT_CAPACITY" });
    await expect(first).resolves.toMatchObject({ code: "AGENT_CAPACITY" });
    expect(scope.toolFailure("first")).toEqual({ code: "AGENT_CAPACITY", fatal: true });
    expect(onFatal).toHaveBeenCalledOnce();
  });

  it("bounds execution by the remaining Run deadline", async () => {
    const read = createTool({ id: "list_research_folders", description: "Read", inputSchema: z.object({}), execute: async () => 42 });
    const onFatal = vi.fn();
    const scope = createResearchCodeModeHost().forRun({ mcpRun: { tools: { list_research_folders: read },
      close: async () => {}, toolFailure: () => undefined, hasFatalToolFailure: () => false },
      signal: new AbortController().signal, deadline: performance.now() + 25, onFatal, onActivity: () => {} });
    await expect(scope.tools.execute_typescript.execute!({ code: "while (true) {}" }, invocation()))
      .resolves.toMatchObject({ code: "AGENT_LIMIT" });
    expect(onFatal).toHaveBeenCalledWith("AGENT_LIMIT");
  });
});

function invocation(id = "outer", requestContext = new RequestContext()) {
  return { requestContext, observe: noopObserve,
    agent: { agentId: "research", toolCallId: id, messages: [], suspend: async () => {} } };
}

function fixture(tools: DiscoveredMcpTools, failures = new Map<string, McpToolFailure>()) {
  const activity: CodeModeActivity[] = [];
  const onFatal = vi.fn();
  const controller = new AbortController();
  const scope = createResearchCodeModeHost().forRun({ mcpRun: { tools,
    close: async () => {}, toolFailure: id => failures.get(id), hasFatalToolFailure: () => [...failures.values()].some(failure => failure.fatal) },
    signal: controller.signal, deadline: performance.now() + 30_000, onFatal, onActivity: value => activity.push(value) });
  return { scope, activity, onFatal, controller };
}
