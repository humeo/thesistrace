import { readScoringRule } from "./strategyRules";
import { drawdownDraft, drawdownFields, drawdownIssues, emptyDrawdownInputs, type DrawdownInputs, type DrawdownField } from "./portfolioDrawdown";
import { readTakeProfitDraft, takeProfitDraft, takeProfitIssues, type TakeProfitField, type TakeProfitTierDraft } from "./takeProfit";
import { costFields, costInputError, defaultSimulationCosts, readCostInputs, type CostField, type SimulationCosts } from "./simulationCosts";
import {
  DIRECT_EXAMPLE, programDraft, programInputFields, programInputIssues,
  programSpec, type ProgramInputField, type ProgramInputs, type PythonProgram,
} from "./pythonStrategy";
import {
  builtinModulesDraft, frameworkDraft, frameworkSpec, frameworkStages, frozenStopLossPercentage, stopLossInputError, frozenMaximumHoldingSessions, frozenMinimumHoldingSessions, holdingSessionsInputError,
  type FrameworkModules, type FrameworkModulesDraft, type FrameworkStage,
} from "./frameworkModules";
import { isIsoCalendarDate } from "../components/layout/calendarDate";
import { activeRiskPolicies, readRiskPolicySelection, riskPolicies, riskPolicyEnabled, type RiskPolicy, type RiskPolicySelection } from "./riskPolicies";

export type PortfolioWeighting = "equal_weight" | "rank_weight" | "inverse_volatility";

export type EditorState = {
  anchor: number;
  head: number;
};

export type ResearchInputs = ProgramInputs & DrawdownInputs & {
  researchKind: "factor_evaluation" | "strategy_backtest";
  strategyMode: "framework" | "direct";
  frameworkModules: FrameworkModulesDraft;
  takeProfitTiers: TakeProfitTierDraft[];
  riskPolicySelection?: RiskPolicySelection;
  stopLossThreshold: string;
  maximumHoldingSessions: string;
  minimumHoldingSessions: string;
  name: string;
  formula: string;
  hypothesis: string;
  startDate: string;
  endDate: string;
  universe: string;
  neutralization: string;
  initialCashCny: string;
  costs: SimulationCosts;
  holdingsCount: string;
  selectionEverySessions: string;
  exposureExpression: string;
  weighting: PortfolioWeighting;
  volatilityWindow: string;
};

type PendingResearchRun = {
  requestId: string;
  folderId: string;
  inputs: ResearchInputs;
};

type CommonResearchRunAdmissionCommand = {
  request_id: string;
  folder_id: string;
  name: string | null;
  hypothesis: string | null;
  start_date: string;
  end_date: string;
  universe: string;
};

export type ResearchRunAdmissionCommand = ResearchSpec & Pick<
  CommonResearchRunAdmissionCommand, "request_id" | "folder_id" | "name"
>;

type CommonFrozenResearchAuthorableInput = {
  hypothesis: string | null;
  start_date: string;
  end_date: string;
  universe: "top300" | "top1000" | "top2000" | "top3000";
};

export type FrozenResearchAuthorableInput = CommonFrozenResearchAuthorableInput & ({
  research_kind: "factor_evaluation";
  formula: string;
  neutralization: "none" | "industry";
} | {
  research_kind: "strategy_backtest";
  strategy_mode: "framework";
  modules: FrameworkModules;
  formula?: string;
  neutralization?: "none" | "industry";
  initial_cash_cny: string;
  costs: SimulationCosts;
  holdings_count?: number;
  selection_every_sessions?: number;
  exposure_expression?: string;
  weighting?: PortfolioWeighting;
  volatility_window?: number;
} | {
  research_kind: "strategy_backtest";
  strategy_mode: "direct";
  initial_cash_cny: string;
  costs: SimulationCosts;
  program: PythonProgram;
});

export type ResearchDraft = ResearchInputs & {
  editor: EditorState;
  lastAdmittedBaseline: ResearchInputs | null;
  pendingAdmission: PendingResearchRun | null;
};

export type ResearchWorkspaceView = "types" | "editor";

const MAX_DRAFT_BYTES = 2 * 1024 * 1024;
const DRAFT_STORAGE_SCHEMA = "research-draft/v7";
const MAX_FORMULA_LENGTH = 4_096;
export const MAX_HYPOTHESIS_LENGTH = 1_024;
const MAX_TEXT_LENGTH = 10_000;

// The function-based sample was saved into browser drafts before the class SDK shipped.
// Match the complete built-in source so authored programs are never rewritten.
const PREVIOUS_DIRECT_EXAMPLE = `def decide(context, state, parameters):
    history = context["history"]
    prices = history["fields"]["price.close.adjusted"]
    candidates = {row["instrument_id"] for row in context["candidates"]}
    scores = {}
    for instrument, closes in zip(history["instruments"], prices):
        if closes[0] is not None and closes[-1] is not None and closes[0] > 0:
            scores[instrument] = closes[-1] / closes[0] - 1
    eligible = [item for item in scores if item in candidates]
    output = None
    if eligible:
        best = max(eligible, key=lambda item: (scores[item], item))
        held = [row["instrument_id"] for row in context["account"]["positions"]]
        held_score = max((scores.get(item, -1) for item in held), default=-1)
        if best not in held and (not held or scores[best] > held_score + parameters["improvement"]):
            output = {
                "reason": "better_momentum_candidate",
                "allocation": {"mode": "rebalance", "instrument_ids": [best],
                               "relative_weights": {best: "1"}, "exposure": 1.0},
                "position_limits": {},
            }
    state["decisions"] = state.get("decisions", 0) + 1
    return {"output": output, "state": state}
`;

export function emptyResearchDraft(): ResearchDraft {
  return {
    researchKind: "factor_evaluation",
    strategyMode: "framework",
    takeProfitTiers: [], ...emptyDrawdownInputs(),
    stopLossThreshold: "",
    maximumHoldingSessions: "",
    minimumHoldingSessions: "",
    programSource: DIRECT_EXAMPLE,
    frameworkModules: builtinModulesDraft(),
    name: "",
    formula: "",
    hypothesis: "",
    startDate: "",
    endDate: "",
    universe: "",
    neutralization: "none",
    initialCashCny: "1000000", costs: defaultSimulationCosts(),
    holdingsCount: "10",
    selectionEverySessions: "5",
    exposureExpression: "1",
    weighting: "equal_weight",
    volatilityWindow: "20",
    editor: { anchor: 0, head: 0 },
    lastAdmittedBaseline: null,
    pendingAdmission: null,
  };
}

export function researchDraftKey(researcherId: string, folderId: string): string {
  return `thesistrace.research-draft.${researcherId}.${folderId}`;
}

export function loadResearchDraft(
  storage: Pick<Storage, "getItem">,
  researcherId: string,
  folderId: string,
): ResearchDraft {
  return loadResearchDraftState(storage, researcherId, folderId).draft;
}

export function loadResearchDraftState(
  storage: Pick<Storage, "getItem">,
  researcherId: string,
  folderId: string,
): { draft: ResearchDraft; restored: boolean; view: ResearchWorkspaceView; upgradedExample?: true } {
  const stored = storage.getItem(researchDraftKey(researcherId, folderId));
  if (stored === null || new TextEncoder().encode(stored).byteLength > MAX_DRAFT_BYTES) {
    return { draft: emptyResearchDraft(), restored: false, view: "types" };
  }
  try {
    const value: unknown = JSON.parse(stored);
    const draft = readDraft(value);
    if (draft === null) return { draft: emptyResearchDraft(), restored: false, view: "types" };
    // Optional browser navigation metadata is separate from authorable Research inputs.
    const view = isRecord(value) && value.workspaceView === "types" ? "types" : "editor";
    if (draft.programSource.trimEnd() === PREVIOUS_DIRECT_EXAMPLE.trimEnd()
      && draft.lastAdmittedBaseline === null && draft.pendingAdmission === null) {
      return { draft: { ...draft, programSource: DIRECT_EXAMPLE }, restored: true, view, upgradedExample: true };
    }
    return { draft, restored: true, view };
  } catch {
    return { draft: emptyResearchDraft(), restored: false, view: "types" };
  }
}

export function persistResearchDraft(
  storage: Pick<Storage, "setItem">,
  researcherId: string,
  folderId: string,
  draft: ResearchDraft,
  view: ResearchWorkspaceView = "editor",
): void {
  // Keep one copy of unchanged source/parameters. Snapshots are differences
  // from the visible inputs, so later edits still preserve accepted/pending input.
  const current = researchInputs(draft);
  const encoded = JSON.stringify({
    ...draft, workspaceView: view, riskPolicySelection: current.riskPolicySelection, storageSchema: DRAFT_STORAGE_SCHEMA,
    lastAdmittedBaseline: draft.lastAdmittedBaseline === null ? null : inputChanges(draft.lastAdmittedBaseline, current),
    pendingAdmission: draft.pendingAdmission === null ? null : { ...draft.pendingAdmission,
      inputs: inputChanges(draft.pendingAdmission.inputs, current),
    },
  });
  if (new TextEncoder().encode(encoded).byteLength > MAX_DRAFT_BYTES) {
    throw new Error("Research Draft exceeds the browser storage limit");
  }
  storage.setItem(researchDraftKey(researcherId, folderId), encoded);
}

export function researchInputs(draft: ResearchDraft): ResearchInputs {
  const {
    editor: _editor,
    lastAdmittedBaseline: _baseline,
    pendingAdmission: _pending,
    ...inputs
  } = draft;
  return { ...inputs, riskPolicySelection: Object.fromEntries(riskPolicies.map(policy => [policy, riskPolicyEnabled(inputs, policy)])) };
}

export function selectResearchKind(
  draft: ResearchDraft,
  researchKind: ResearchInputs["researchKind"],
): ResearchDraft {
  return draft.researchKind === researchKind ? draft : { ...draft, researchKind, pendingAdmission: null };
}

export function selectStrategyMode(draft: ResearchDraft, mode: ResearchInputs["strategyMode"]): ResearchDraft {
  if (draft.strategyMode === mode) return draft;
  return { ...draft, strategyMode: mode, pendingAdmission: null };
}

export function selectFrameworkModule(
  draft: ResearchDraft, stage: FrameworkStage, kind: "builtin" | "python",
): ResearchDraft {
  if (draft.frameworkModules[stage].kind === kind) return draft;
  return {
    ...draft, pendingAdmission: null,
    frameworkModules: { ...draft.frameworkModules, [stage]: {
      ...draft.frameworkModules[stage], kind,
    } },
  };
}

export function selectRiskPolicy(draft: ResearchDraft, policy: RiskPolicy, enabled: boolean): ResearchDraft {
  return {
    ...draft,
    riskPolicySelection: { ...draft.riskPolicySelection, [policy]: enabled },
    ...(policy === "takeProfit" && enabled && draft.takeProfitTiers.length === 0
      ? { takeProfitTiers: [{ profitThreshold: "", cumulativeReduction: "" }] } : {}),
    pendingAdmission: null,
  };
}

export function usesBuiltinAlpha(inputs: ResearchInputs): boolean {
  return inputs.researchKind === "factor_evaluation" || (inputs.strategyMode === "framework"
    && inputs.frameworkModules.alpha.kind === "builtin");
}

export function usesBuiltinPortfolio(inputs: ResearchInputs): boolean {
  return inputs.researchKind === "strategy_backtest" && inputs.strategyMode === "framework"
    && inputs.frameworkModules.portfolio_construction.kind === "builtin";
}

export function beginResearchRun(
  draft: ResearchDraft,
  folderId: string,
  createRequestId: () => string,
): { draft: ResearchDraft; command: ResearchRunAdmissionCommand } {
  const inputs = researchInputs(draft);
  const existing = draft.pendingAdmission;
  const pending = existing !== null &&
    existing.folderId === folderId &&
    sameInputs(existing.inputs, inputs)
    ? existing
    : { requestId: createRequestId(), folderId, inputs };
  return {
    draft: { ...draft, pendingAdmission: pending },
    command: {
      ...researchSpec(inputs),
      request_id: pending.requestId,
      folder_id: pending.folderId,
      name: inputs.name.trim() === "" ? null : inputs.name,
    },
  };
}

export type ResearchSpec = Omit<CommonResearchRunAdmissionCommand, "request_id" | "folder_id" | "name"> & (
  { research_kind: "factor_evaluation"; formula: string; neutralization: string } | {
    research_kind: "strategy_backtest"; strategy_mode: "framework";
    modules: FrameworkModules;
    formula?: string; neutralization?: string; initial_cash_cny: string; costs: SimulationCosts;
    holdings_count?: number; selection_every_sessions?: number; exposure_expression?: string;
    weighting?: PortfolioWeighting; volatility_window?: number;
  } | {
    research_kind: "strategy_backtest"; strategy_mode: "direct";
    initial_cash_cny: string; costs: SimulationCosts; program: PythonProgram;
  }
);

export function researchSpec(inputs: ResearchInputs): ResearchSpec {
  const common = {
    hypothesis: inputs.hypothesis.trim() === "" ? null : inputs.hypothesis,
    start_date: inputs.startDate, end_date: inputs.endDate, universe: inputs.universe,
  };
  if (inputs.researchKind === "strategy_backtest" && inputs.strategyMode === "direct") return {
    ...common, research_kind: "strategy_backtest", strategy_mode: "direct",
    initial_cash_cny: inputs.initialCashCny, costs: { ...inputs.costs },
    program: programSpec(inputs),
  };
  const alpha = { formula: inputs.formula, neutralization: inputs.neutralization };
  return inputs.researchKind === "factor_evaluation" ? {
    ...common, ...alpha, research_kind: "factor_evaluation",
  } : {
    ...common, research_kind: "strategy_backtest", strategy_mode: "framework",
    modules: frameworkSpec(inputs.frameworkModules, inputs), initial_cash_cny: inputs.initialCashCny, costs: { ...inputs.costs },
    ...(usesBuiltinAlpha(inputs) ? alpha : {}),
    ...(usesBuiltinPortfolio(inputs) ? {
      holdings_count: Number(inputs.holdingsCount), selection_every_sessions: Number(inputs.selectionEverySessions),
      exposure_expression: inputs.exposureExpression, weighting: inputs.weighting, volatility_window: inputs.weighting === "inverse_volatility" ? Number(inputs.volatilityWindow) : 20,
    } : {}),
  };
}

export function acceptPendingResearchRun(
  draft: ResearchDraft,
  requestId: string,
): ResearchDraft {
  if (draft.pendingAdmission?.requestId !== requestId) return draft;
  return {
    ...draft,
    lastAdmittedBaseline: draft.pendingAdmission.inputs,
    pendingAdmission: null,
  };
}

export function finishResearchRun(
  storage: Pick<Storage, "getItem" | "setItem">,
  researcherId: string,
  folderId: string,
  requestId: string,
): ResearchDraft | null {
  const latest = loadResearchDraft(storage, researcherId, folderId);
  if (latest.pendingAdmission?.requestId !== requestId) return null;
  const accepted = acceptPendingResearchRun(latest, requestId);
  persistResearchDraft(storage, researcherId, folderId, accepted);
  return accepted;
}

export function isValidVolatilityWindow(value: string): boolean {
  const window = Number(value);
  return Number.isInteger(window) && window >= 1 && window <= 252;
}

export function isValidInitialCash(value: string): boolean {
  if (!/^[0-9]+(?:\.[0-9]{1,2})?$/.test(value) || !/[1-9]/.test(value)) return false;
  const [whole, fraction = ""] = value.split(".");
  return BigInt(whole + fraction.padEnd(2, "0")) <= 100000000000n;
}

export type ResearchInputField = DrawdownField | TakeProfitField | `costs.${CostField}` | ProgramInputField | `${FrameworkStage}.${ProgramInputField}`
  | "formula" | "hypothesis" | "startDate" | "endDate" | "universe" | "neutralization" | "initialCashCny"
  | "stopLossThreshold" | "maximumHoldingSessions" | "minimumHoldingSessions" | "holdingsCount" | "selectionEverySessions" | "exposureExpression" | "volatilityWindow";
export type ResearchInputIssueCode = "rankingWindowInvalid" | "formulaRequired" | "startRequired" | "startInvalid" | "endRequired" | "endInvalid" | "dateOrder" | "universeRequired" | "neutralizationRequired" | "holdingsRange" | "intervalRange" | "cashRange" | "volatilityRange" | "exposureRequired" | "exposureRange" | "notesLength" | "costInvalid" | "slippageRange" | "drawdownCooldown" | "drawdownThreshold" | "drawdownExposure" | "takeProfitThreshold" | "takeProfitReduction" | "takeProfitOrder" | "stopLossRange" | "holdingSessions" | "holdingOrder" | "programSource";
export type ResearchInputIssue = { field: ResearchInputField; code: ResearchInputIssueCode };

export function researchInputIssues(inputs: ResearchInputs): ResearchInputIssue[] {
  const issues: ResearchInputIssue[] = [];
  const direct = inputs.researchKind === "strategy_backtest" && inputs.strategyMode === "direct";
  if (usesBuiltinAlpha(inputs) && !inputs.formula.trim()) issues.push({ field: "formula", code: "formulaRequired" });
  const rankingRule = usesBuiltinAlpha(inputs) ? readScoringRule(inputs.formula) : null;
  if (rankingRule && !isValidVolatilityWindow(rankingRule.sessions)) issues.push({ field: "formula", code: "rankingWindowInvalid" });
  if (inputs.startDate === "") issues.push({ field: "startDate", code: "startRequired" });
  else if (!isIsoCalendarDate(inputs.startDate)) issues.push({ field: "startDate", code: "startInvalid" });
  if (inputs.endDate === "") issues.push({ field: "endDate", code: "endRequired" });
  else if (!isIsoCalendarDate(inputs.endDate)) issues.push({ field: "endDate", code: "endInvalid" });
  if (isIsoCalendarDate(inputs.startDate) && isIsoCalendarDate(inputs.endDate) && inputs.startDate > inputs.endDate) {
    issues.push({ field: "endDate", code: "dateOrder" });
  }
  if (!["top300", "top1000", "top2000", "top3000"].includes(inputs.universe)) issues.push({ field: "universe", code: "universeRequired" });
  if (usesBuiltinAlpha(inputs) && !["none", "industry"].includes(inputs.neutralization)) issues.push({ field: "neutralization", code: "neutralizationRequired" });
  if (inputs.researchKind === "strategy_backtest" && !isValidInitialCash(inputs.initialCashCny)) issues.push({ field: "initialCashCny", code: "cashRange" });
  if (inputs.researchKind === "strategy_backtest") {
    for (const { key } of costFields) {
      const code = costInputError(key, inputs.costs[key]);
      if (code) issues.push({ field: `costs.${key}`, code });
    }
  }
  if (usesBuiltinPortfolio(inputs)) {
    const holdings = Number(inputs.holdingsCount), interval = Number(inputs.selectionEverySessions);
    if (!Number.isInteger(holdings) || holdings < 1 || holdings > 100) issues.push({ field: "holdingsCount", code: "holdingsRange" });
    if (!Number.isInteger(interval) || interval < 1 || interval > 20) issues.push({ field: "selectionEverySessions", code: "intervalRange" });
    if (inputs.weighting === "inverse_volatility" && !isValidVolatilityWindow(inputs.volatilityWindow)) issues.push({ field: "volatilityWindow", code: "volatilityRange" });
    if (!inputs.exposureExpression.trim()) issues.push({ field: "exposureExpression", code: "exposureRequired" });
    else if (Number(inputs.exposureExpression) < 0 || Number(inputs.exposureExpression) > 1) issues.push({ field: "exposureExpression", code: "exposureRange" });
  }
  if (inputs.researchKind === "strategy_backtest" && inputs.strategyMode === "framework"
    && inputs.frameworkModules.risk_management.kind === "builtin") {
    const active = activeRiskPolicies(inputs);
    issues.push(...drawdownIssues(active, riskPolicyEnabled(inputs, "drawdown")));
    if (riskPolicyEnabled(inputs, "takeProfit")) {
      issues.push(...takeProfitIssues(active.takeProfitTiers.length ? active.takeProfitTiers : [{ profitThreshold: "", cumulativeReduction: "" }]));
    }
    if (riskPolicyEnabled(inputs, "stopLoss")) {
      const code = active.stopLossThreshold === "" ? "stopLossRange" : stopLossInputError(active.stopLossThreshold);
      if (code) issues.push({ field: "stopLossThreshold", code });
    }
    if (riskPolicyEnabled(inputs, "maximumHolding")) {
      const code = active.maximumHoldingSessions === "" ? "holdingSessions" : holdingSessionsInputError(active.maximumHoldingSessions);
      if (code) issues.push({ field: "maximumHoldingSessions", code });
    }
  }
  if (inputs.researchKind === "strategy_backtest" && inputs.strategyMode === "framework"
    && inputs.frameworkModules.portfolio_construction.kind === "builtin") {
    const code = holdingSessionsInputError(inputs.minimumHoldingSessions);
    if (code) issues.push({ field: "minimumHoldingSessions", code });
    if (inputs.frameworkModules.risk_management.kind === "builtin" && riskPolicyEnabled(inputs, "maximumHolding") && inputs.minimumHoldingSessions !== ""
      && inputs.maximumHoldingSessions !== "" && Number(inputs.minimumHoldingSessions) > Number(inputs.maximumHoldingSessions)) {
      issues.push({ field: "maximumHoldingSessions", code: "holdingOrder" });
    }
  }
  if (direct) issues.push(...programInputIssues(inputs));
  else if (inputs.researchKind === "strategy_backtest") {
    for (const stage of frameworkStages) {
      const module = inputs.frameworkModules[stage];
      if (module.kind === "python") issues.push(...programInputIssues(module.program).map(issue => ({
        ...issue, field: `${stage}.${issue.field}` as ResearchInputField,
      })));
    }
  }
  if (Array.from(inputs.hypothesis).length > MAX_HYPOTHESIS_LENGTH) issues.push({ field: "hypothesis", code: "notesLength" });
  return issues;
}

export function isCompleteResearchInputs(inputs: ResearchInputs): boolean {
  return researchInputIssues(inputs).length === 0;
}

export function hasUnexecutedChanges(draft: ResearchDraft): boolean {
  const current = researchInputs(draft);
  return !sameInputs(current, draft.lastAdmittedBaseline ?? researchInputs(emptyResearchDraft()));
}

function sameInputs(left: ResearchInputs, right: ResearchInputs): boolean {
  return (Object.keys(left) as (keyof ResearchInputs)[]).every(key => sameInputValue(key, left[key], right[key]));
}

function sameInputValue(key: string, left: unknown, right: unknown): boolean {
  return JSON.stringify(snapshotInputValue(key, left)) === JSON.stringify(snapshotInputValue(key, right));
}

function snapshotInputValue(key: string, value: unknown): unknown {
  if (isRecord(value)) return Object.fromEntries(Object.entries(value).map(([child, item]) => [child, snapshotInputValue(child, item)]));
  return value;
}

export function useResearchAsDraft(
  storage: Pick<Storage, "getItem" | "setItem">,
  researcherId: string,
  folderId: string,
  input: FrozenResearchAuthorableInput,
  confirmDiscard: () => boolean,
): boolean {
  const current = loadResearchDraft(storage, researcherId, folderId);
  const direct = input.research_kind === "strategy_backtest" && input.strategy_mode === "direct";
  const framework = input.research_kind === "strategy_backtest" && input.strategy_mode === "framework";
  const nextInputs: ResearchInputs = {
    ...researchInputs(emptyResearchDraft()), name: current.name,
    formula: "formula" in input ? input.formula ?? "" : "",
    hypothesis: input.hypothesis ?? "", startDate: input.start_date, endDate: input.end_date,
    universe: input.universe, neutralization: "neutralization" in input ? input.neutralization ?? "none" : "none",
    researchKind: input.research_kind, strategyMode: direct ? "direct" : "framework",
    initialCashCny: input.research_kind === "strategy_backtest" ? input.initial_cash_cny : "1000000",
    costs: input.research_kind === "strategy_backtest" ? { ...input.costs } : defaultSimulationCosts(),
    holdingsCount: framework && input.holdings_count !== undefined ? String(input.holdings_count) : "10",
    exposureExpression: framework ? input.exposure_expression ?? "1" : "1",
    volatilityWindow: framework && input.volatility_window !== undefined ? String(input.volatility_window) : "20",
    weighting: framework ? input.weighting ?? "equal_weight" : "equal_weight",
    selectionEverySessions: framework && input.selection_every_sessions !== undefined ? String(input.selection_every_sessions) : "5",
    ...(direct ? programDraft(input.program) : {}),
    frameworkModules: framework ? frameworkDraft(input.modules) : builtinModulesDraft(),
    takeProfitTiers: framework && typeof input.modules.risk_management !== "string" && input.modules.risk_management.kind === "builtin_risk/v1"
      ? takeProfitDraft(input.modules.risk_management.take_profit_tiers ?? []) : [],
    ...drawdownDraft(framework && typeof input.modules.risk_management !== "string" && input.modules.risk_management.kind === "builtin_risk/v1" ? input.modules.risk_management.portfolio_drawdown : undefined),
    stopLossThreshold: framework ? frozenStopLossPercentage(input.modules) : "",
    maximumHoldingSessions: framework ? frozenMaximumHoldingSessions(input.modules) : "",
    minimumHoldingSessions: framework ? frozenMinimumHoldingSessions(input.modules) : "",
    riskPolicySelection: undefined,
  };
  if (
    wouldOverwriteUnexecutedAuthorableValue(current, nextInputs) &&
    !confirmDiscard()
  ) return false;
  persistResearchDraft(storage, researcherId, folderId, {
    ...current,
    ...nextInputs,
    editor: { anchor: nextInputs.formula.length, head: nextInputs.formula.length },
    pendingAdmission: null,
  });
  return true;
}

function wouldOverwriteUnexecutedAuthorableValue(
  draft: ResearchDraft,
  next: ResearchInputs,
): boolean {
  const current = researchInputs(draft);
  const baseline = draft.lastAdmittedBaseline ?? researchInputs(emptyResearchDraft());
  const copiedKeys = [
    "formula",
    "hypothesis",
    "startDate",
    "endDate",
    "universe",
    "neutralization",
    "researchKind",
    "strategyMode",
    "programSource",
    ...drawdownFields, "frameworkModules", "costs", "takeProfitTiers", "riskPolicySelection", "stopLossThreshold", "maximumHoldingSessions", "minimumHoldingSessions",
    "initialCashCny",
    "holdingsCount",
    "selectionEverySessions",
    "exposureExpression",
    "weighting",
    "volatilityWindow",
  ] as const;
  return copiedKeys.some((key) => !sameInputValue(key, current[key], baseline[key])
    && !sameInputValue(key, current[key], next[key]));
}

function readDraft(value: unknown): ResearchDraft | null {
  if (!isRecord(value) || value.storageSchema !== DRAFT_STORAGE_SCHEMA) return null;
  const empty = emptyResearchDraft();
  const inputs = readInputs(value);
  const editor = value.editor;
  if (inputs === null) return null;
  const baseline = value.lastAdmittedBaseline === null ? null : readInputs(restoreInputs(inputs, value.lastAdmittedBaseline));
  const pending = value.pendingAdmission === null ? null : readPendingResearchRun(value.pendingAdmission, inputs);
  if (
    !isRecord(editor) ||
    !isSafeOffset(editor.anchor) ||
    !isSafeOffset(editor.head) ||
    (value.lastAdmittedBaseline !== null && baseline === null) ||
    (value.pendingAdmission !== null && pending === null)
  ) return null;
  return {
    ...empty,
    ...inputs,
    editor: { anchor: editor.anchor, head: editor.head },
    lastAdmittedBaseline: baseline,
    pendingAdmission: pending,
  };
}

function readPendingResearchRun(value: unknown, current: ResearchInputs): PendingResearchRun | null {
  if (
    !isRecord(value) ||
    typeof value.requestId !== "string" ||
    value.requestId.length < 1 ||
    value.requestId.length > 200 ||
    typeof value.folderId !== "string" ||
    value.folderId.length < 1 ||
    value.folderId.length > 200
  ) return null;
  const inputs = readInputs(restoreInputs(current, value.inputs));
  if (inputs === null) return null;
  return { requestId: value.requestId, folderId: value.folderId, inputs };
}

function inputChanges(snapshot: Record<string, unknown>, current: Record<string, unknown>): Record<string, unknown> {
  return Object.fromEntries(Object.entries(current).flatMap(([key, visible]) => {
    const value = snapshot[key];
    if (isRecord(value) && isRecord(visible)) {
      const changes = inputChanges(value, visible);
      return Object.keys(changes).length === 0 ? [] : [[key, changes]];
    }
    return value === visible ? [] : [[key, snapshotInputValue(key, value)]];
  }));
}

function restoreInputs(current: Record<string, unknown>, changes: unknown): Record<string, unknown> | null {
  if (!isRecord(changes) || Object.keys(changes).some(key => !Object.hasOwn(current, key))) return null;
  return Object.fromEntries(Object.entries(current).map(([key, value]) => {
    if (!Object.hasOwn(changes, key)) return [key, value];
    return [key, isRecord(value) ? restoreInputs(value, changes[key]) : changes[key]];
  }));
}

function readInputs(value: unknown): ResearchInputs | null {
  if (!isRecord(value)) return null;
  const keys = [
    "researchKind",
    ...drawdownFields, "strategyMode", "stopLossThreshold", "maximumHoldingSessions", "minimumHoldingSessions",
    "programSource",
    "name",
    "formula",
    "hypothesis",
    "startDate",
    "endDate",
    "universe",
    "neutralization",
    "initialCashCny",
    "holdingsCount",
    "selectionEverySessions",
    "exposureExpression",
    "weighting",
    "volatilityWindow",
  ] as const;
  if (keys.some((key) => typeof value[key] !== "string")) return null;
  const strings = value as Record<(typeof keys)[number], string>;
  if (
    !["factor_evaluation", "strategy_backtest"].includes(strings.researchKind) ||
    !["framework", "direct"].includes(strings.strategyMode) ||
    !["equal_weight", "rank_weight", "inverse_volatility"].includes(strings.weighting) ||
    strings.formula.length > MAX_FORMULA_LENGTH ||
    strings.exposureExpression.length > MAX_FORMULA_LENGTH ||
    keys.some((key) => key === "programSource"
      ? new TextEncoder().encode(strings[key]).byteLength > 65536
      : strings[key].length > MAX_TEXT_LENGTH)
  ) return null;
  const takeProfitTiers = readTakeProfitDraft(value.takeProfitTiers);
  if (takeProfitTiers === null) return null;
  const riskPolicySelection = readRiskPolicySelection(value.riskPolicySelection);
  if (riskPolicySelection === null) return null;
  const costs = readCostInputs(value.costs);
  if (costs === null) return null;
  const modules = value.frameworkModules;
  if (!isRecord(modules)) return null;
  const parsedModules = builtinModulesDraft();
  for (const stage of frameworkStages) {
    const module = modules[stage];
    if (!isRecord(module) || (module.kind !== "builtin" && module.kind !== "python")) return null;
    const program = module.program;
    if (!isRecord(program) || programInputFields.some(field => typeof program[field] !== "string")) return null;
    const inputs = Object.fromEntries(programInputFields.map(field => [field, program[field]])) as ProgramInputs;
    if (new TextEncoder().encode(inputs.programSource).byteLength > 65536) return null;
    parsedModules[stage] = { kind: module.kind, program: inputs };
  }
  const inputs = { ...Object.fromEntries(keys.map((key) => [key, strings[key]])), frameworkModules: parsedModules, costs, takeProfitTiers,
    ...(riskPolicySelection !== undefined ? { riskPolicySelection } : {}),
  } as ResearchInputs;
  return { ...inputs, riskPolicySelection: Object.fromEntries(riskPolicies.map(policy => [policy, riskPolicyEnabled(inputs, policy)])) };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isSafeOffset(value: unknown): value is number {
  return Number.isSafeInteger(value) && (value as number) >= 0;
}
