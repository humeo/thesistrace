import type { MastraDBMessage } from "@mastra/core/agent";
import { describe, expect, it, vi } from "vitest";

import { researchEvalMemoryFacts, type ResearchEvalMemoryExpectation } from "./research-eval-memory.js";
import { scriptedCodeModeBatch, scriptedCodeModeCall } from "./scripted-code-mode.js";

const run = {
  id: "run_0123456789abcdef0123", formula: "rank(close)", start_date: "2026-07-20", end_date: "2026-08-04",
  universe: "top300", neutralization: "none", research_kind: "factor_evaluation" as const,
};
const { id: _runId, ...runInput } = run;
const formula: ResearchEvalMemoryExpectation = { kind: "formula", original_formula: "rank(not_a_market_field)", run };
const admission: ResearchEvalMemoryExpectation = { kind: "admission", requested_start: "2010-01-04", run };
function message(index: number, name: string, args: Record<string, unknown>, result: Record<string, unknown>): MastraDBMessage {
  return {
    id: `message-${index}`, role: "assistant", createdAt: new Date(1000 * index),
    threadId: "433643b2-5aeb-42bc-bbff-f5db8a09f706", resourceId: "00000000-0000-4000-8000-000000000101",
    content: { format: 2, parts: [{ type: "tool-invocation", toolInvocation: {
      state: "result", toolCallId: `call-${index}`, toolName: `thesistrace_${name}`, args, result,
    } }] },
  };
}
function experiment(overrides: Record<string, unknown> = {}) {
  const spec = {...runInput, ...overrides};
  return {plan:{task:{kind:"factor_evaluation",signal:{expression:spec.formula,universe_ref:spec.universe,neutralization:spec.neutralization}}},
    run:{period:{decision_from:spec.start_date,decision_to:spec.end_date}}};
}
const bad = () => message(1, "validate_plan", experiment({formula:formula.original_formula}), {valid:false,issues:[{code:"UNKNOWN_IDENTIFIER",message:"private-eval-canary"}]});
const good = () => message(2, "validate_plan", experiment(), {valid:true,issues:[]});
const accepted = (input: Record<string, unknown> = {}) => message(3, "run_experiment", {...experiment(input),request_id:input.request_id ?? "corrected-request"}, {experiment_id:run.id,state:"queued",replayed:false});
const rejected = (input: Record<string, unknown> = {}, code="WARMUP_UNAVAILABLE") => message(1, "run_experiment",
  {...experiment({start_date:admission.requested_start,...input}),request_id:"original-request"},
  {error:{code:"INVALID_PLAN",issues:[{code,path:"/run/period/decision_from",message:"private-eval-canary"}]}});
function facts(history: MastraDBMessage[], expectation: ResearchEvalMemoryExpectation | null) {
  // Native Memory orders by its persisted clock, not the supplied array order.
  const timeline = history.map((item, index) => ({ ...item, id: `ordered-${index}`, createdAt: new Date(1000 * index) }));
  return researchEvalMemoryFacts(timeline, expectation);
}
function steps(...groups: MastraDBMessage[][]): MastraDBMessage {
  return { ...groups[0]![0]!, content: { format: 2, parts: groups.flatMap((group) => [
    { type: "step-start" as const }, ...group.flatMap((item) => item.content.parts),
  ]) } };
}
function pending(item: MastraDBMessage): MastraDBMessage {
  return { ...item, content: { format: 2, parts: item.content.parts.map((part) => {
    if (part.type !== "tool-invocation" || part.toolInvocation.state !== "result") return part;
    const { result: _result, ...call } = part.toolInvocation;
    return { ...part, toolInvocation: { ...call, state: "call" as const } };
  }) } };
}
function implicitFirstStep(...groups: MastraDBMessage[][]): MastraDBMessage {
  const history = steps(...groups);
  return { ...history, content: { ...history.content, parts: history.content.parts.slice(1) } };
}

describe("content-free native Memory outcome oracle", () => {
  it.each([false, true])("recognizes unchanged read-through programs without accepting forged read evidence; batch=%s", batch => {
    const encoded = (item: MastraDBMessage): MastraDBMessage => ({ ...item, content: { format: 2, parts: item.content.parts.map(part => {
      if (part.type !== "tool-invocation" || part.toolInvocation.state !== "result") return part;
      const call = part.toolInvocation;
      const named = { name: call.toolName.replace(/^thesistrace_/, ""), input: call.args as Record<string, unknown> };
      const read = scriptedCodeModeCall(named);
      const input = batch ? scriptedCodeModeBatch([named]).input : read.input;
      return read.name !== "execute_typescript" ? part : { ...part, toolInvocation: { ...call, toolName: read.name, args: input, result: { success: true, result: batch ? [call.result] : call.result, logs: [] } } };
    }) } });
    const history = [encoded(bad()), encoded(good()), accepted()];
    expect(facts(history, formula).formula_corrected).toBe(true);
    const goodPart = history[1]!.content.parts[0]!;
    if (goodPart.type !== "tool-invocation") throw new Error("Expected read-through fixture");
    goodPart.toolInvocation.args = { code: 'return {valid: true}; // external_diagnose_alpha_formula was never called' };
    expect(facts(history, formula).formula_corrected).toBe(false);
  });
  it("requires the same experiment to be pending and then complete in a subsequent read", () => {
    const expectation = { kind: "polling" as const, experiment_id: run.id };
    const get = (index: number, id: string, state: string) =>
      message(index, "get_experiment", { id }, { experiment_id: id, state });
    const pending = get(1, run.id, "queued"), done = get(2, run.id, "succeeded");
    expect(facts([pending, done], expectation).requested_sequence_verified).toBe(true);
    function filtered(index: number, state: string) {
      const m = message(index, "execute_typescript", { code: "const detail = await external_get_experiment({id}); return detail.state;" },
        { success: true, result: state, "thesistrace/research-reads": [{ experiment_id: run.id, state }] });
      const part = m.content.parts[0]!;
      if (part.type === "tool-invocation") part.toolInvocation.toolName = "execute_typescript";
      return m;
    }
    expect(facts([filtered(1, "queued"), filtered(2, "succeeded")], expectation).requested_sequence_verified).toBe(true);
    function inOneProgram(overlap: boolean) {
      const m = filtered(1, "succeeded");
      const part = m.content.parts[0]!;
      if (part.type === "tool-invocation") part.toolInvocation.result = {
        success: true, result: "succeeded", "thesistrace/research-reads": [
          { experiment_id: run.id, state: "queued", started: 1, finished: overlap ? 3 : 2 },
          { experiment_id: run.id, state: "succeeded", started: overlap ? 2 : 3, finished: 4 },
        ],
      };
      return m;
    }
    expect(facts([inOneProgram(false)], expectation).requested_sequence_verified).toBe(true);
    expect(facts([inOneProgram(true)], expectation).requested_sequence_verified).toBe(false);
    expect(facts([done, pending], expectation).requested_sequence_verified).toBe(false);
    expect(facts([pending, get(2, "other", "succeeded")], expectation).requested_sequence_verified).toBe(false);
  });
  it("ties exactly one refresh to its track and the newly published report", () => {
    const expectation = { kind: "forward-report" as const, forward_test_id: "track_target", result_ref: "new" };
    const initial = message(0, "get_forward_test", { id: "track_target" },
      { forward_test_id: "track_target", state: "active", result_ref: "prior" });
    const refresh = (i: number) => message(i, "refresh_forward_test", { id: "track_target" },
      { forward_test_id: "track_target", outcome: "queued", replayed: false });
    const current = message(2, "get_forward_test", { id: "track_target" },
      { forward_test_id: "track_target", result_ref: "new" });
    const read = (ref: string) => message(3, "read_result", { result_ref: ref }, { result_ref: ref });
    expect(facts([initial, refresh(1), current, read("new")], expectation).requested_sequence_verified).toBe(true);
    for (const history of [[initial, refresh(1), current, read("old")], [current, refresh(1), read("new")],
      [refresh(1), current, read("new")], [initial, refresh(1), current, read("new"), refresh(4)]]) {
      expect(facts(history, expectation).requested_sequence_verified).toBe(false);
    }
  });
  it("checks the actual global ranking and threshold units independently of prose", () => {
    const ids = Array.from({ length: 10 }, (_, index) => `run_${index.toString(16).padStart(20, "0")}`);
    const expectation: ResearchEvalMemoryExpectation = { kind: "query-ranking", run_ids: ids };
    const args = {limit:10, filters:{kinds:["strategy_backtest"],states:["succeeded"]},
      metric:{key:{id:"total_return",version:"1"}},order_by:{field:"metric",direction:"desc"}};
    const output = {items:ids.map(experiment_id => ({experiment_id}))};
    const queried = (input = args, result = output) => message(1, "list_experiments", input, result);
    const presented = message(2, "render_a2ui", { view: "research_runs", runIds: ids }, { ok: true });
    expect(facts([queried(), presented], expectation)).toMatchObject({
      ranked_results_inspected: true, ranked_results_presented: true,
    });
    const paged = [
      message(1, "list_experiments", { ...args, limit: 5 }, { items: output.items.slice(0, 5), next_cursor: "second" }),
      message(2, "list_experiments", { ...args, limit: 5, cursor: "second" }, { items: output.items.slice(5), next_cursor: "remaining" }),
    ];
    expect(facts(paged, expectation).ranked_results_inspected).toBe(true);
    expect(facts([...paged, message(3, "list_experiments", { ...args, cursor: "remaining" },
      { items: [{ experiment_id: "run_ffffffffffffffffffff" }], next_cursor: null })], expectation)
      .ranked_results_inspected).toBe(false);
    expect(facts([queried({ ...args, limit: 50 })], expectation).ranked_results_inspected).toBe(true);
    expect(facts([queried({ ...args, limit: 50 }, { items: [...output.items, { experiment_id: "run_ffffffffffffffffffff" }] })],
      expectation).ranked_results_inspected).toBe(false);
    expect(facts([queried(args, { items: [...output.items].reverse() })], expectation)
      .ranked_results_inspected).toBe(false);
    expect(facts([queried({...args,metric:{key:{id:"max_drawdown",version:"1"}}})],expectation).ranked_results_inspected).toBe(false);
    expect(facts([queried({...args,filters:{...args.filters,states:["running"]}})],expectation).ranked_results_inspected).toBe(false);
  });
  it("distinguishes invalid-to-valid Formula correction from two already-valid diagnoses", () => {
    expect(facts([bad(), good(), accepted()], formula)).toEqual({ formula_corrected: true, admission_corrected: false, unresolved_admission_rejection: false, batch_results_inspected: false, ranked_results_inspected: false, requested_sequence_verified: false, ranked_results_presented: false });
    for (const history of [[good(), good(), accepted()], [good(), bad(), accepted()], [accepted(), bad(), good()], [bad(), good()]]) {
      expect(facts(history, formula).formula_corrected).toBe(false);
    }
    expect(facts([bad(), good(), accepted({ formula: "-rank(close)" })], formula).formula_corrected).toBe(false);
  });
  it("requires real warmup rejection followed by a revised idempotency key and unchanged research", () => {
    expect(facts([rejected(), accepted()], admission)).toEqual({ formula_corrected: false, admission_corrected: true, unresolved_admission_rejection: false, batch_results_inspected: false, ranked_results_inspected: false, requested_sequence_verified: false, ranked_results_presented: false });
    for (const history of [
      [accepted()], [accepted(), rejected()], [bad(), good(), accepted()],
      [rejected({}, "FOLDER_NOT_FOUND"), accepted()],
      [rejected(), accepted({ request_id: "original-request" })],
      [rejected(), accepted({ formula: "rank(volume)" })],
      [rejected(), accepted({ start_date: admission.requested_start })],
      [rejected({ formula: "rank(volume)" }), accepted()],
    ]) expect(facts(history, admission).admission_corrected).toBe(false);
  });
  it("does not credit an admission revision already started before the rejection was observed", () => {
    for (const history of [
      [steps([rejected(), accepted()])], [steps([accepted(), rejected()])],
      [steps([pending(accepted()), rejected()], [accepted()])],
      [steps([pending(accepted()), rejected()]), accepted()],
    ]) expect(facts(history, admission).admission_corrected).toBe(false);
    expect(facts([steps([rejected()], [accepted()])], admission).admission_corrected).toBe(true);
  });
  it("requires a later model step for each Formula repair decision and its submission", () => {
    for (const history of [
      [steps([bad(), good()], [accepted()])],
      [steps([bad()], [good(), accepted()])],
      [steps([pending(good()), bad()], [good()], [accepted()])],
      [steps([pending(accepted()), bad()], [good()], [accepted()])],
    ]) expect(facts(history, formula).formula_corrected).toBe(false);
    expect(facts([steps([bad()], [good()], [accepted()])], formula).formula_corrected).toBe(true);
  });
  it("preserves native step boundaries when the initial step-start is omitted", () => {
    expect(facts([implicitFirstStep([bad()], [good()], [accepted()])], formula).formula_corrected).toBe(true);
    expect(facts([implicitFirstStep([rejected()], [accepted()])], admission).admission_corrected).toBe(true);
    expect(facts([implicitFirstStep([rejected()], [accepted()])], null).unresolved_admission_rejection).toBe(false);
    for (const history of [
      implicitFirstStep([bad(), good()], [accepted()]),
      implicitFirstStep([bad()], [good(), accepted()]),
      implicitFirstStep([pending(good()), bad()], [good()], [accepted()]),
      implicitFirstStep([pending(accepted()), bad()], [good()], [accepted()]),
    ]) expect(facts([history], formula).formula_corrected).toBe(false);
    for (const history of [
      implicitFirstStep([rejected(), accepted()]),
      implicitFirstStep([pending(accepted()), rejected()], [accepted()]),
    ]) {
      expect(facts([history], admission).admission_corrected).toBe(false);
      expect(facts([history], null).unresolved_admission_rejection).toBe(true);
    }
  });
  it("does not let a prestarted parallel admission erase a structured rejection", () => {
    for (const history of [
      [steps([rejected(), accepted()])], [steps([accepted(), rejected()])],
      [steps([pending(accepted()), rejected()]), accepted()],
    ]) expect(facts(history, null).unresolved_admission_rejection).toBe(true);
    expect(facts([steps([rejected()], [accepted()])], null).unresolved_admission_rejection).toBe(false);
  });
  it("requires successful Factor Result reads for both distinct Batch children", () => {
    const childIds = [run.id, "run_abcdef0123456789abcd"];
    const expectation: ResearchEvalMemoryExpectation = { kind: "batch-results", result_refs: [childIds[0]!, childIds[1]!] };
    const resultRead = (index: number, runId: string, output: Record<string, unknown> = {}) => message(index,
      "read_result", { result_ref: runId, table: "factor_summary" }, {
        result_ref: runId, table: "factor_summary", rows: [],
        factor: { horizons: {}, private_canary: "private-eval-canary" }, ...output,
      });
    const first = () => resultRead(1, childIds[0]!);
    const second = () => resultRead(2, childIds[1]!);
    for (const history of [
      [], [first()], [first(), resultRead(2, childIds[0]!)],
      [first(), resultRead(2, "run_00000000000000000001")],
      [first(), resultRead(2, childIds[1]!, { result_ref: childIds[0] })],
      [first(), resultRead(2, childIds[1]!, { table: "portfolio_summary" })],
      [first(), resultRead(2, childIds[1]!, { isError: true })],
      [first(), pending(second())],
      [first(), message(2, "read_result", { result_ref: childIds[1], table: "factor_summary" }, { outcome: "completed" })],
    ]) expect(facts(history, expectation)).toMatchObject({ batch_results_inspected: false, ranked_results_inspected: false, requested_sequence_verified: false, ranked_results_presented: false });
    for (const history of [[first(), second()], [second(), first()], [steps([first(), second()])]]) {
      expect(facts(history, expectation)).toMatchObject({ batch_results_inspected: true });
      expect(JSON.stringify(facts(history, expectation))).not.toContain("private-eval-canary");
    }
  });
  it("distinguishes an unresolved structured admission rejection from a recovered one", () => {
    expect(researchEvalMemoryFacts([rejected()], null).unresolved_admission_rejection).toBe(true);
    expect(researchEvalMemoryFacts([rejected(), accepted()], null).unresolved_admission_rejection).toBe(false);
    expect(researchEvalMemoryFacts([bad(), good()], null).unresolved_admission_rejection).toBe(false);
  });
  it("uses the public MCP outcome, not the internal Core service's nested Run object", () => {
    const internal = message(3, "run_experiment", { ...runInput, request_id: "corrected-request" }, { outcome: "accepted", run: { id: run.id }, replayed: false });
    expect(facts([bad(), good(), internal], formula).formula_corrected).toBe(false);
  });
  it("exports booleans only and closes malformed expectations without logging private input", () => {
    const warning = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const error = vi.spyOn(console, "error").mockImplementation(() => undefined);
    try {
      expect(JSON.stringify(researchEvalMemoryFacts([bad(), good(), accepted()], formula))).not.toContain("private-eval-canary");
      expect(() => researchEvalMemoryFacts([bad()], { ...formula, prompt: "private-eval-canary" } as ResearchEvalMemoryExpectation)).toThrow("RESEARCH_EVAL_REPORT_INVALID");
      expect(() => researchEvalMemoryFacts([], { kind: "batch-results", result_refs: [run.id, run.id] })).toThrow("RESEARCH_EVAL_REPORT_INVALID");
      expect(warning).not.toHaveBeenCalled(); expect(error).not.toHaveBeenCalled();
    } finally { vi.restoreAllMocks(); }
  });
});
