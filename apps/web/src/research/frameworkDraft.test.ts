import { defaultSimulationCosts } from "./simulationCosts";
import { describe, expect, it } from "vitest";
import {
  acceptPendingResearchRun, beginResearchRun, emptyResearchDraft, loadResearchDraft,
  hasUnexecutedChanges, persistResearchDraft, researchInputIssues, researchSpec, selectFrameworkModule,
  selectResearchKind, selectStrategyMode, useResearchAsDraft,
  type FrozenResearchAuthorableInput,
} from "./draft";
import { builtinFrameworkModules, frameworkStages } from "./frameworkModules";
import { type JsonValue } from "./pythonStrategy";

function draft() {
  return { ...selectResearchKind(emptyResearchDraft(), "strategy_backtest"),
    formula: "close", startDate: "2026-08-03", endDate: "2026-08-28", universe: "top300" };
}
function storage() {
  const entries = new Map<string, string>();
  return { getItem: (key: string) => entries.get(key) ?? null,
    setItem: (key: string, value: string) => { entries.set(key, value); } };
}

describe("Framework authoring contract", () => {
  it.each(["direct", "framework"] as const)("reuses deeply nested legal %s parameters without formatting expansion", mode => {
    let nested: JsonValue = Array(32500).fill(0);
    for (let index = 0; index < 30; index++) nested = { nested };
    const parameters = { values: nested };
    expect(new TextEncoder().encode(JSON.stringify(parameters)).byteLength).toBeLessThan(65536);
    const program = { source: "def decide(context, state, parameters): return {'output': None, 'state': state}",
      parameters, data_requirements: { field_ids: [], history_sessions: 1 } };
    const common = { research_kind: "strategy_backtest" as const, hypothesis: null, start_date: "2026-08-03",
      end_date: "2026-08-28", universe: "top300" as const, initial_cash_cny: "100000", costs: defaultSimulationCosts() };
    const frozen: FrozenResearchAuthorableInput = mode === "direct" ? { ...common, strategy_mode: mode, program }
      : { ...common, strategy_mode: mode, modules: { ...builtinFrameworkModules, alpha: { kind: "python", program },
        portfolio_construction: { kind: "python", program } } };
    const saved = storage();
    expect(useResearchAsDraft(saved, "researcher", "folder", frozen, () => true)).toBe(true);
    const loaded = loadResearchDraft(saved, "researcher", "folder");
    expect(researchInputIssues(loaded)).toEqual([]);
    expect(researchSpec(loaded)).toEqual(frozen);
  });

  it("can run four large formatted modules repeatedly and retain distinct pending and accepted values", () => {
    let current = draft();
    for (const stage of frameworkStages) {
      current = selectFrameworkModule(current, stage, "python");
      current.frameworkModules[stage].program.programParameters = JSON.stringify({ values: Array(30000).fill(0) }, null, 2);
    }
    expect(researchInputIssues(current)).toEqual([]);
    const saved = storage();
    const first = beginResearchRun(current, "folder", () => "first");
    persistResearchDraft(saved, "researcher", "folder", first.draft);
    const accepted = acceptPendingResearchRun(loadResearchDraft(saved, "researcher", "folder"), "first");
    persistResearchDraft(saved, "researcher", "folder", accepted);
    const second = beginResearchRun(loadResearchDraft(saved, "researcher", "folder"), "folder", () => "second");
    persistResearchDraft(saved, "researcher", "folder", second.draft);
    const changed = { ...second.draft, frameworkModules: { ...second.draft.frameworkModules, alpha: {
      ...second.draft.frameworkModules.alpha, program: { ...second.draft.frameworkModules.alpha.program, programSource: "new source" },
    } } };
    persistResearchDraft(saved, "researcher", "folder", changed);
    const loaded = loadResearchDraft(saved, "researcher", "folder");
    expect(loaded.frameworkModules.alpha.program.programSource).toBe("new source");
    expect(loaded.pendingAdmission?.inputs.frameworkModules.alpha.program.programSource).toBe(current.frameworkModules.alpha.program.programSource);
    expect(loaded.lastAdmittedBaseline?.frameworkModules.alpha.program.programParameters).toBe(current.frameworkModules.alpha.program.programParameters);
    const completed = acceptPendingResearchRun(loaded, "second");
    expect(completed.frameworkModules.alpha.program.programSource).toBe("new source");
    expect(completed.lastAdmittedBaseline?.frameworkModules.alpha.program.programSource).toBe(current.frameworkModules.alpha.program.programSource);
  });
  it("preserves three different large parameter snapshots without copying their formatting", () => {
    const parameters = (value: number) => JSON.stringify({ values: Array(30000).fill(value) }, null, 2);
    const changeParameters = (current: ReturnType<typeof draft>, value: number) => ({ ...current,
      frameworkModules: Object.fromEntries(frameworkStages.map(stage => [stage, {
        ...current.frameworkModules[stage], program: { ...current.frameworkModules[stage].program,
          programParameters: parameters(value) },
      }])) as typeof current.frameworkModules,
    });
    let current = draft();
    for (const stage of frameworkStages) current = selectFrameworkModule(current, stage, "python");
    const saved = storage();
    const first = beginResearchRun(changeParameters(current, 0), "folder", () => "first");
    const accepted = acceptPendingResearchRun(first.draft, "first");
    const second = beginResearchRun(changeParameters(accepted, 1), "folder", () => "second");
    persistResearchDraft(saved, "researcher", "folder", changeParameters(second.draft, 2));
    const loaded = loadResearchDraft(saved, "researcher", "folder");
    expect(researchInputIssues(loaded)).toEqual([]);
    for (const stage of frameworkStages) {
      expect(loaded.frameworkModules[stage].program.programParameters).toBe(parameters(2));
      expect(JSON.parse(loaded.lastAdmittedBaseline!.frameworkModules[stage].program.programParameters)).toEqual(JSON.parse(parameters(0)));
      expect(JSON.parse(loaded.pendingAdmission!.inputs.frameworkModules[stage].program.programParameters)).toEqual(JSON.parse(parameters(1)));
    }
    expect(hasUnexecutedChanges(loaded)).toBe(true);
    const restoredPending = changeParameters(loaded, 1);
    expect(beginResearchRun(restoredPending, "folder", () => "third").command.request_id).toBe("second");
    const completed = acceptPendingResearchRun(restoredPending, "second");
    expect(hasUnexecutedChanges(completed)).toBe(false);
  });
  it("submits only selected Alpha and Portfolio configuration and restores the frozen programs", () => {
    let current = selectFrameworkModule(draft(), "alpha", "python");
    current = selectFrameworkModule(current, "portfolio_construction", "python");
    expect(researchInputIssues(current)).toEqual([]);
    const spec = researchSpec(current);
    expect(spec).not.toHaveProperty("formula");
    expect(spec).not.toHaveProperty("neutralization");
    expect(spec).not.toHaveProperty("holdings_count");
    expect(spec).not.toHaveProperty("selection_every_sessions");
    expect(spec).not.toHaveProperty("exposure_expression");
    expect(spec).toMatchObject({ modules: { alpha: { kind: "python" },
      portfolio_construction: { kind: "python" }, universe_selection: "dataset_universe/v1" } });
    const saved = storage();
    expect(useResearchAsDraft(saved, "researcher", "folder", spec as FrozenResearchAuthorableInput,
      () => { throw new Error("Empty draft must not require confirmation"); })).toBe(true);
    expect(researchSpec(loadResearchDraft(saved, "researcher", "folder"))).toEqual(spec);
  });

  it("validates and submits only active modules while retaining inactive drafts", () => {
    let current = selectFrameworkModule(draft(), "risk_management", "python");
    current = { ...current, frameworkModules: { ...current.frameworkModules, risk_management: {
      kind: "python", program: { ...current.frameworkModules.risk_management.program,
        programParameters: "not JSON", programHistorySessions: "0" },
    } } };
    expect(researchInputIssues(current).map(issue => issue.field)).toEqual([
      "risk_management.programParameters", "risk_management.programHistorySessions",
    ]);
    current = selectFrameworkModule(current, "risk_management", "builtin");
    expect(researchInputIssues(current)).toEqual([]);
    expect(researchSpec(current)).toMatchObject({ modules: builtinFrameworkModules });
    current = selectStrategyMode(selectFrameworkModule(current, "alpha", "python"), "direct");
    expect(researchSpec(current)).not.toHaveProperty("modules");
    expect(current.frameworkModules.alpha.kind).toBe("python");
    expect(current.frameworkModules.risk_management.program.programParameters).toBe("not JSON");
  });

  it("keeps pending admission identity and compares nested frozen values without false discard prompts", () => {
    const saved = storage();
    const started = beginResearchRun(selectFrameworkModule(draft(), "alpha", "python"), "folder", () => "first");
    persistResearchDraft(saved, "researcher", "folder", started.draft);
    const loaded = loadResearchDraft(saved, "researcher", "folder");
    expect(beginResearchRun(loaded, "folder", () => "second").command.request_id).toBe("first");
    const baseline = acceptPendingResearchRun(loaded, "first");
    persistResearchDraft(saved, "researcher", "folder", { ...baseline, name: "Keep my name" });
    const spec = researchSpec(baseline) as FrozenResearchAuthorableInput;
    expect(useResearchAsDraft(saved, "researcher", "folder", spec, () => {
      throw new Error("Equal nested program values are not unexecuted edits");
    })).toBe(true);
    expect(loadResearchDraft(saved, "researcher", "folder").name).toBe("Keep my name");
  });
});

it("freezes, stores and reuses the configured built-in stop loss", () => {
  const current = { ...draft(), stopLossThreshold: "10" };
  expect(researchInputIssues(current)).toEqual([]);
  const spec = researchSpec(current);
  expect(spec).toMatchObject({ modules: { risk_management: {
    kind: "builtin_risk/v1", stop_loss_threshold: 0.1,
  } } });
  const saved = storage();
  persistResearchDraft(saved, "researcher", "folder", current);
  expect(loadResearchDraft(saved, "researcher", "folder").stopLossThreshold).toBe("10");
  expect(useResearchAsDraft(saved, "researcher", "reuse", spec as FrozenResearchAuthorableInput, () => true)).toBe(true);
  const reused = loadResearchDraft(saved, "researcher", "reuse");
  expect(reused.stopLossThreshold).toBe("10");
  expect(researchSpec(reused)).toEqual(spec);
});

it.each(["0", "-1", "100", "Infinity", "abc"])("rejects invalid stop-loss percentage %s", stopLossThreshold => {
  expect(researchInputIssues({ ...draft(), stopLossThreshold })).toContainEqual({
    field: "stopLossThreshold", code: "stopLossRange",
  });
});

it("omits built-in stop loss when the risk module is Python or the strategy is Direct", () => {
  const current = { ...draft(), stopLossThreshold: "10" };
  const pythonRisk = selectFrameworkModule(current, "risk_management", "python");
  expect(researchSpec(pythonRisk)).toMatchObject({ modules: { risk_management: { kind: "python" } } });
  expect(JSON.stringify(researchSpec(pythonRisk))).not.toContain("stop_loss_threshold");
  expect(JSON.stringify(researchSpec(selectStrategyMode(current, "direct")))).not.toContain("stop_loss_threshold");
});

it("freezes, stores and reuses maximum holding sessions without enabling stop loss", () => {
  const current = { ...draft(), maximumHoldingSessions: "3" };
  expect(researchInputIssues(current)).toEqual([]);
  const spec = researchSpec(current);
  expect(spec).toMatchObject({ modules: { risk_management: {
    kind: "builtin_risk/v1", maximum_holding_sessions: 3,
  } } });
  expect(JSON.stringify(spec)).not.toContain("stop_loss_threshold");
  const saved = storage();
  persistResearchDraft(saved, "researcher", "folder", current);
  expect(loadResearchDraft(saved, "researcher", "folder").maximumHoldingSessions).toBe("3");
  expect(useResearchAsDraft(saved, "researcher", "reuse", spec as FrozenResearchAuthorableInput, () => true)).toBe(true);
  const reused = loadResearchDraft(saved, "researcher", "reuse");
  expect(reused.maximumHoldingSessions).toBe("3");
  expect(researchSpec(reused)).toEqual(spec);
});

it.each(["0", "-1", "1.5", "1e2", "Infinity", "9007199254740992"])("rejects invalid holding sessions %s", maximumHoldingSessions => {
  expect(researchInputIssues({ ...draft(), maximumHoldingSessions })).toContainEqual({
    field: "maximumHoldingSessions", code: "holdingSessions",
  });
});

it("freezes and reuses minimum holding eligibility separately from maximum holding risk", () => {
  const current = { ...draft(), minimumHoldingSessions: "2", maximumHoldingSessions: "5" };
  expect(researchInputIssues(current)).toEqual([]);
  const spec = researchSpec(current);
  expect(spec).toMatchObject({ modules: {
    portfolio_construction: { kind: "periodic_top_n/v1", minimum_holding_sessions: 2 },
    risk_management: { kind: "builtin_risk/v1", maximum_holding_sessions: 5 },
  } });
  const saved = storage();
  expect(useResearchAsDraft(saved, "researcher", "reuse", spec as FrozenResearchAuthorableInput, () => true)).toBe(true);
  const reused = loadResearchDraft(saved, "researcher", "reuse");
  expect(reused.minimumHoldingSessions).toBe("2");
  expect(researchSpec(reused)).toEqual(spec);
});

it.each(["0", "-1", "1.5", "Infinity"])("rejects invalid minimum holding sessions %s", minimumHoldingSessions => {
  expect(researchInputIssues({ ...draft(), minimumHoldingSessions })).toContainEqual({
    field: "minimumHoldingSessions", code: "holdingSessions",
  });
});

it("locates contradictory holding limits at maximum and omits minimum for Python Portfolio", () => {
  const current = { ...draft(), minimumHoldingSessions: "3", maximumHoldingSessions: "2" };
  expect(researchInputIssues(current)).toContainEqual({
    field: "maximumHoldingSessions", code: "holdingOrder",
  });
  const custom = selectFrameworkModule(current, "portfolio_construction", "python");
  expect(JSON.stringify(researchSpec(custom))).not.toContain("minimum_holding_sessions");
  expect(researchInputIssues(custom).some(issue => issue.field === "maximumHoldingSessions")).toBe(false);
});

it("freezes and reuses cumulative take-profit tiers with independent percentages", () => {
  const current = { ...draft(), takeProfitTiers: [
    { profitThreshold: "10", cumulativeReduction: "30" },
    { profitThreshold: "20", cumulativeReduction: "60" },
  ] };
  expect(researchInputIssues(current)).toEqual([]);
  const spec = researchSpec(current);
  expect(spec).toMatchObject({ modules: { risk_management: {
    kind: "builtin_risk/v1", take_profit_tiers: [
      { profit_threshold: 0.1, cumulative_reduction: 0.3 },
      { profit_threshold: 0.2, cumulative_reduction: 0.6 },
    ],
  } } });
  const saved = storage();
  persistResearchDraft(saved, "researcher", "folder", current);
  expect(loadResearchDraft(saved, "researcher", "folder").takeProfitTiers).toEqual(current.takeProfitTiers);
  expect(useResearchAsDraft(saved, "researcher", "reuse", spec as FrozenResearchAuthorableInput, () => true)).toBe(true);
  expect(researchSpec(loadResearchDraft(saved, "researcher", "reuse"))).toEqual(spec);
});

it.each(["", "0", "-1", "Infinity", "1e2", "NaN"])("locates invalid take-profit threshold %s", profitThreshold => {
  const issues = researchInputIssues({ ...draft(), takeProfitTiers: [{ profitThreshold, cumulativeReduction: "30" }] });
  expect(issues.some(issue => issue.field === "takeProfitTiers.0.profitThreshold")).toBe(true);
});

it("locates non-increasing tiers and rejects cumulative reductions above 100%", () => {
  expect(researchInputIssues({ ...draft(), takeProfitTiers: [
    { profitThreshold: "10", cumulativeReduction: "30" },
    { profitThreshold: "10", cumulativeReduction: "30" },
    { profitThreshold: "20", cumulativeReduction: "101" },
  ] }).map(issue => issue.field)).toEqual([
    "takeProfitTiers.1.profitThreshold", "takeProfitTiers.1.cumulativeReduction", "takeProfitTiers.2.cumulativeReduction",
  ]);
});

it("does not apply retained built-in take-profit inputs to Python risk or Direct", () => {
  const current = { ...draft(), takeProfitTiers: [{ profitThreshold: "", cumulativeReduction: "" }] };
  const custom = selectFrameworkModule(current, "risk_management", "python");
  expect(researchInputIssues(custom).some(issue => issue.field.startsWith("takeProfitTiers."))).toBe(false);
  expect(JSON.stringify(researchSpec(custom))).not.toContain("take_profit_tiers");
  expect(JSON.stringify(researchSpec(selectStrategyMode(current, "direct")))).not.toContain("take_profit_tiers");
});

it("freezes and reuses explicit drawdown policy without enabling it by default", () => {
  expect(researchSpec(draft())).not.toHaveProperty("modules.risk_management.portfolio_drawdown");
  const current = { ...draft(), drawdownThreshold: "10", drawdownMaximumExposure: "30", drawdownCooldownSessions: "2" };
  const spec = researchSpec(current);
  expect(spec).toHaveProperty("modules.risk_management.portfolio_drawdown", {
    drawdown_threshold: 0.1, maximum_stock_exposure: 0.3, cooldown_sessions: 2,
  });
  const saved = storage();
  persistResearchDraft(saved, "researcher", "folder", current);
  expect(researchSpec(loadResearchDraft(saved, "researcher", "folder"))).toEqual(spec);
  expect(useResearchAsDraft(saved, "researcher", "other", spec as FrozenResearchAuthorableInput, () => true)).toBe(true);
  expect(researchSpec(loadResearchDraft(saved, "researcher", "other"))).toEqual(spec);
});

it.each([
  ["", "30", "2", "drawdownThreshold"], ["0", "30", "2", "drawdownThreshold"],
  ["101", "30", "2", "drawdownThreshold"], ["10", "", "2", "drawdownMaximumExposure"],
  ["10", "101", "2", "drawdownMaximumExposure"], ["10", "30", "", "drawdownCooldownSessions"],
  ["10", "30", "0", "drawdownCooldownSessions"], ["10", "30", "1.5", "drawdownCooldownSessions"],
])("rejects incomplete or invalid drawdown policy %s/%s/%s", (drawdownThreshold, drawdownMaximumExposure, drawdownCooldownSessions, field) => {
  expect(researchInputIssues({ ...draft(), drawdownThreshold, drawdownMaximumExposure, drawdownCooldownSessions })).toEqual(expect.arrayContaining([expect.objectContaining({ field })]));
});

it("accepts boundary drawdown percentages and ignores builtin policy in custom risk and Direct", () => {
  const current = { ...draft(), drawdownThreshold: "100", drawdownMaximumExposure: "0", drawdownCooldownSessions: "1" };
  expect(researchInputIssues(current)).toEqual([]);
  expect(researchSpec(current)).toHaveProperty("modules.risk_management.portfolio_drawdown", {
    drawdown_threshold: 1, maximum_stock_exposure: 0, cooldown_sessions: 1,
  });
  const incomplete = { ...current, drawdownThreshold: "" };
  const custom = selectFrameworkModule(incomplete, "risk_management", "python");
  expect(researchInputIssues(custom).some(issue => issue.field.startsWith("drawdown"))).toBe(false);
  expect(researchSpec(custom)).not.toHaveProperty("modules.risk_management.portfolio_drawdown");
  const direct = selectStrategyMode(incomplete, "direct");
  expect(researchInputIssues(direct).some(issue => issue.field.startsWith("drawdown"))).toBe(false);
  expect(researchSpec(direct)).not.toHaveProperty("modules");
});


describe("authoring draft preservation", () => {
  it("retains Framework and Direct inputs across mode switches and reloads", () => {
    const framework = { ...draft(), formula: "salescash_to_or", selectionEverySessions: "1",
      exposureExpression: "0.8", weighting: "rank_weight" as const };
    const direct = { ...selectStrategyMode(framework, "direct"),
      programSource: "# saved draft\ndef decide(context, state, parameters): return {}",
      programParameters: '{"improvement":0.03}', programHistorySessions: "8" };
    const saved = storage();
    persistResearchDraft(saved, "researcher", "folder", selectStrategyMode(direct, "framework"));
    const restored = loadResearchDraft(saved, "researcher", "folder");
    expect(restored).toMatchObject({ formula: "salescash_to_or", selectionEverySessions: "1",
      exposureExpression: "0.8", weighting: "rank_weight" });
    expect(selectStrategyMode(restored, "direct")).toMatchObject({ programSource: direct.programSource,
      programParameters: direct.programParameters, programHistorySessions: "8" });
    expect(researchSpec(restored)).not.toHaveProperty("program");
    expect(researchSpec(selectStrategyMode(restored, "direct"))).not.toHaveProperty("formula");
  });

  it.each(frameworkStages)("retains an edited or deliberately empty %s program when hidden", stage => {
    const current = selectFrameworkModule(draft(), stage, "python");
    current.frameworkModules[stage].program = { ...current.frameworkModules[stage].program,
      programSource: "", programParameters: "invalid JSON", programHistorySessions: "8" };
    const hidden = selectFrameworkModule(current, stage, "builtin");
    expect(researchInputIssues(hidden)).toEqual([]);
    expect(selectFrameworkModule(hidden, stage, "python").frameworkModules[stage].program)
      .toEqual(current.frameworkModules[stage].program);
  });

  it("retains strategy inputs when visiting factor evaluation", () => {
    const direct = { ...selectStrategyMode(draft(), "direct"), programSource: "# saved source",
      initialCashCny: "250000", stopLossThreshold: "12" };
    const factor = selectResearchKind(direct, "factor_evaluation");
    expect(researchSpec(factor)).not.toHaveProperty("program");
    expect(selectResearchKind(factor, "strategy_backtest")).toMatchObject({ strategyMode: "direct",
      programSource: "# saved source", initialCashCny: "250000", stopLossThreshold: "12" });
  });
});
