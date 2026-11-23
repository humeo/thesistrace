import { catalogResearchInputs, scriptedExperiment } from "./scripted-research-model.js";
import type { LanguageModelV3CallOptions } from "@ai-sdk/provider";

import {
  effectRequestId,
  isRecord,
  latestSuccessfulOutput,
  latestUnresolvedTransportFailure,
  latestUserText,
  readRetryAfter,
  requiredTool,
  textContent,
  toolObservations,
  type JsonRecord,
  type ScriptedResearchDecision,
  type ToolObservation,
} from "./scripted-research-support.js";

export const SCRIPTED_FACTOR_BATCH_PROMPT =
  "Compare positive and negative price-rank Alpha signals as Factor Evaluations.";
export const SCRIPTED_STRATEGY_SWEEP_PROMPT =
  "Compare focused and broad holdings for a price-rank Alpha strategy.";
export const SCRIPTED_RESUME_BATCH_PROMPT =
  "Resume the Research Batch from this Chat and explain each authoritative Child Result.";
export const SCRIPTED_BATCH_LIST_PROMPT = "List my recent Research Batches.";
export const SCRIPTED_BATCH_OBSERVATIONS_PROMPT =
  "Inspect all paginated strategy observations for the first child of this Batch.";
export const SCRIPTED_AMBIGUOUS_BATCH_PROMPT = "Compare some research for me.";

type BatchMode = "factor_evaluation" | "strategy_sweep";
const MAX_POLLS = 3;

export function scriptedBatchDecision(options: LanguageModelV3CallOptions): ScriptedResearchDecision | null {
  const latest = latestUserText(options);
  if (!latest) return null;
  if (latest.text === SCRIPTED_AMBIGUOUS_BATCH_PROMPT)
    return text("Which research plans should the batch compare?");
  const current = toolObservations(options, latest.index);
  if (latest.text === SCRIPTED_BATCH_LIST_PROMPT) {
    const failure = toolFailureDecision(options, current);
    if (failure) return failure;
    const page = latestSuccessfulOutput(current, "list_research_batches");
    return page
      ? text(JSON.stringify(page.items))
      : requiredTool(options, "list_research_batches", { limit: 20 });
  }
  const inspect = latest.text === SCRIPTED_BATCH_OBSERVATIONS_PROMPT;
  const resume = latest.text === SCRIPTED_RESUME_BATCH_PROMPT;
  const original =
    resume || inspect
      ? previousBatchIdea(options, latest.index)
      : { index: latest.index, mode: batchMode(latest.text) };
  if (!original?.mode) return resume || inspect ? incomplete() : null;
  const observations = toolObservations(options, original.index);
  if (resume) {
    const retry = latestUnresolvedTransportFailure(observations);
    if (retry) return requiredTool(options, retry.name, retry.input);
  }
  const failure = toolFailureDecision(options, current);
  if (failure) return failure;
  const receipt = latestSuccessfulOutput(observations, "submit_research_batch");
  if (!receipt) {
    const catalog = latestSuccessfulOutput(observations, "lookup_catalog");
    if (!catalog) return requiredTool(options, "lookup_catalog", { ids: ["close", "rank"] });
    const input = catalogResearchInputs(catalog);
    const request = effectRequestId(options, "batch", 1);
    if (!input || !request) return incomplete();
    const strategy = original.mode === "strategy_sweep";
    const items = ["positive-price-rank", "negative-price-rank"].map((name, index) => {
      const experiment = scriptedExperiment(
        input,
        "folder_default",
        strategy || index === 0 ? "rank(close)" : "-rank(close)",
        strategy,
        { start: input.boundedStart, end: input.end },
      );
      if (experiment.plan.task.strategy) experiment.plan.task.strategy.policy.k = index === 0 ? 5 : 10;
      return {
        item_key: strategy ? ["focused", "broad"][index] : name,
        plan: experiment.plan,
        ...(strategy ? { initial_state: experiment.run.initial_state } : {}),
      };
    });
    return requiredTool(options, "submit_research_batch", {
      request_id: request,
      batch_kind: strategy ? "strategy_sweep" : "factor_evaluation",
      scope: {
        data_ref: input.data,
        universe_ref: "top1000",
        period: { decision_from: input.boundedStart, decision_to: input.end },
      },
      items,
    });
  }
  const id = receipt.batch_id;
  if (typeof id !== "string") return incomplete();
  const polls = current.filter((item) => item.name === "get_research_batch" && item.input.id === id);
  const detail = polls.at(-1)?.output;
  if (!detail || ["queued", "running", "cancelling"].includes(String(detail.state))) {
    return polls.length < MAX_POLLS
      ? requiredTool(options, "get_research_batch", { id }, readRetryAfter(detail ?? receipt))
      : text(`Research Batch ${id} is ${detail?.state}.`);
  }
  if (!Array.isArray(detail.items) || detail.batch_id !== id) return incomplete();
  const members = detail.items.filter(isRecord);
  const submitted = observations.find(item => item.name === "submit_research_batch" && item.output.batch_id === id)?.input.items;
  if (!Array.isArray(submitted) || members.length !== submitted.length ||
      members.some((member, index) => !isRecord(submitted[index]) || submitted[index].item_key !== member.item_key)) {
    return incomplete();
  }
  if (
    options.tools?.some((t) => t.type === "function" && t.name === "render_a2ui") &&
    !current.some((item) => item.name === "render_a2ui")
  ) {
    const ids = members.map((m) => m.experiment_id).filter((x): x is string => typeof x === "string");
    if (ids.length) return requiredTool(options, "render_a2ui", { view: "research_runs", runIds: ids });
  }
  const lines = [];
  for (const member of inspect ? members.slice(0, 1) : members) {
    if (member.state !== "succeeded" || typeof member.result_ref !== "string") {
      lines.push(`${member.item_key}: ${member.state}`);
      continue;
    }
    const table = inspect
      ? "portfolio_daily_account"
      : original.mode === "strategy_sweep"
        ? "portfolio_summary"
        : "factor_summary";
    const pages = current.filter(
      (item) =>
        item.name === "read_result" &&
        item.input.result_ref === member.result_ref &&
        item.input.table === table,
    );
    const newest = pages.at(-1)?.output;
    if (
      newest &&
      (newest.result_ref !== member.result_ref || newest.table !== table || !Array.isArray(newest.rows))
    )
      return incomplete();
    if (
      inspect &&
      newest?.next_cursor &&
      (pages.length >= 20 || pages.some((page) => page.input.cursor === newest.next_cursor))
    )
      return incomplete();
    if (!newest || (inspect && typeof newest.next_cursor === "string")) {
      return requiredTool(options, "read_result", {
        result_ref: member.result_ref,
        table,
        limit: 20,
        ...(newest ? { cursor: newest.next_cursor } : {}),
      });
    }
    if (!Array.isArray(newest.rows)) return incomplete();
    lines.push(
      `${member.item_key} ([${member.experiment_id}](/research-runs/${member.experiment_id})): ${JSON.stringify(pages.flatMap((page) => page.output.rows))}`,
    );
  }
  return text(`Research Batch ${id} is ${detail.state}.\n${lines.join("\n")}`);
}

function toolFailureDecision(
  options: LanguageModelV3CallOptions,
  observations: readonly ToolObservation[],
): ScriptedResearchDecision | null {
  const last = observations.at(-1);
  if (typeof last?.output.code !== "string") return null;
  const wait = readRetryAfter(last.output);
  return last.output.code === "TEMPORARILY_UNAVAILABLE" &&
    wait !== undefined &&
    observations.filter((o) => o.name === last.name && o.output.code === last.output.code).length < 3
    ? requiredTool(options, last.name, last.input, wait)
    : text(
        `The Research Tool reported ${last.output.code}. I did not repeat an uncertain effect or claim a Batch result.`,
      );
}

function batchMode(prompt: string): BatchMode | null {
  if (prompt === SCRIPTED_FACTOR_BATCH_PROMPT) return "factor_evaluation";
  return prompt === SCRIPTED_STRATEGY_SWEEP_PROMPT ? "strategy_sweep" : null;
}

function previousBatchIdea(
  options: LanguageModelV3CallOptions,
  before: number,
): Readonly<{ index: number; mode: BatchMode }> | null {
  for (let index = before - 1; index >= 0; index -= 1) {
    const message = options.prompt[index];
    if (message?.role !== "user") continue;
    const mode = batchMode(textContent(message.content));
    if (mode !== null) return { index, mode };
  }
  return null;
}

function text(value: string): ScriptedResearchDecision {
  return { kind: "text", text: value };
}
function incomplete(): ScriptedResearchDecision {
  return text(
    "The current Batch context or authoritative child Result is incomplete or outside display limits. I stopped without inventing Research facts.",
  );
}
