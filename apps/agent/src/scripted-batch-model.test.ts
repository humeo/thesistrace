import type { LanguageModelV3CallOptions } from "@ai-sdk/provider";
import { expect, test } from "vitest";

import {
  BATCH_ID,
  BATCH_TOOL_NAMES,
  CHILD_IDS,
  batchDetail,
  batchFixtureOutput,
} from "../test-fixtures/batch-research.js";
import {
  runScriptedTrajectory,
  scriptedCallOptions,
  type RecordedToolCall,
} from "../test-fixtures/scripted-trajectory.js";
import {
  SCRIPTED_AMBIGUOUS_BATCH_PROMPT,
  SCRIPTED_BATCH_LIST_PROMPT,
  SCRIPTED_BATCH_OBSERVATIONS_PROMPT,
  SCRIPTED_FACTOR_BATCH_PROMPT,
  SCRIPTED_RESUME_BATCH_PROMPT,
  SCRIPTED_STRATEGY_SWEEP_PROMPT,
} from "./scripted-language-model.js";

test.each([
  ["factor_evaluation", SCRIPTED_FACTOR_BATCH_PROMPT],
  ["strategy_sweep", SCRIPTED_STRATEGY_SWEEP_PROMPT],
] as const)(
  "submits two %s experiments with one scope and reads both immutable results",
  async (mode, prompt) => {
    const result = await runScriptedTrajectory(options(prompt), (call) => batchFixtureOutput(mode, call));
    const input = result.calls.find((c) => c.name === "submit_research_batch")!.input;
    expect(input).toMatchObject({
      batch_kind: mode,
      request_id: "agent_00000000000040008000000000000041_batch_v1",
      scope: { data_ref: "snapshot.local", universe_ref: "top1000", period: { decision_to: "2024-01-31" } },
    });
    expect(input.items).toHaveLength(2);
    const items = input.items as Array<{
      plan: { task: { signal?: { expression: string }; strategy?: { policy: { k: number } } } };
    }>;
    if (mode === "strategy_sweep") expect(items.map((i) => i.plan.task.strategy?.policy.k)).toEqual([5, 10]);
    else expect(items.map((i) => i.plan.task.signal?.expression)).toEqual(["rank(close)", "-rank(close)"]);
    expect(result.calls.filter((c) => c.name === "read_result").map((c) => c.input.result_ref)).toEqual([
      "result.first",
      "result.second",
    ]);
    expect(result.calls.find((c) => c.name === "render_a2ui")?.input).toEqual({
      view: "research_runs",
      runIds: CHILD_IDS,
    });
    expect(result.text).toContain("0.12");
  },
);

test.each(["failed", "cancelled"])(
  "keeps the successful sibling when the other child is %s",
  async (state) => {
    const result = await trajectory((call) => {
      if (call.name !== "get_research_batch") return batchFixtureOutput("factor_evaluation", call);
      const detail = batchDetail("factor_evaluation");
      return { ...detail, items: [detail.items[0], { ...detail.items[1], state, result_ref: null }] };
    });
    expect(result.calls.filter((c) => c.name === "read_result").map((c) => c.input.result_ref)).toEqual([
      "result.first",
    ]);
    expect(result.text).toContain(state);
  },
);

test.each(["INVALID_INPUT", "INVALID_PLAN", "QUOTA_EXCEEDED"])(
  "returns %s without retrying an invalid batch",
  async (code) => {
    const result = await trajectory((call) =>
      call.name === "submit_research_batch"
        ? { error: { code, retryable: false } }
        : batchFixtureOutput("factor_evaluation", call),
    );
    expect(result.calls.filter((c) => c.name === "submit_research_batch")).toHaveLength(1);
    expect(result.calls.some((c) => c.name === "read_result")).toBe(false);
    expect(result.text).toContain(code);
  },
);

test("transient submission repeats exactly the same request and ordered item keys", async () => {
  const output = await trajectory((call) =>
    call.name === "submit_research_batch" && call.occurrence === 1
      ? { error: { code: "TEMPORARILY_UNAVAILABLE", retry_after_ms: 3000 } }
      : batchFixtureOutput("factor_evaluation", call),
  );
  const submissions = output.calls.filter((call) => call.name === "submit_research_batch");
  expect(submissions).toHaveLength(2);
  expect(submissions[1]?.input).toEqual(submissions[0]?.input);
  expect(output.waits).toContain(3);
});

test("an explicitly resumed disconnected admission replays its original command even under a new Agent Run", async () => {
  const request = options(SCRIPTED_FACTOR_BATCH_PROMPT);
  const interrupted = await runScriptedTrajectory(request, (call) =>
    call.name === "submit_research_batch"
      ? { code: "MCP_TRANSIENT" }
      : batchFixtureOutput("factor_evaluation", call),
  );
  const original = interrupted.calls.find((call) => call.name === "submit_research_batch");
  expect(original).toBeDefined();
  request.prompt.push({
    role: "assistant",
    content: [{ type: "text", text: "Agent Run identity: 00000000-0000-4000-8000-000000000099." }],
  });
  followUp(request, SCRIPTED_RESUME_BATCH_PROMPT);
  const resumed = await runScriptedTrajectory(request, (call) =>
    batchFixtureOutput("factor_evaluation", call),
  );
  expect(resumed.calls[0]).toEqual(original);
  expect(resumed.calls.filter((call) => call.name === "submit_research_batch")).toHaveLength(1);
  expect(resumed.text).toContain(BATCH_ID);
  // PostgreSQL JSONB may normalize nested object key order. This is still the
  // same successful replay, not another unresolved admission to repeat.
  for (const message of request.prompt) {
    if (message.role !== "assistant") continue;
    for (const part of message.content) {
      if (part.type !== "tool-call" || part.toolName !== "submit_research_batch") continue;
      const input = part.input as Record<string, unknown>;
      if (Array.isArray(input.items)) {
        input.items = input.items.map((item: Record<string, unknown>) =>
          Object.fromEntries(Object.entries(item).reverse()),
        );
      }
      break;
    }
    // Change only the original failed admission, not the successful replay.
    if (
      message.content.some((part) => part.type === "tool-call" && part.toolName === "submit_research_batch")
    )
      break;
  }
  followUp(request, SCRIPTED_RESUME_BATCH_PROMPT);
  const reattached = await runScriptedTrajectory(request, (call) =>
    batchFixtureOutput("factor_evaluation", call),
  );
  expect(reattached.calls.some((call) => call.name === "submit_research_batch")).toBe(false);
});

test("the fixture uses List discovery and clarifies missing comparison intent", async () => {
  const listed = await runScriptedTrajectory(options(SCRIPTED_BATCH_LIST_PROMPT), (call) =>
    batchFixtureOutput("factor_evaluation", call),
  );
  expect(listed.calls.map((call) => call.name)).toEqual(["list_research_batches"]);
  expect(listed.text).toContain(BATCH_ID);
  const clarified = await runScriptedTrajectory(options(SCRIPTED_AMBIGUOUS_BATCH_PROMPT), () => {
    throw new Error("No Tool needed");
  });
  expect(clarified.calls).toEqual([]);
  expect(clarified.text).toMatch(/Which.*compare/);
});

test("a missing discovered capability never becomes a fabricated Tool call", async () => {
  const request = options(SCRIPTED_FACTOR_BATCH_PROMPT);
  request.tools = request.tools?.filter((tool) => tool.name !== "submit_research_batch");
  const output = await runScriptedTrajectory(request, (call) =>
    batchFixtureOutput("factor_evaluation", call),
  );
  expect(output.calls.some((call) => call.name === "submit_research_batch")).toBe(false);
  expect(output.text).toContain("did not provide");
});

test("List errors retain their meaning instead of creating an endless discovery loop", async () => {
  const output = await runScriptedTrajectory(options(SCRIPTED_BATCH_LIST_PROMPT), () => ({
    code: "FORBIDDEN",
  }));
  expect(output.calls).toHaveLength(1);
  expect(output.text).toContain("FORBIDDEN");
});

test("refuses mismatched report references, duplicate keys and repeated observation cursors", async () => {
  const mismatched = await trajectory((call) =>
    call.name === "read_result"
      ? { result_ref: "different", table: call.input.table, rows: [] }
      : batchFixtureOutput("factor_evaluation", call),
  );
  expect(mismatched.text).toContain("incomplete");
  const duplicate = await trajectory((call) => {
    if (call.name !== "get_research_batch") return batchFixtureOutput("factor_evaluation", call);
    const detail = batchDetail("factor_evaluation");
    return { ...detail, items: [detail.items[0], detail.items[0]] };
  });
  expect(duplicate.text).toContain("incomplete");
  const reversed = await trajectory(call => {
    if (call.name !== "get_research_batch") return batchFixtureOutput("factor_evaluation", call);
    const detail = batchDetail("factor_evaluation");
    return {...detail, items:[...detail.items].reverse()};
  });
  expect(reversed.text).toContain("incomplete");
  const request = options(SCRIPTED_STRATEGY_SWEEP_PROMPT);
  await runScriptedTrajectory(request, (call) => batchFixtureOutput("strategy_sweep", call));
  followUp(request, SCRIPTED_BATCH_OBSERVATIONS_PROMPT);
  const repeated = await runScriptedTrajectory(request, (call) => ({
    ...batchFixtureOutput("strategy_sweep", call),
    ...(call.name === "read_result" ? { next_cursor: "same" } : {}),
  }));
  expect(repeated.calls.filter((c) => c.name === "read_result")).toHaveLength(2);
  expect(repeated.text).toContain("incomplete");
});

function options(prompt: string): LanguageModelV3CallOptions {
  return scriptedCallOptions(
    prompt,
    [...BATCH_TOOL_NAMES, "render_a2ui"].map((name) => ({
      type: "function",
      name,
      description: name,
      inputSchema: { type: "object", properties: {}, additionalProperties: true },
    })),
  );
}

function trajectory(resolve: (call: RecordedToolCall & { occurrence: number }) => unknown) {
  return runScriptedTrajectory(options(SCRIPTED_FACTOR_BATCH_PROMPT), resolve);
}

function followUp(request: LanguageModelV3CallOptions, prompt: string): void {
  request.prompt.push({ role: "user", content: [{ type: "text", text: prompt }] });
}
