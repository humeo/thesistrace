import { ResearchError } from "./errors.mjs";
import { validateInput } from "./contract.mjs";
import {sha256} from "./sha256.mjs";

// Object keys in the public contract are identifiers. Arrays retain their order
// except for the factor horizons and requested metrics, which are sets.
export async function contentHash(value) {
  const canonical = JSON.stringify(value, (_key, node) => {
    if (node === null || typeof node !== "object" || Array.isArray(node)) return node;
    return Object.fromEntries(Object.keys(node).sort().map(key => [key, node[key]]));
  });
  return sha256(new TextEncoder().encode(canonical));
}

function marketInstant(value) {
  const millis = Date.parse(value);
  if (!Number.isFinite(millis)) throw new ResearchError("INVALID_INPUT", "Invalid observation time", "/run/period/observe_through");
  const local = new Date(millis + 8 * 3600_000).toISOString().slice(0, 19);
  const fraction = /\.(\d+)/.exec(value)?.[1].slice(0, 6).padEnd(6, "0");
  return local + (fraction && Number(fraction) ? "." + fraction : "") + "+08:00";
}

export function normalizeResearch(plan,run) {
  const { period } = run;
  period.observe_through = marketInstant(period.observe_through ?? period.decision_to + "T15:00:00+08:00");
  if (!run.initial_state) run.evidence_level ??= "standard";
  if (plan.task?.kind === "factor_evaluation") {
    plan.task.metrics.sort();
    plan.task.label.holding_sessions.sort((a, b) => a - b);
  }
  if(plan.task?.kind==="strategy_backtest")plan.task.strategy.execution.unfilled??="cancel_remainder";
}

export async function experimentIntent(raw) {
  validateInput("run_experiment", raw);
  const command = structuredClone(raw);
  command.folder_id ??= "folder_default";
  command.name ??= null;
  command.hypothesis ??= null;
  command.derived_from ??= null;
  command.expected_compile_hash ??= null;
  normalizeResearch(command.plan,command.run);
  const { request_id, ...intent } = command;
  return { command, hash: await contentHash(intent) };
}
