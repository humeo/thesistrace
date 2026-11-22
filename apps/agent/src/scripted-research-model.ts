import type { LanguageModelV3CallOptions } from "@ai-sdk/provider";

import {
  latestUserText,
  textContent,
  toolObservations,
  latestSuccessfulOutput,
  latestUnresolvedTransportFailure,
  requiredTool,
  boundedWindowStart,
  effectRequestId,
  readRetryAfter,
  isRecord,
  catalogHasInputs,
  type JsonRecord,
  type ScriptedResearchDecision,
  type ToolObservation,
} from "./scripted-research-support.js";

import {
  projectResearchA2UIContent,
  createResearchA2UIView,
  type ResearchA2UIViewInput,
} from "@thesistrace/contracts/research-a2ui";

export const SCRIPTED_FACTOR_IDEA_PROMPT =
  "Evaluate a low-volatility Alpha idea as a Factor Evaluation using reliable ThesisTrace defaults.";
export const SCRIPTED_FAILURE_AFTER_ADMISSION_PROMPT =
  "[scripted-failure-after-admission] Submit a low-volatility Factor Evaluation, then test provider failure.";
export const SCRIPTED_STRATEGY_IDEA_PROMPT =
  "Backtest a low-volatility Alpha strategy using reliable ThesisTrace defaults.";
export const SCRIPTED_FORMULA_REPAIR_IDEA_PROMPT =
  "Develop a low-volatility Alpha, repair any Formula issue you discover, and evaluate it.";
export const SCRIPTED_ADMISSION_REPAIR_IDEA_PROMPT =
  "Evaluate a low-volatility Alpha and correct one structured admission issue if needed.";
export const SCRIPTED_SUBMIT_ONLY_IDEA_PROMPT =
  "Submit a low-volatility Factor Evaluation and return as soon as ThesisTrace accepts it.";
export const SCRIPTED_AMBIGUOUS_IDEA_PROMPT = "Research it for me.";
export const SCRIPTED_RETRY_INTERRUPTED_PROMPT =
  "Retry the interrupted Research Tool call with the same request.";
export const SCRIPTED_RESUME_RESEARCH_PROMPT =
  "Resume the accepted ResearchRun from this Chat and explain its authoritative Result when available.";

const RESEARCH_RUN_ID_PATTERN = /^run_[a-f0-9]{20}$/;
const MAX_SCRIPTED_POLLS = 6;
const LOW_VOLATILITY_FORMULA = "rank(-abs(pct_change(close, 1)))";
const INVALID_LOW_VOLATILITY_FORMULA = "rank(-abs(pct_change(clsoe, 1)))";
const LOW_VOLATILITY_HYPOTHESIS =
  "Stocks with smaller recent absolute returns should exhibit more stable near-term performance.";
const CATALOG_IDENTIFIERS = ["abs", "close", "pct_change", "rank"] as const;
const A2UI_TOOL_NAME = "render_a2ui";
type A2UIStage = "proposal" | "status" | "progress" | "result";

export function scriptedResearchDecision(
  options: LanguageModelV3CallOptions,
): ScriptedResearchDecision | null {
  const latestUser = latestUserText(options);
  if (latestUser === undefined) return null;
  if (latestUser.text === SCRIPTED_AMBIGUOUS_IDEA_PROMPT) {
    return {
      kind: "text",
      text: "Which investment signal or behavior should I investigate, and do you want factor evidence or a tradable strategy backtest?",
    };
  }

  const latestMode = ideaMode(latestUser.text);
  const retryInterrupted = latestUser.text === SCRIPTED_RETRY_INTERRUPTED_PROMPT;
  const resumeResearch = latestUser.text === SCRIPTED_RESUME_RESEARCH_PROMPT;
  if (latestMode === null && !retryInterrupted && !resumeResearch) return null;

  const originalIdea =
    retryInterrupted || resumeResearch
      ? latestRecognizedIdea(options, latestUser.index)
      : { index: latestUser.index, mode: latestMode };
  if (originalIdea === null || originalIdea.mode === null) {
    return {
      kind: "text",
      text: "I could not find an interrupted Research request in this Chat history.",
    };
  }

  const observations = toolObservations(options, originalIdea.index);
  if (retryInterrupted || resumeResearch) {
    const unresolved = latestUnresolvedTransportFailure(observations);
    if (unresolved !== undefined) {
      return requiredTool(options, unresolved.name, unresolved.input);
    }
  }

  const latest = observations.at(-1);
  const rejectedAdmission =
    originalIdea.mode === "admission-repair"
      ? observations.find(
          (item) =>
            item.name === "run_experiment" &&
            item.output.code === "INVALID_PLAN" &&
            Array.isArray(item.output.issues) &&
            item.output.issues.some(
              (issue) =>
                isRecord(issue) &&
                issue.code === "WARMUP_UNAVAILABLE" &&
                issue.path === "/run/period/decision_from",
            ),
        )
      : undefined;
  if (latest?.output.code === "TEMPORARILY_UNAVAILABLE") {
    if (
      observations.filter((o) => o.name === latest.name && o.output.code === latest.output.code).length >= 3
    )
      return permanentToolFailure(latest.output);
    const retryAfter = readRetryAfter(latest.output);
    return retryAfter === undefined
      ? permanentToolFailure(latest.output)
      : requiredTool(options, latest.name, latest.input, retryAfter);
  }
  if (latest !== undefined && latest !== rejectedAdmission && typeof latest.output.code === "string") {
    return permanentToolFailure(latest.output);
  }

  const folders = latestSuccessfulOutput(observations, "list_research_folders");
  if (!folders) return requiredTool(options, "list_research_folders", {});
  const catalog = latestSuccessfulOutput(observations, "lookup_catalog");
  if (!catalog) return requiredTool(options, "lookup_catalog", { ids: [...CATALOG_IDENTIFIERS] });
  const folder =
    Array.isArray(folders.items) && folders.items.find((row) => isRecord(row) && row.kind === "default");
  const inputs = catalogResearchInputs(catalog);
  if (
    !isRecord(folder) ||
    typeof folder.folder_id !== "string" ||
    !inputs ||
    !catalogHasInputs(catalog, CATALOG_IDENTIFIERS)
  ) {
    return { kind: "text", text: "The selected data and folder do not support this research." };
  }

  const previews = observations.filter((item) => item.name === "validate_plan");
  const prior = previews
    .filter((item) => !rejectedAdmission || item.promptIndex > rejectedAdmission.promptIndex)
    .at(-1);
  const mode = originalIdea.mode;
  const formula =
    mode === "formula-repair" && !prior ? INVALID_LOW_VOLATILITY_FORMULA : LOW_VOLATILITY_FORMULA;
  const experiment = scriptedExperiment(inputs, folder.folder_id, formula, mode === "strategy", {
    start:
      mode === "admission-repair"
        ? rejectedAdmission || (prior && prior.output.valid === false)
          ? inputs.end
          : inputs.start
        : inputs.boundedStart,
    end: inputs.end,
  });
  if (!prior || prior.output.valid !== true) {
    if (previews.length >= 2) return { kind: "text", text: "The research plan still has validation issues." };
    return requiredTool(options, "validate_plan", {
      plan: experiment.plan,
      context: { mode: "historical", run: experiment.run },
    });
  }
  // The request uses the exact plan and run for which the preview hash was returned.
  if (
    typeof prior.output.compile_hash !== "string" ||
    !isRecord(prior.input.plan) ||
    !isRecord(prior.input.context) ||
    !isRecord(prior.input.context.run)
  ) {
    return invalidResearchSurface();
  }
  if (hasFunctionTool(options, A2UI_TOOL_NAME) && !hasA2UIStage(observations, "proposal")) {
    const period = prior.input.context.run.period;
    if (!isRecord(period)) return invalidResearchSurface();
    return renderResearchSurface(options, "proposal", {
      title: "Low-volatility research",
      explanation: "Validate the signal on the selected published data.",
      formula,
      hypothesis: LOW_VOLATILITY_HYPOTHESIS,
      period: `${period.decision_from} to ${period.decision_to}`,
      researchType: mode === "strategy" ? "Strategy Backtest" : "Factor Evaluation",
      universe: "top1000",
      strategy:
        mode === "strategy"
          ? [{ label: "Holdings", value: "10" }]
          : [{ label: "Forward return", value: "5 trading sessions" }],
    });
  }
  const accepted = latestSuccessfulOutput(observations, "run_experiment");
  if (!accepted) {
    const requestId = effectRequestId(options, "research", previews.length);
    if (!requestId) return { kind: "text", text: "The current request has no stable run identity." };
    return requiredTool(options, "run_experiment", {
      ...experiment,
      plan: prior.input.plan,
      run: prior.input.context.run,
      request_id: requestId,
      expected_compile_hash: prior.output.compile_hash,
    });
  }
  const id = accepted.experiment_id;
  if (typeof id !== "string" || !RESEARCH_RUN_ID_PATTERN.test(id)) return invalidResearchSurface();
  if (hasFunctionTool(options, A2UI_TOOL_NAME) && !hasA2UIStage(observations, "status")) {
    return renderResearchSurface(options, "status", { runId: id });
  }
  if (mode === "submit-only" && !resumeResearch) {
    return { kind: "text", text: `ResearchRun [\`${id}\`](/research-runs/${id}) is **${accepted.state}**.` };
  }
  const polls = observations.filter(
    (item) => item.name === "get_experiment" && item.input.id === id && item.promptIndex > latestUser.index,
  );
  const detail = polls.at(-1)?.output;
  if (detail && detail.experiment_id !== id) return invalidResearchSurface();
  if (
    detail?.state === "running" &&
    hasFunctionTool(options, A2UI_TOOL_NAME) &&
    !hasA2UIStage(observations, "progress")
  ) {
    return renderResearchSurface(options, "progress", { runId: id });
  }
  if (!detail || ["queued", "running", "cancelling"].includes(String(detail.state))) {
    return polls.length < MAX_SCRIPTED_POLLS
      ? requiredTool(options, "get_experiment", { id }, readRetryAfter(detail ?? accepted))
      : { kind: "text", text: `Experiment ${id} is ${detail?.state}.` };
  }
  if (!["succeeded", "failed", "cancelled"].includes(String(detail.state))) return invalidResearchSurface();
  if (detail.state !== "succeeded") {
    return { kind: "text", text: `Experiment ${id} is ${detail.state}.` };
  }
  if (typeof detail.result_ref !== "string") return invalidResearchSurface();
  const table = mode === "strategy" ? "portfolio_summary" : "factor_summary";
  const summary = observations.find(
    (item) =>
      item.name === "read_result" &&
      item.input.result_ref === detail.result_ref &&
      item.input.table === table,
  );
  if (!summary) return requiredTool(options, "read_result", { result_ref: detail.result_ref, table });
  if (
    summary.output.result_ref !== detail.result_ref ||
    summary.output.table !== table ||
    !Array.isArray(summary.output.rows) ||
    !summary.output.rows.every(
      (row) =>
        isRecord(row) &&
        isRecord(row.values) &&
        typeof row.values.metric_id === "string" &&
        (typeof row.values.value === "number" ||
          (row.values.value === null && typeof row.values.reason === "string")),
    )
  )
    return invalidResearchSurface();
  if (hasFunctionTool(options, A2UI_TOOL_NAME) && !hasA2UIStage(observations, "result")) {
    return renderResearchSurface(options, "result", { runId: id });
  }
  const metrics = summary.output.rows
    .filter(isRecord)
    .map((row) => row.values)
    .filter(isRecord)
    .map((row) => `${row.metric_id}: ${row.value ?? row.reason ?? "unavailable"}`);
  return {
    kind: "text",
    text: `ResearchRun [\`${id}\`](/research-runs/${id}) succeeded. ${metrics.join(", ")}`,
  };
}

export function catalogResearchInputs(catalog: JsonRecord) {
  const price =
    Array.isArray(catalog.items) && catalog.items.find((item) => isRecord(item) && item.id === "close");
  if (!isRecord(price) || !isRecord(price.detail) || !isRecord(price.detail.coverage)) return null;
  const { available_from: start, published_through: end } = price.detail.coverage;
  if (
    typeof start !== "string" ||
    typeof end !== "string" ||
    typeof catalog.catalog_ref !== "string" ||
    typeof catalog.data_ref !== "string"
  )
    return null;
  const boundedStart = boundedWindowStart(start, end);
  return boundedStart
    ? { start, end, boundedStart, catalog: catalog.catalog_ref, data: catalog.data_ref }
    : null;
}

export function scriptedExperiment(
  inputs: NonNullable<ReturnType<typeof catalogResearchInputs>>,
  folder: string,
  expression: string,
  strategy: boolean,
  dates: { start: string; end: string },
) {
  const signal = {
    expression,
    universe_ref: "top1000",
    decision_at: "after_close",
    direction: "higher_is_better",
    missing: "exclude_and_count",
    neutralization: "none",
  };
  const task = strategy
    ? {
        kind: "strategy_backtest",
        strategy: {
          schedule: { at: "after_close", every_sessions: 5, anchor: "first_decision" },
          policy: {
            kind: "top_k_equal_weight",
            score: signal,
            k: 10,
            tie_break: "asset_id",
            fee_budget: "within_target",
          },
          execution: {
            at: "next_open",
            market_rules_ref: "cn_a_daily_lots_v1",
            cost_model_ref: "cn_a_standard_costs_v1",
            unfilled: "cancel_remainder",
          },
        },
      }
    : {
        kind: "factor_evaluation",
        signal,
        label: { price: "adjusted_open", entry_offset_sessions: 1, holding_sessions: [5] },
        metrics: ["mean_daily_rank_ic"],
      };
  return {
    name: "Low-volatility research",
    folder_id: folder,
    hypothesis: LOW_VOLATILITY_HYPOTHESIS,
    plan: { language_version: 1, catalog_ref: inputs.catalog, task },
    run: {
      data_ref: inputs.data,
      period: { decision_from: dates.start, decision_to: dates.end },
      ...(strategy ? { initial_state: { kind: "cash", currency: "CNY", amount: "100000.00" } } : {}),
    },
  };
}

function renderResearchSurface(
  options: LanguageModelV3CallOptions,
  stage: A2UIStage,
  payload: JsonRecord,
): ScriptedResearchDecision {
  const input =
    stage === "proposal"
      ? proposalSurface(payload)
      : stage === "result"
        ? resultSurface(payload)
        : statusSurface(stage, payload);
  if (input === null) return invalidResearchSurface();
  const projected = projectResearchA2UIContent(
    createResearchA2UIView(input as ResearchA2UIViewInput, "scripted-preview"),
  );
  return projected.valid && projected.kind === "ready"
    ? requiredTool(options, A2UI_TOOL_NAME, input)
    : invalidResearchSurface();
}

function invalidResearchSurface(): ScriptedResearchDecision {
  return {
    kind: "text",
    text: "The authoritative research display data is incomplete or outside the display limits. I did not create a surface or invent replacement Research facts.",
  };
}

function hasA2UIStage(observations: readonly ToolObservation[], stage: A2UIStage): boolean {
  if (stage === "proposal")
    return observations.some((item) => item.name === A2UI_TOOL_NAME && item.input.view === "alpha_proposal");
  const anchor =
    stage === "progress"
      ? observations.find((item) => item.name === "get_experiment" && item.output.state === "running")
          ?.promptIndex
      : stage === "result"
        ? observations.filter((item) => item.name === "read_result").at(-1)?.promptIndex
        : observations.find(
            (item) => item.name === "run_experiment" && typeof item.output.experiment_id === "string",
          )?.promptIndex;
  return (
    anchor !== undefined &&
    observations.some(
      (item) =>
        item.name === A2UI_TOOL_NAME && item.input.view === "research_runs" && item.promptIndex > anchor,
    )
  );
}

function proposalSurface(payload: JsonRecord): JsonRecord {
  return {
    view: "alpha_proposal",
    proposal: {
      explanation: payload.explanation,
      formula: payload.formula,
      hypothesis: payload.hypothesis,
      period: payload.period,
      researchType: payload.researchType,
      ...(payload.strategy ? { strategy: payload.strategy } : {}),
      title: payload.title,
      universe: payload.universe,
    },
  };
}
function statusSurface(_stage: "progress" | "status", payload: JsonRecord): JsonRecord | null {
  return typeof payload.runId === "string" ? { view: "research_runs", runIds: [payload.runId] } : null;
}
function resultSurface(payload: JsonRecord): JsonRecord | null {
  return typeof payload.runId === "string" ? { view: "research_runs", runIds: [payload.runId] } : null;
}

function hasFunctionTool(options: LanguageModelV3CallOptions, name: string): boolean {
  return options.tools?.some((tool) => tool.type === "function" && tool.name === name) === true;
}

function ideaMode(
  text: string,
): "factor" | "strategy" | "formula-repair" | "admission-repair" | "submit-only" | null {
  switch (text) {
    case SCRIPTED_FACTOR_IDEA_PROMPT:
      return "factor";
    case SCRIPTED_FAILURE_AFTER_ADMISSION_PROMPT:
      return "factor";
    case SCRIPTED_STRATEGY_IDEA_PROMPT:
      return "strategy";
    case SCRIPTED_FORMULA_REPAIR_IDEA_PROMPT:
      return "formula-repair";
    case SCRIPTED_ADMISSION_REPAIR_IDEA_PROMPT:
      return "admission-repair";
    case SCRIPTED_SUBMIT_ONLY_IDEA_PROMPT:
      return "submit-only";
    default:
      return null;
  }
}

function latestRecognizedIdea(
  options: LanguageModelV3CallOptions,
  beforeIndex: number,
): Readonly<{
  index: number;
  mode: ReturnType<typeof ideaMode>;
}> | null {
  for (let index = beforeIndex - 1; index >= 0; index -= 1) {
    const message = options.prompt[index];
    if (message?.role !== "user") continue;
    const text = textContent(message.content);
    const mode = ideaMode(text);
    if (mode !== null) return { index, mode };
  }
  return null;
}

function permanentToolFailure(output: JsonRecord): ScriptedResearchDecision {
  const code = typeof output.code === "string" ? output.code : "UNKNOWN";
  return {
    kind: "text",
    text: `The Research Tool returned ${code}. I stopped this Agent Run without retrying a permanent failure or claiming that Research changed.`,
  };
}
