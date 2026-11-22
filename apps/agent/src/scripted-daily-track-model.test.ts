import type { LanguageModelV3CallOptions } from "@ai-sdk/provider";
import { expect, test } from "vitest";

import {
  DAILY_TRACK_TOOL_NAMES,
  ORIGIN_RUN_ID,
  TRACK_ID,
  dailyTrackDetail,
  dailyTrackFixtureOutput,
} from "../test-fixtures/daily-track.js";
import {
  appendExchange,
  runScriptedTrajectory,
  scriptedCallOptions,
  type RecordedToolCall,
} from "../test-fixtures/scripted-trajectory.js";
import {
  SCRIPTED_LIST_DAILY_TRACKS_PROMPT,
  SCRIPTED_RELOAD_DAILY_TRACK_PROMPT,
  SCRIPTED_REFRESH_DAILY_TRACK_PROMPT,
  SCRIPTED_RESUME_DAILY_TRACK_PROMPT,
  SCRIPTED_START_DAILY_TRACK_PROMPT,
  SCRIPTED_STOP_DAILY_TRACK_PROMPT,
} from "./scripted-language-model.js";

const startPrompt = `Start daily tracking for ${ORIGIN_RUN_ID}.`;
const reloadPrompt = `Reload DailyTrack ${TRACK_ID}.`;
const refreshPrompt = `Refresh DailyTrack ${TRACK_ID}.`;
const retryPrompt = `Retry blocked DailyTrack ${TRACK_ID}.`;

test.each([false, true])(
  "starts a fresh account from a verified strategy plan, from thread=%s",
  async (fromThread) => {
    const request = options(fromThread ? SCRIPTED_START_DAILY_TRACK_PROMPT : startPrompt);
    if (fromThread) {
      request.prompt.pop();
      appendExchange(
        request,
        "origin",
        "get_experiment",
        { id: ORIGIN_RUN_ID },
        dailyTrackFixtureOutput({ name: "get_experiment", input: { id: ORIGIN_RUN_ID } }),
      );
      followUp(request, SCRIPTED_START_DAILY_TRACK_PROMPT);
    }
    const result = await runScriptedTrajectory(request, dailyTrackFixtureOutput);
    expect(result.calls.map((c) => c.name)).toEqual([
      "get_experiment",
      "lookup_catalog",
      "start_forward_test",
      "get_forward_test",
      "read_result",
      "render_a2ui",
    ]);
    expect(result.calls[2]!.input).toEqual({
      request_id: "agent_00000000000040008000000000000041_track_start_v1",
      plan: { plan_ref: "plan.source" },
      data_source_ref: "source.local",
      initial_state: { kind: "cash", currency: "CNY", amount: "100000.00" },
    });
    expect(result.calls.at(-1)!.input).toEqual({ view: "daily_track", trackId: TRACK_ID });
    expect(result.text).toContain("2024-01-31");
  },
);

test.each(["factor_evaluation", "queued", "failed", "cancelled", "running"])(
  "verifies eligibility before starting with %s",
  async (state) => {
    const result = await runScriptedTrajectory(options(startPrompt), (call) => ({
      ...dailyTrackFixtureOutput(call),
      kind: state === "factor_evaluation" ? state : "strategy_backtest",
      state: state === "factor_evaluation" ? "succeeded" : state,
    }));
    expect(result.calls.map((c) => c.name)).toEqual(["get_experiment"]);
  },
);

test.each(["get_experiment", "lookup_catalog", "start_forward_test", "get_forward_test", "read_result"])(
  "repeats a temporarily unavailable %s with the exact inputs",
  async (name) => {
    const result = await runScriptedTrajectory(options(startPrompt), (call) =>
      call.name === name && call.occurrence === 1
        ? { error: { code: "TEMPORARILY_UNAVAILABLE", retry_after_ms: 2000, retryable: true } }
        : dailyTrackFixtureOutput(call),
    );
    const calls = result.calls.filter((c) => c.name === name);
    expect(calls).toHaveLength(2);
    expect(calls[0]!.input).toEqual(calls[1]!.input);
    expect(result.waits).toContain(2);
  },
);

test.each(["STATE_CONFLICT", "FORBIDDEN", "NOT_FOUND", "IDEMPOTENCY_CONFLICT"])(
  "reports %s without repeating the command",
  async (code) => {
    const result = await runScriptedTrajectory(options(startPrompt), (call) =>
      call.name === "start_forward_test"
        ? { error: { code, retryable: false } }
        : dailyTrackFixtureOutput(call),
    );
    expect(result.calls.filter((c) => c.name === "start_forward_test")).toHaveLength(1);
    expect(result.text).toContain(code);
  },
);

test("bounds retries on unavailable dependencies", async () => {
  const result = await runScriptedTrajectory(options(startPrompt), () => ({
    error: { code: "TEMPORARILY_UNAVAILABLE", retryable: true, retry_after_ms: 2000 },
  }));
  expect(result.calls).toHaveLength(3);
  expect(result.waits).toEqual([2, 2]);
});

test.each([refreshPrompt, retryPrompt])("continues with one manual refresh for %s", async (prompt) => {
  const result = await runScriptedTrajectory(options(prompt), dailyTrackFixtureOutput);
  const command = result.calls.filter((c) => c.name === "refresh_forward_test");
  expect(command).toHaveLength(1);
  expect(result.calls.findIndex(call => call.name === "get_forward_test")).toBeLessThan(result.calls.indexOf(command[0]!));
  expect(command[0]!.input).toMatchObject({ id: TRACK_ID, request_id: expect.any(String) });
  expect(result.text).toContain(TRACK_ID);
});

test.each([startPrompt, refreshPrompt])(
  "resumes uncertain writes with their original key for %s",
  async (prompt) => {
    const request = options(prompt);
    const action = prompt === startPrompt ? "start_forward_test" : "refresh_forward_test";
    const interrupted = await runScriptedTrajectory(request, (call) =>
      call.name === action ? { code: "MCP_TRANSIENT" } : dailyTrackFixtureOutput(call),
    );
    const original = interrupted.calls.find((c) => c.name === action);
    expect(original).toBeDefined();
    request.prompt.push({
      role: "assistant",
      content: [{ type: "text", text: "Agent Run identity: 00000000-0000-4000-8000-000000000099." }],
    });
    followUp(request, SCRIPTED_RESUME_DAILY_TRACK_PROMPT);
    const resumed = await runScriptedTrajectory(request, dailyTrackFixtureOutput);
    expect(resumed.calls.filter((c) => c.name === action)).toEqual([original]);
    followUp(request, SCRIPTED_RESUME_DAILY_TRACK_PROMPT);
    expect(
      (await runScriptedTrajectory(request, dailyTrackFixtureOutput)).calls.some((c) => c.name === action),
    ).toBe(false);
  },
);

test("reads a bounded advance, reloads without a write and respects deployed capabilities", async () => {
  const request = options(reloadPrompt);
  const polling = await runScriptedTrajectory(request, (call) =>
    call.name === "get_forward_test" ? dailyTrackDetail("active", "running") : dailyTrackFixtureOutput(call),
  );
  expect(polling.calls.filter((c) => c.name === "get_forward_test")).toHaveLength(3);
  expect(polling.calls.some((c) => c.name === "refresh_forward_test")).toBe(false);
  followUp(request, SCRIPTED_STOP_DAILY_TRACK_PROMPT);
  request.tools = request.tools?.filter((tool) => tool.name !== "stop_forward_test");
  const denied = await runScriptedTrajectory(request, dailyTrackFixtureOutput);
  expect(denied.text).toContain("unavailable");
  expect(denied.calls).toEqual([]);
  const listed = await runScriptedTrajectory(
    options(SCRIPTED_LIST_DAILY_TRACKS_PROMPT),
    dailyTrackFixtureOutput,
  );
  expect(listed.calls.map((c) => c.name)).toEqual(["list_forward_tests"]);
  expect(listed.text).toContain(TRACK_ID);
});

function options(prompt: string): LanguageModelV3CallOptions {
  return scriptedCallOptions(
    prompt,
    [...DAILY_TRACK_TOOL_NAMES, "render_a2ui"].map((name) => ({
      type: "function",
      name,
      description: name,
      inputSchema: { type: "object", properties: {}, additionalProperties: true },
    })),
  );
}

function followUp(request: LanguageModelV3CallOptions, prompt: string): void {
  request.prompt.push({ role: "user", content: [{ type: "text", text: prompt }] });
}
