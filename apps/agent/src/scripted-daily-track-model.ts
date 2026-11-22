import type { LanguageModelV3CallOptions } from "@ai-sdk/provider";

import {
  effectRequestId,
  isRecord,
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

export const SCRIPTED_START_DAILY_TRACK_PROMPT =
  "Start daily tracking for the successful Strategy in this Chat.";
export const SCRIPTED_RELOAD_DAILY_TRACK_PROMPT =
  "Reload the DailyTrack view in this Chat and explain its current observations.";
export const SCRIPTED_REFRESH_DAILY_TRACK_PROMPT =
  "Refresh the active DailyTrack in this Chat if it is eligible.";
const SCRIPTED_RETRY_DAILY_TRACK_PROMPT = "Retry the blocked DailyTrack in this Chat if it is eligible.";
export const SCRIPTED_RESUME_DAILY_TRACK_PROMPT =
  "Resume DailyTrack from this Chat using the same MCP command.";
export const SCRIPTED_LIST_DAILY_TRACKS_PROMPT = "List my recent DailyTracks.";
export const SCRIPTED_STOP_DAILY_TRACK_PROMPT = "Stop the DailyTrack in this Chat.";

const TRACK_ID = /^track_[a-f0-9]{20}$/;
const MAX_POLLS = 3;
type Intent = Readonly<{ kind: "start" | "reload" | "refresh" | "retry"; id?: string }>;

// Deterministic model fixture only. Real models, not the production Host, own
// these decisions using current Discovery and authoritative Tool results.
export function scriptedDailyTrackDecision(
  options: LanguageModelV3CallOptions,
): ScriptedResearchDecision | null {
  const latest = latestUserText(options);
  if (latest === undefined) return null;
  const all = toolObservations(options, -1);
  const current = all.filter((item) => item.promptIndex > latest.index);
  const resume = latest.text === SCRIPTED_RESUME_DAILY_TRACK_PROMPT;
  const stop = latest.text === SCRIPTED_STOP_DAILY_TRACK_PROMPT;
  const listing = latest.text === SCRIPTED_LIST_DAILY_TRACKS_PROMPT;
  const original = resume
    ? previousIntent(options, latest.index)
    : { index: latest.index, intent: intentFor(latest.text) };
  if (!listing && !stop && !resume && !original?.intent) return null;
  const operation = all.filter((item) => item.promptIndex > (original?.index ?? latest.index));
  if (resume) {
    const unresolved = latestUnresolvedTransportFailure(operation);
    if (unresolved) return requiredTool(options, unresolved.name, unresolved.input);
  }
  const failed = failureDecision(options, current);
  if (failed) return failed;
  if (listing) {
    const page = current.find((item) => item.name === "list_forward_tests")?.output;
    if (!page) return requiredTool(options, "list_forward_tests", { limit: 20 });
    if (!Array.isArray(page.items)) return incomplete();
    return text(
      page.items
        .filter(isRecord)
        .map((item) => `${item.forward_test_id}: ${item.state}`)
        .join("\n") || "No tracked strategies.",
    );
  }
  const intent = original?.intent;
  let id =
    intent?.id ??
    [...all]
      .reverse()
      .map((item) => item.output.forward_test_id)
      .find((value) => typeof value === "string");
  if (intent?.kind === "start") {
    const started = operation.find((item) => item.name === "start_forward_test")?.output;
    if (started) {
      if (typeof started.forward_test_id !== "string") return incomplete();
      id = started.forward_test_id;
    } else {
      const source =
        intent.id ??
        [...all]
          .reverse()
          .find(
            (item) =>
              item.name === "get_experiment" &&
              item.output.kind === "strategy_backtest" &&
              item.output.state === "succeeded",
          )?.output.experiment_id;
      if (typeof source !== "string") return text("Specify the successful strategy experiment to track.");
      const detail = operation.find(
        (item) => item.name === "get_experiment" && item.input.id === source,
      )?.output;
      if (!detail) return requiredTool(options, "get_experiment", { id: source });
      if (
        detail.state !== "succeeded" ||
        detail.kind !== "strategy_backtest" ||
        typeof detail.plan_ref !== "string"
      )
        return incomplete();
      const catalog = operation.find((item) => item.name === "lookup_catalog")?.output;
      if (!catalog) return requiredTool(options, "lookup_catalog", { kinds: ["data_source"], limit: 1 });
      if (
        typeof catalog.data_source_ref !== "string" ||
        !isRecord(detail.run) ||
        !isRecord(detail.run.initial_state) ||
        detail.run.initial_state.kind !== "cash"
      )
        return text("Specify the starting cash for the new tracking account.");
      const request = effectRequestId(options, "track_start", 1);
      if (!request) return incomplete();
      return requiredTool(options, "start_forward_test", {
        request_id: request,
        plan: { plan_ref: detail.plan_ref },
        data_source_ref: catalog.data_source_ref,
        initial_state: detail.run.initial_state,
      });
    }
  }
  if (typeof id !== "string" || !TRACK_ID.test(id)) return text("Specify the tracked strategy ID.");
  const action = stop
    ? "stop_forward_test"
    : intent?.kind === "refresh" || intent?.kind === "retry"
      ? "refresh_forward_test"
      : undefined;
  let lastAction = original?.index ?? latest.index;
  if (action) {
    if (!options.tools?.some((tool) => tool.type === "function" && tool.name === action))
      return text("This action is unavailable for the current grant.");
    const applied = operation.find((item) => item.name === action && item.input.id === id);
    if (!applied) {
      if (action === "refresh_forward_test") {
        const prior = operation.find(item => item.name === "get_forward_test" && item.input.id === id)?.output;
        if (!prior) return requiredTool(options, "get_forward_test", { id });
        if (!["active", "blocked"].includes(String(prior.state))) return text("This tracked strategy cannot be refreshed.");
      }
      const request = effectRequestId(options, action, 1);
      return request ? requiredTool(options, action, { id, request_id: request }) : incomplete();
    }
    lastAction = applied.promptIndex;
  }
  const polls = operation.filter(
    (item) => item.promptIndex > lastAction && item.name === "get_forward_test" && item.input.id === id,
  );
  const detail = polls.at(-1)?.output;
  if (
    !detail ||
    (isRecord(detail.last_advance) &&
      ["queued", "running"].includes(String(detail.last_advance.state)) &&
      polls.length < MAX_POLLS)
  ) {
    return requiredTool(options, "get_forward_test", { id }, detail ? 1 : undefined);
  }
  if (
    typeof detail.result_ref === "string" &&
    !operation.some((item) => item.name === "read_result" && item.input.result_ref === detail.result_ref)
  ) {
    return requiredTool(options, "read_result", { result_ref: detail.result_ref });
  }
  if (
    options.tools?.some((t) => t.type === "function" && t.name === "render_a2ui") &&
    !current.some((item) => item.name === "render_a2ui")
  ) {
    return requiredTool(options, "render_a2ui", { view: "daily_track", trackId: id });
  }
  return text(
    `DailyTrack ${id} is ${detail.state}. Calculated through ${detail.decision_through ?? "its registration date"}.`,
  );
}

function intentFor(prompt: string): Intent | null {
  if (prompt === SCRIPTED_START_DAILY_TRACK_PROMPT) return { kind: "start" };
  if (prompt === SCRIPTED_RELOAD_DAILY_TRACK_PROMPT) return { kind: "reload" };
  if (prompt === SCRIPTED_REFRESH_DAILY_TRACK_PROMPT) return { kind: "refresh" };
  if (prompt === SCRIPTED_RETRY_DAILY_TRACK_PROMPT) return { kind: "retry" };
  const start = /^Start daily tracking for (run_[a-f0-9]{20})\.$/.exec(prompt);
  if (start?.[1] !== undefined) return { kind: "start", id: start[1] };
  const track = /^(Reload|Refresh|Retry blocked) DailyTrack (track_[a-f0-9]{20})\.$/.exec(prompt);
  const kind = track?.[1] === "Reload" ? "reload" : track?.[1] === "Refresh" ? "refresh" : "retry";
  return track?.[2] === undefined ? null : { kind, id: track[2] };
}

function previousIntent(
  options: LanguageModelV3CallOptions,
  before: number,
): { index: number; intent: Intent } | null {
  for (let index = before - 1; index >= 0; index -= 1) {
    const message = options.prompt[index];
    if (message?.role !== "user") continue;
    const intent = intentFor(textContent(message.content));
    if (intent !== null) return { index, intent };
  }
  return null;
}

function failureDecision(
  options: LanguageModelV3CallOptions,
  current: readonly ToolObservation[],
): ScriptedResearchDecision | null {
  const last = current.at(-1);
  if (typeof last?.output.code !== "string") return null;
  const attempts = current.filter(
    (item) => item.name === last.name && typeof item.output.code === "string",
  ).length;
  const wait = readRetryAfter(last.output);
  return last.output.code === "TEMPORARILY_UNAVAILABLE" && wait !== undefined && attempts < 3
    ? requiredTool(options, last.name, last.input, wait)
    : text(
        `The DailyTrack Tool reported ${last.output.code}. I stopped without repeating an uncertain effect, changing Track lifecycle, or inventing current results.`,
      );
}

function text(value: string): ScriptedResearchDecision {
  return { kind: "text", text: value };
}
function incomplete(): ScriptedResearchDecision {
  return text(
    "The current DailyTrack result is incomplete, changed during these reads, or exceeds display limits. Reload authoritative state before making another claim.",
  );
}
