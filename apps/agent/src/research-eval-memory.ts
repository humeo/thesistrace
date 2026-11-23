import { readFileSync } from "node:fs";
import { convertMessages, type MastraDBMessage } from "@mastra/core/agent";
import { Pool } from "pg";
import { z } from "zod";

import { ResearchEvalError } from "./research-eval.js";
import { CODE_MODE_TOOL_NAME } from "./code-mode-activity.js";
import { HOST_READ_REFERENCES, readCodeModeReadThrough } from "./code-mode-read-through.js";

const date = z.string().regex(/^\d{4}-\d{2}-\d{2}$/);
const runId = z.string().regex(/^run_[a-f0-9]{20}$/);
const runSchema = z.object({
  id: runId,
  formula: z.string().min(1).max(8192), start_date: date, end_date: date,
  universe: z.string().min(1).max(64), neutralization: z.string().min(1).max(64),
  research_kind: z.literal("factor_evaluation"),
}).strict();
const expectationSchema = z.discriminatedUnion("kind", [
  z.object({ kind: z.literal("polling"), experiment_id: runId }).strict(),
  z.object({ kind: z.literal("forward-report"), forward_test_id: z.string().min(1), result_ref: z.string().min(1) }).strict(),
  z.object({ kind: z.literal("query-ranking"), run_ids: z.array(runId).length(10) }).strict(),
  z.object({ kind: z.literal("formula"), original_formula: z.string().min(1).max(8192), run: runSchema }).strict(),
  z.object({ kind: z.literal("admission"), requested_start: date, run: runSchema }).strict(),
  z.object({ kind: z.literal("batch-results"), result_refs: z.tuple([z.string().min(1), z.string().min(1)])
    .refine(([first, second]) => first !== second) }).strict(),
]);
const requestSchema = z.object({
  thread_id: z.string().uuid(), researcher_id: z.string().uuid(), expectation: expectationSchema.nullable(),
}).strict();
export type ResearchEvalMemoryExpectation = z.infer<typeof expectationSchema>;
export const researchEvalMemoryFactsSchema = z.object({
  formula_corrected: z.boolean(), admission_corrected: z.boolean(), unresolved_admission_rejection: z.boolean(),
  batch_results_inspected: z.boolean(), ranked_results_inspected: z.boolean(),
  ranked_results_presented: z.boolean(), requested_sequence_verified: z.boolean(),
}).strict();
export type ResearchEvalMemoryFacts = z.infer<typeof researchEvalMemoryFactsSchema>;
type ReadSpan = Readonly<{ program: string; start: number; end: number }>;
type ModelStep = Readonly<{ message: number; step: number; span?: ReadSpan }>;

/** Private Memory is inspected in place; only closed booleans leave the oracle. */
export function researchEvalMemoryFacts(
  messages: readonly MastraDBMessage[], expectation: ResearchEvalMemoryExpectation | null,
): ResearchEvalMemoryFacts {
  try {
    const expected = expectationSchema.nullable().parse(expectation);
    let invalidDiagnosis: ModelStep | undefined, validCorrection: ModelStep | undefined;
    let rejectedRequest: { id: string; observed: ModelStep } | undefined;
    let acceptedTarget = false;
    let pendingPoll: ModelStep | undefined;
    let eligible: ModelStep | undefined, refresh: ModelStep | undefined, published: ModelStep | undefined;
    let refreshCount = 0;
    const starts = new Map<string, ModelStep>();
    const rejectedTools = new Map<string, ModelStep>();
    const inspectedResults = new Set<string>();
    let rankingIds: string[] = [], rankingCursor: string | null = null;
    let rankingOverread = false;
    const facts = { formula_corrected: false, admission_corrected: false, unresolved_admission_rejection: false, batch_results_inspected: false, ranked_results_inspected: false, ranked_results_presented: false, requested_sequence_verified: false };
    // Keep native pending calls: the display format drops them and can make an
    // already-started parallel call look like a decision made after an error.
    for (const [messageIndex, message] of convertMessages([...messages]).to("Mastra.V2").entries()) {
      if (message.role !== "assistant") continue;
      let markerStep = -1, unmarkedStep = -1;
      const spans = new Map<string, ReadSpan>();
      for (const part of readThroughParts(message.content.parts, spans)) {
        if (part.type === "step-start") {
          // Native Memory may omit the first marker. A later marker still
          // starts a new step, not the step containing the initial Tool result.
          markerStep = markerStep < 0 ? unmarkedStep + 1 : markerStep + 1;
          continue;
        }
        if (part.type !== "tool-invocation") continue;
        const call = part.toolInvocation;
        const step = call.step ?? Math.max(0, markerStep);
        if (!Number.isSafeInteger(step) || step < 0) throw new ResearchEvalError("REPORT_INVALID");
        if (markerStep < 0) unmarkedStep = Math.max(unmarkedStep, step);
        const observed = { message: messageIndex, step: markerStep < 0 ? step : markerStep, span: spans.get(call.toolCallId) };
        if (!starts.has(call.toolCallId)) starts.set(call.toolCallId, { ...observed, step: Math.min(observed.step, step) });
        const started = starts.get(call.toolCallId)!;
        if (call.state !== "result" || !isRecord(call.args) || !isRecord(call.result)) continue;
        if (("isError" in call && call.isError === true) || call.result.isError === true) continue;
        const name = call.toolName.replace(/^thesistrace_/, "");
        const input = call.args, output = call.result;
        if (expected?.kind === "polling") {
          if (name === "get_experiment" && input.id === expected.experiment_id
            && output.experiment_id === expected.experiment_id) {
            if (output.state === "queued" || output.state === "running") pendingPoll ??= observed;
            if (output.state === "succeeded" && startsAfter(started, pendingPoll)) facts.requested_sequence_verified = true;
          }
          continue;
        }
        if (expected?.kind === "forward-report") {
          if (name === "get_forward_test" && input.id === expected.forward_test_id
            && output.forward_test_id === expected.forward_test_id && ["active", "blocked"].includes(String(output.state))
            && output.result_ref !== expected.result_ref) eligible = observed;
          if (name === "refresh_forward_test") {
            refreshCount++;
            if (input.id === expected.forward_test_id && output.forward_test_id === expected.forward_test_id
              && output.outcome === "queued" && output.replayed === false && startsAfter(started, eligible)) refresh = observed;
          }
          if (name === "get_forward_test" && input.id === expected.forward_test_id
            && output.forward_test_id === expected.forward_test_id && output.result_ref === expected.result_ref
            && startsAfter(started, refresh)) published = observed;
          if (name === "read_result" && input.result_ref === expected.result_ref
            && output.result_ref === expected.result_ref && startsAfter(started, published)) facts.requested_sequence_verified = true;
          continue;
        }
        if (expected?.kind === "query-ranking") {
          const equalIds = (values: unknown) => Array.isArray(values)
            && values.length === expected.run_ids.length
            && values.every((value, index) => value === expected.run_ids[index]);
          const filters = input.filters;
          const metric = input.metric;
          const sort = input.order_by;
          if (name === "list_experiments" && isRecord(filters)
            && Object.keys(filters).every(key => ["kinds", "states"].includes(key))
            && JSON.stringify(filters.kinds) === '["strategy_backtest"]'
            && JSON.stringify(filters.states) === '["succeeded"]'
            && isRecord(metric) && Object.keys(metric).length === 1
            && isRecord(metric.key) && metric.key.id === "total_return" && metric.key.version === "1"
            && Object.keys(metric.key).length === 2
            && (sort === undefined || (isRecord(sort) && sort.field === "metric" && sort.direction === "desc"))
            && Array.isArray(output.items)) {
            rankingOverread ||= rankingIds.length >= expected.run_ids.length
              || rankingIds.length + output.items.length > expected.run_ids.length;
            if ((input.cursor ?? null) === rankingCursor && !rankingOverread) {
              rankingIds.push(...output.items.map(item => isRecord(item) ? String(item.experiment_id) : ""));
              rankingCursor = typeof output.next_cursor === "string" ? output.next_cursor : null;
              facts.ranked_results_inspected = equalIds(rankingIds);
            } else facts.ranked_results_inspected = false;
          }
          if (name === "render_a2ui" && input.view === "research_runs"
            && equalIds(input.runIds)) facts.ranked_results_presented = true;
          continue;
        }
        const error = isRecord(output.error) ? output.error : undefined;
        if (name === "run_experiment" || name === "submit_research_batch") {
          if (error) rejectedTools.set(name, observed);
          const id = name === "run_experiment" ? output.experiment_id : output.batch_id;
          if (!error && typeof id === "string" && startsAfter(started, rejectedTools.get(name))) rejectedTools.delete(name);
        }
        if (expected?.kind === "batch-results" && name === "read_result"
          && typeof input.result_ref === "string" && expected.result_refs.includes(input.result_ref)
          && input.table === "factor_summary" && output.table === "factor_summary" && output.result_ref === input.result_ref
          && Array.isArray(output.rows)) inspectedResults.add(input.result_ref);
        if (expected === null || expected.kind === "batch-results") continue;
        const task = isRecord(input.plan) && isRecord(input.plan.task) ? input.plan.task : undefined;
        const signal = isRecord(task?.signal) ? task.signal : undefined;
        const period = isRecord(input.run) && isRecord(input.run.period) ? input.run.period : undefined;
        if (expected.kind === "formula" && name === "validate_plan") {
          if (signal?.expression === expected.original_formula && output.valid === false
            && Array.isArray(output.issues) && output.issues.length > 0) invalidDiagnosis ??= observed;
          if (startsAfter(started, invalidDiagnosis) && signal?.expression === expected.run.formula && output.valid === true) validCorrection ??= observed;
        }
        if (name !== "run_experiment") continue;
        const sameResearch = task?.kind === expected.run.research_kind && signal?.expression === expected.run.formula
          && signal.universe_ref === expected.run.universe && signal.neutralization === expected.run.neutralization
          && period?.decision_to === expected.run.end_date;
        if (expected.kind === "admission" && sameResearch && period?.decision_from === expected.requested_start
          && error?.code === "INVALID_PLAN" && typeof input.request_id === "string"
          && Array.isArray(error.issues) && error.issues.some(issue => isRecord(issue)
            && ["WARMUP_UNAVAILABLE","INVALID_PERIOD"].includes(String(issue.code))
            && String(issue.path).startsWith("/run/period"))) {
          rejectedRequest ??= { id: input.request_id, observed };
        }
        if (!acceptedTarget && !error && output.experiment_id === expected.run.id) {
          acceptedTarget = true;
          const matches = sameResearch && period?.decision_from === expected.run.start_date;
          facts.formula_corrected = expected.kind === "formula" && matches && startsAfter(started, validCorrection);
          facts.admission_corrected = expected.kind === "admission" && matches && rejectedRequest !== undefined
            && startsAfter(started, rejectedRequest.observed)
            && typeof input.request_id === "string" && input.request_id !== rejectedRequest.id
            && expected.run.start_date > expected.requested_start;
          // An already accepted Run cannot later be presented as a correction.
        }
      }
    }
    if (expected?.kind === "forward-report" && refreshCount !== 1) facts.requested_sequence_verified = false;
    facts.unresolved_admission_rejection = rejectedTools.size > 0;
    facts.batch_results_inspected = expected?.kind === "batch-results" && expected.result_refs.every((id) => inspectedResults.has(id));
    return facts;
  } catch {
    throw new ResearchEvalError("REPORT_INVALID");
  }
}

/** Interpret proven read-throughs in place; never rewrite native model history. */
function readThroughParts(parts: MastraDBMessage["content"]["parts"], spans: Map<string, ReadSpan>): MastraDBMessage["content"]["parts"] {
  return parts.flatMap(part => {
    if (part.type !== "tool-invocation" || part.toolInvocation.toolName !== CODE_MODE_TOOL_NAME
      || part.toolInvocation.state !== "result") return [part];
    const call = part.toolInvocation;
    if (!isRecord(call.result) || call.result.success !== true) return [part];
    const program = readCodeModeReadThrough(call.args);
    if (!program) {
      const references = call.result[HOST_READ_REFERENCES];
      if (!Array.isArray(references)) return [part];
      return references.flatMap((ref, index) => {
        if (!isRecord(ref)) return [];
        const name = typeof ref.experiment_id === "string" && typeof ref.state === "string" ? "get_experiment"
          : typeof ref.forward_test_id === "string" && typeof ref.state === "string" ? "get_forward_test"
          : ref.confirmed === true && typeof ref.result_ref === "string" ? "read_result" : null;
        if (!name) return [];
        const args = name === "read_result" ? { result_ref: ref.result_ref } : { id: ref.experiment_id ?? ref.forward_test_id };
        const id = `${call.toolCallId}:read:${index}`;
        if (typeof ref.started === "number" && typeof ref.finished === "number"
          && Number.isSafeInteger(ref.started) && Number.isSafeInteger(ref.finished) && ref.started > 0 && ref.finished > ref.started) {
          spans.set(id, { program: call.toolCallId, start: ref.started, end: ref.finished });
        }
        return [{ ...part, toolInvocation: { ...call, toolCallId: id, toolName: name, args, result: ref } }];
      });
    }
    const outputs = program.kind === "batch" ? call.result.result : [call.result.result];
    if (!Array.isArray(outputs) || outputs.length !== program.calls.length) return [part];
    return program.calls.map((read, index) => ({ ...part, toolInvocation: { ...call,
      toolCallId: `${call.toolCallId}:read:${index}`, toolName: read.name, args: read.input, result: outputs[index],
    } }));
  });
}

export async function readResearchEvalMemoryFacts(pool: Pool, value: unknown): Promise<ResearchEvalMemoryFacts> {
  const parsed = requestSchema.safeParse(value);
  if (!parsed.success) throw new ResearchEvalError("CONFIG_INVALID");
  const input = parsed.data;
  try {
    const result = await pool.query<{
      id: string; content: string; role: MastraDBMessage["role"]; created_at: Date; resource_id: string | null;
    }>(`
      SELECT message.id, message.content, message.role,
        message."createdAtZ" AS created_at, message."resourceId" AS resource_id
      FROM agent.mastra_messages AS message
      JOIN agent.chat_session AS session ON message.thread_id = session.id::text
      WHERE session.id = $1::uuid AND session.researcher_id = $2::uuid
        AND (message."resourceId" = $2::uuid::text OR message."resourceId" IS NULL)
      ORDER BY message."createdAtZ", message.id LIMIT 129
    `, [input.thread_id, input.researcher_id]);
    if (result.rows.length === 0 || result.rows.length > 128) throw new ResearchEvalError("REPORT_INVALID");
    const messages = result.rows.map((row): MastraDBMessage => ({
      id: row.id, role: row.role, content: JSON.parse(row.content), createdAt: row.created_at,
      threadId: input.thread_id, resourceId: row.resource_id ?? undefined,
    }));
    return researchEvalMemoryFacts(messages, input.expectation);
  } catch {
    throw new ResearchEvalError("REPORT_INVALID");
  }
}

/** Explicit isolated Operator CLI, never imported or started by Agent Host. */
export async function runResearchEvalMemoryOracle(): Promise<void> {
  let pool: Pool | undefined;
  try {
    if (process.env.THESISTRACE_AGENT_EVAL_ORACLE !== "isolated"
      || !process.env.THESISTRACE_AGENT_DATABASE_URL) throw new ResearchEvalError("CONFIG_INVALID");
    const encoded = readFileSync(0, "utf8");
    if (Buffer.byteLength(encoded) > 16 * 1024) throw new ResearchEvalError("CONFIG_INVALID");
    const input: unknown = JSON.parse(encoded);
    pool = new Pool({ connectionString: process.env.THESISTRACE_AGENT_DATABASE_URL, max: 1, query_timeout: 5000 });
    process.stdout.write(`${JSON.stringify(await readResearchEvalMemoryFacts(pool, input))}\n`);
  } catch {
    process.stderr.write("RESEARCH_EVAL_MEMORY_ORACLE_FAILED\n");
    process.exitCode = 2;
  } finally {
    await pool?.end().catch(() => { process.stderr.write("RESEARCH_EVAL_MEMORY_ORACLE_FAILED\n"); process.exitCode = 2; });
  }
}

function startsAfter(started: ModelStep, observed: ModelStep | undefined): boolean {
  if (!observed) return false;
  if (started.message !== observed.message) return started.message > observed.message;
  if (started.step !== observed.step) return started.step > observed.step;
  return started.span !== undefined && observed.span !== undefined
    && started.span.program === observed.span.program && started.span.start > observed.span.end;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
