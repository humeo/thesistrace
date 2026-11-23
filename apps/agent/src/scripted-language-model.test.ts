import { catalogPage } from "../test-fixtures/batch-research.js";
import type { LanguageModelV3CallOptions } from "@ai-sdk/provider";
import { expect, test } from "vitest";

import {
  appendExchange,
  runScriptedTrajectory,
  scriptedCallOptions as researchOptions,
  type RecordedToolCall,
} from "../test-fixtures/scripted-trajectory.js";

import {
  SCRIPTED_ADMISSION_REPAIR_IDEA_PROMPT,
  SCRIPTED_AMBIGUOUS_IDEA_PROMPT,
  SCRIPTED_FACTOR_IDEA_PROMPT,
  SCRIPTED_FORMULA_REPAIR_IDEA_PROMPT,
  SCRIPTED_INVALID_A2UI_PROMPT,
  SCRIPTED_INVALID_A2UI_TOP_LEVEL_PROMPT,
  SCRIPTED_INVALID_A2UI_DATA_PROMPT,
  SCRIPTED_A2UI_PROPOSAL_PROMPT,
  SCRIPTED_RETRY_INTERRUPTED_PROMPT,
  SCRIPTED_RESUME_RESEARCH_PROMPT,
  SCRIPTED_STRATEGY_IDEA_PROMPT,
  SCRIPTED_SUBMIT_ONLY_IDEA_PROMPT,
  SCRIPTED_TOOL_PROMPT,
  ScriptedLanguageModel,
} from "./scripted-language-model.js";
import { RunUsageCapture } from "./usage-capture.js";
import { GuardedLanguageModel, RunModelObservation } from "./guarded-language-model.js";

const callOptions = {
  prompt: [{ role: "user" as const, content: [{ type: "text" as const, text: "idea" }] }],
};

test("streams deterministic chunks and captures the provider-reported usage", async () => {
  const capture = new RunUsageCapture();
  const model = new GuardedLanguageModel(
    new ScriptedLanguageModel("scripted-v1"),
    new RunModelObservation(capture),
    { contextWindow: 65_536, maxOutputTokens: 128_000 },
  );
  const result = await model.doStream(callOptions);
  const parts = [];
  const reader = result.stream.getReader();
  for (;;) {
    const part = await reader.read();
    if (part.done) break;
    parts.push(part.value);
  }

  const text = parts
    .filter((part) => part.type === "text-delta")
    .map((part) => part.delta)
    .join("");
  expect(text.trim().length).toBeGreaterThan(0);
  expect(Buffer.byteLength(text, "utf8")).toBeLessThanOrEqual(512);
  expect(capture.value()).toMatchObject({
    inputTokens: { total: 11 },
    outputTokens: { reasoning: 0, text: 12, total: 12 },
  });
});

test("fails deterministically without leaking a synthetic response", async () => {
  const model = new ScriptedLanguageModel("scripted-failure-v1", "throw-before-stream");
  await expect(model.doStream(callOptions)).rejects.toThrow(
    "SCRIPTED_MODEL_FAILURE_INTERNAL_DETAIL",
  );
  await expect(model.doGenerate(callOptions)).rejects.toThrow(
    "SCRIPTED_MODEL_FAILURE_INTERNAL_DETAIL",
  );
});

test("calls a discovered no-argument Tool and then explains its result", async () => {
  const model = new ScriptedLanguageModel("scripted-v1");
  const firstOptions = {
    prompt: [{
      content: [{ type: "text" as const, text: SCRIPTED_TOOL_PROMPT }],
      role: "user" as const,
    }],
    tools: [{ type: "function", name: "lookup_catalog", inputSchema: { type: "object", properties: {} } }, {
      description: "Read the research context",
      inputSchema: { additionalProperties: false, properties: {}, type: "object" },
      name: "list_research_folders",
      type: "function" as const,
    }],
  } satisfies LanguageModelV3CallOptions;
  const first = await readParts(await model.doStream(firstOptions));
  expect(first).toContainEqual({
    input: JSON.stringify({ code: "return await external_list_research_folders({});" }),
    toolCallId: "scripted-tool-call-1",
    toolName: "execute_typescript",
    type: "tool-call",
  });

  const second = await readParts(await model.doStream({
    ...firstOptions,
    prompt: [
      ...firstOptions.prompt,
      {
        content: [{
          input: {},
          toolCallId: "scripted-tool-call-1",
          toolName: "list_research_folders",
          type: "tool-call" as const,
        }],
        role: "assistant" as const,
      },
      {
        content: [{
          output: { type: "json" as const, value: { dataset: "secret-server-result" } },
          toolCallId: "scripted-tool-call-1",
          toolName: "list_research_folders",
          type: "tool-result" as const,
        }],
        role: "tool" as const,
      },
    ],
  }));
  const explanation = second
    .filter((part) => part.type === "text-delta")
    .map((part) => part.delta)
    .join("");
  expect(explanation.trim().length).toBeGreaterThan(0);
  expect(Buffer.byteLength(explanation, "utf8")).toBeLessThanOrEqual(512);
  expect(explanation).not.toContain("secret-server-result");

  const repeated = await readParts(await model.doStream({
    ...firstOptions,
    prompt: [
      ...firstOptions.prompt,
      {
        content: [{
          input: {},
          toolCallId: "scripted-tool-call-1",
          toolName: "list_research_folders",
          type: "tool-call" as const,
        }],
        role: "assistant" as const,
      },
      {
        content: [{
          output: { type: "json" as const, value: { dataset: "first-result" } },
          toolCallId: "scripted-tool-call-1",
          toolName: "list_research_folders",
          type: "tool-result" as const,
        }],
        role: "tool" as const,
      },
      {
        content: [{ type: "text" as const, text: SCRIPTED_TOOL_PROMPT }],
        role: "user" as const,
      },
    ],
  }));
  expect(repeated).toContainEqual({
    input: JSON.stringify({ code: "return await external_list_research_folders({});" }),
    toolCallId: "scripted-tool-call-2",
    toolName: "execute_typescript",
    type: "tool-call",
  });
});

test.each([
  SCRIPTED_INVALID_A2UI_PROMPT,
  SCRIPTED_INVALID_A2UI_TOP_LEVEL_PROMPT,
  SCRIPTED_INVALID_A2UI_DATA_PROMPT,
])("attempts one deterministic unsafe A2UI surface and then continues safely: %s", async (prompt) => {
  const model = new ScriptedLanguageModel("scripted-v1");
  const firstOptions = researchOptions(prompt, researchTools(true));
  const first = await readParts(await model.doStream(firstOptions));
  const toolCall = first.find((part) => part.type === "tool-call");
  expect(toolCall).toMatchObject({
    toolName: "render_a2ui",
    type: "tool-call",
  });
  if (toolCall?.type !== "tool-call") throw new Error("Expected unsafe A2UI Tool call");
  expect(toolCall.input).toContain("MALICIOUS_A2UI_SHOULD_NOT_RENDER");
  appendExchange(
    firstOptions,
    toolCall.toolCallId,
    toolCall.toolName,
    JSON.parse(toolCall.input) as Record<string, unknown>,
    { error: true, message: "INVALID_RESEARCH_A2UI" },
  );

  const second = await readParts(await model.doStream(firstOptions));
  const text = second
    .filter((part) => part.type === "text-delta")
    .map((part) => part.delta)
    .join("");
  expect(text).toContain("unsafe research surface was rejected");
  expect(text).not.toContain("MALICIOUS_A2UI_SHOULD_NOT_RENDER");
  expect(second.some((part) => part.type === "tool-call")).toBe(false);

  firstOptions.prompt.push({
    content: [{ type: "text", text }],
    role: "assistant",
  }, {
    content: [{ type: "text", text: "Continue after rejecting that unsafe surface." }],
    role: "user",
  });
  const continuation = await readParts(await model.doStream(firstOptions));
  expect(continuation
    .filter((part) => part.type === "text-delta")
    .map((part) => part.delta)
    .join(""))
    .toBe("I can help turn that idea into a testable Alpha.");
});

test("emits a supported display-only proposal and completes without redundant prose", async () => {
  const trajectory = await runResearchTrajectory(SCRIPTED_A2UI_PROPOSAL_PROMPT, ({ name }) => {
    expect(name).toBe("render_a2ui");
    return { rendered: true };
  }, true);
  expect(trajectory.calls).toHaveLength(1);
  expect(trajectory.calls[0]?.input).toMatchObject({ view: "alpha_proposal", proposal: {
    title: "Renderer acceptance sample — not research evidence", formula: "rank(close)",
  } });
  expect(trajectory.text).toBe("");
});

test("verifies the polled identity before reporting status", async () => {
  const result = await runResearchTrajectory(SCRIPTED_FACTOR_IDEA_PROMPT, call => call.name === "get_experiment"
    ? {experiment_id:"run_aaaaaaaaaaaaaaaaaaaa",state:"running"} : fixture(call), true);
  expect(result.calls.filter(c => c.name === "render_a2ui").map(c => c.input.view)).toEqual(["alpha_proposal","research_runs"]);
  expect(result.calls.at(-1)?.name).toBe("get_experiment");
});

const ID = "run_0123456789abcdef0123";
const REF = "result.factor";
const HASH = "f".repeat(64);
type Call = RecordedToolCall & {occurrence:number};

function fixture(call: Call): Record<string, unknown> {
  switch (call.name) {
    case "list_research_folders": return {items:[{folder_id:"folder_default",kind:"default"}],next_cursor:null};
    case "lookup_catalog": return catalogPage();
    case "validate_plan": return {valid:true,scope:"complete",compile_hash:HASH,issues:[]};
    case "run_experiment": return {experiment_id:ID,state:"queued",replayed:false,poll_after_ms:2000};
    case "get_experiment": return {experiment_id:ID,state:"succeeded",result_ref:REF};
    case "read_result": return {result_ref:REF,table:call.input.table,rows:[{values:{
      metric_id: call.input.table === "factor_summary" ? "mean_daily_rank_ic" : "total_return",value:0.12,
    }}],next_cursor:null};
    case "render_a2ui": return {rendered:true,a2ui_operations:[]};
    default: throw new Error(`Unexpected ${call.name}`);
  }
}

test.each([[SCRIPTED_FACTOR_IDEA_PROMPT,"factor_evaluation","factor_summary"],
  [SCRIPTED_STRATEGY_IDEA_PROMPT,"strategy_backtest","portfolio_summary"]] as const)(
  "runs a %s from its validated input to the matching immutable report", async (prompt,kind,table) => {
    const result = await runResearchTrajectory(prompt, call => call.name === "get_experiment" && call.occurrence === 1
      ? {experiment_id:ID,state:"running",poll_after_ms:2000} : fixture(call),true);
    const submit = result.calls.find(c => c.name === "run_experiment")!.input;
    const preview = result.calls.find(c => c.name === "validate_plan")!.input;
    expect(submit).toMatchObject({plan:preview.plan,run:(preview.context as {run:unknown}).run,
      expected_compile_hash:HASH,folder_id:"folder_default",request_id:expect.any(String)});
    expect(submit.plan).toMatchObject({task:{kind}});
    expect(result.calls.filter(c => c.name === "read_result").map(c => c.input)).toEqual([{result_ref:REF,table}]);
    expect(result.calls.filter(c => c.name === "render_a2ui").map(c => c.input.view)).toEqual([
      "alpha_proposal","research_runs","research_runs","research_runs",
    ]);
    expect(result.waits).toEqual([2,2]);
    expect(result.text).toContain("0.12");
  }
);

test.each([SCRIPTED_FORMULA_REPAIR_IDEA_PROMPT,SCRIPTED_ADMISSION_REPAIR_IDEA_PROMPT])("corrects %s before its only write", async prompt => {
  const result = await runResearchTrajectory(prompt,call => call.name === "validate_plan" && call.occurrence === 1
    ? {valid:false,issues:[{code:prompt===SCRIPTED_FORMULA_REPAIR_IDEA_PROMPT ? "UNKNOWN_IDENTIFIER":"INSUFFICIENT_CALCULATION_WARMUP",path:"/context/run/period/decision_from"}]}
    : fixture(call));
  const previews = result.calls.filter(c => c.name === "validate_plan");
  expect(previews).toHaveLength(2);
  expect(previews[0]!.input).not.toEqual(previews[1]!.input);
  expect(result.calls.filter(c => c.name === "run_experiment")).toHaveLength(1);
  expect(result.calls.find(c => c.name === "run_experiment")!.input).toMatchObject({plan:previews[1]!.input.plan});
});

test("reads the SDK text envelope and asks for a historical preview",async () => {
  const request = researchOptions(SCRIPTED_FACTOR_IDEA_PROMPT,researchTools());
  for (const name of ["list_research_folders","lookup_catalog"]) {
    appendMcpTextExchange(request,name,name,{},fixture({name,input:{},occurrence:1}));
  }
  const result = await new ScriptedLanguageModel("test").doGenerate(request);
  const call = result.content.find(part => part.type === "tool-call");
  expect(call?.type === "tool-call" && JSON.parse(call.input).code).toContain("external_validate_plan(");
});

test.each(["INVALID_PLAN","STATE_CONFLICT","NOT_FOUND"])("returns %s without replaying a permanent rejection",async code => {
  const output = await runResearchTrajectory(SCRIPTED_FACTOR_IDEA_PROMPT,call => call.name === "run_experiment"
    ? {error:{code,retryable:false}} : fixture(call));
  expect(output.calls.filter(c => c.name === "run_experiment")).toHaveLength(1);
  expect(output.text).toContain(code);
});

test("follows retry guidance and preserves the exact admitted request",async () => {
  const output = await runResearchTrajectory(SCRIPTED_FACTOR_IDEA_PROMPT,call => call.name === "run_experiment" && call.occurrence === 1
    ? {error:{code:"TEMPORARILY_UNAVAILABLE",retryable:true,retry_after_ms:3000}} : fixture(call));
  const submissions=output.calls.filter(c => c.name === "run_experiment");
  expect(submissions).toHaveLength(2);
  expect(submissions[1]).toEqual(submissions[0]);
  expect(output.waits).toEqual([3,2]);
});

test.each([SCRIPTED_RESUME_RESEARCH_PROMPT,SCRIPTED_RETRY_INTERRUPTED_PROMPT])("reconstructs an uncertain command with its original identity for %s",async prompt => {
  const request = researchOptions(SCRIPTED_FACTOR_IDEA_PROMPT,researchTools());
  const interrupted = await runScriptedTrajectory(request,call => call.name === "run_experiment" ? {code:"MCP_TRANSIENT"} : fixture(call));
  const original = interrupted.calls.find(c => c.name === "run_experiment");
  expect(original).toBeDefined();
  request.prompt.push({role:"assistant",content:[{type:"text",text:"Agent Run identity: 00000000-0000-4000-8000-000000000099."}]},
    {role:"user",content:[{type:"text",text:prompt}]});
  const resumed = await runScriptedTrajectory(request,fixture);
  expect(resumed.calls.filter(c => c.name === "run_experiment")).toEqual([original]);
});

test("a submit-only session resumes polling its admission without resubmitting",async () => {
  const request=researchOptions(SCRIPTED_SUBMIT_ONLY_IDEA_PROMPT,researchTools());
  const initial=await runScriptedTrajectory(request,fixture);
  expect(initial.calls.at(-1)?.name).toBe("run_experiment");
  request.prompt.push({role:"user",content:[{type:"text",text:SCRIPTED_RESUME_RESEARCH_PROMPT}]});
  const pending=await runScriptedTrajectory(request,call => call.name === "get_experiment" ? {experiment_id:ID,state:"running",poll_after_ms:2000} : fixture(call));
  expect(pending.calls.filter(c => c.name === "get_experiment")).toHaveLength(6);
  request.prompt.push({role:"user",content:[{type:"text",text:SCRIPTED_RESUME_RESEARCH_PROMPT}]});
  const done=await runScriptedTrajectory(request,fixture);
  expect(done.calls.map(c => c.name)).toEqual(["get_experiment","read_result"]);
});

test.each(["failed","cancelled","unknown"])("does not invent a report for lifecycle %s",async state => {
  const result=await runResearchTrajectory(SCRIPTED_FACTOR_IDEA_PROMPT,call => call.name === "get_experiment" ? {experiment_id:ID,state,error:state === "failed" ? {code:"EXECUTION_FAILED",message:"worker failure"} : null} : fixture(call));
  expect(result.calls.at(-1)?.name).toBe("get_experiment");
  expect(result.text).not.toContain("0.12");
  if (state === "failed") expect(result.text).toContain(`Experiment ${ID} is failed`);
});

test("keeps explicitly missing metrics distinct from zero and verifies the report identity",async () => {
  for(const ref of [REF,"wrong"]) {
    const result=await runResearchTrajectory(SCRIPTED_FACTOR_IDEA_PROMPT,call => call.name === "read_result"
      ? {result_ref:ref,table:call.input.table,rows:[{values:{metric_id:"mean_daily_rank_ic",value:null,reason:"no_valid_sessions"}}]}
      : fixture(call));
    expect(result.text.includes("no_valid_sessions")).toBe(ref===REF);
  }
});

test("requires a provider identity, usable coverage and an unambiguous intent before submitting",async () => {
  const request=researchOptions(SCRIPTED_FACTOR_IDEA_PROMPT,researchTools());
  request.prompt=request.prompt.filter(message => message.role!=="assistant");
  const noKey=await runScriptedTrajectory(request,fixture);
  expect(noKey.calls.some(c=>c.name==="run_experiment")).toBe(false);
  const noData=await runResearchTrajectory(SCRIPTED_FACTOR_IDEA_PROMPT,call=>call.name==="lookup_catalog"?{items:[]}:fixture(call));
  expect(noData.calls.some(c=>c.name==="run_experiment")).toBe(false);
  const ambiguous=await runResearchTrajectory(SCRIPTED_AMBIGUOUS_IDEA_PROMPT,fixture);
  expect(ambiguous.calls).toEqual([]);
  expect(ambiguous.text).toContain("?");
});

async function readParts(
  result: Awaited<ReturnType<ScriptedLanguageModel["doStream"]>>,
) {
  const parts = [];
  const reader = result.stream.getReader();
  for (;;) {
    const part = await reader.read();
    if (part.done) return parts;
    parts.push(part.value);
  }
}

async function runResearchTrajectory(
  prompt: string,
  output: (call: RecordedToolCall & { occurrence: number }) => unknown,
  includeA2UI = false,
) {
  return runScriptedTrajectory(researchOptions(prompt, researchTools(includeA2UI)), output);
}

function researchTools(includeA2UI = false): NonNullable<LanguageModelV3CallOptions["tools"]> {
  const names = [
    "list_research_folders",
    "lookup_catalog",
    "validate_plan",
    "run_experiment",
    "get_experiment",
    "read_result",
  ];
  if (includeA2UI) names.push("render_a2ui");
  return names.map((name) => ({
    description: name,
    inputSchema: { additionalProperties: true, properties: {}, type: "object" },
    name,
    type: "function" as const,
  }));
}

function appendMcpTextExchange(
  options: LanguageModelV3CallOptions,
  toolCallId: string,
  toolName: string,
  input: Record<string, unknown>,
  output: Record<string, unknown>,
): void {
  options.prompt.push({
    content: [{ input, toolCallId, toolName, type: "tool-call" }],
    role: "assistant",
  });
  options.prompt.push({
    content: [{
      output: { type: "text", value: JSON.stringify(output) },
      toolCallId,
      toolName,
      type: "tool-result",
    }],
    role: "tool",
  });
}
