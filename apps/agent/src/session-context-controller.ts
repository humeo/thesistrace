import { invalidRecoveryMessageIds, mayRecoverModelStep, recoveryImprovesBudget } from "./model-step-recovery.js";
import { CODE_MODE_TOOL_NAME } from "./code-mode-activity.js";
import { readCodeModeReadThrough } from "./code-mode-read-through.js";
import { sessionControlMessageId } from "./session-control-message.js";
import type { LanguageModelV3CallOptions } from "@ai-sdk/provider";
import { MessageList, type MastraDBMessage } from "@mastra/core/agent";
import { noopLogger } from "@mastra/core/logger";
import { ModelRequestFailure } from "./guarded-language-model.js";
import { modelRequestBudget, ModelInputTokenCounter } from "./model-context.js";
import { ContextCandidateError, generateSessionContext } from "./session-context-generation.js";
import { restoreContextTail, selectContextHistory } from "./session-context-selection.js";
import { freezeContextSource, type SessionContextSnapshot } from "./session-context-state.js";
import type { ResearchSessionRepository } from "./session-repository.js";
import { AgentRunFailure, providerFailureCode } from "./run-failure.js";
import { modelFacingResearchMessages, modelFacingResearchRequest } from "./research-a2ui-model-output.js";

type GenerationOptions = Parameters<typeof generateSessionContext>[0];
type Repository = Pick<ResearchSessionRepository, "contextInput" | "rawContextMessages" | "beginContextCycle" | "commitContextCycle" | "releaseContextCycle">;
type ControllerOptions = Omit<GenerationOptions, "removed" | "sourceParts" | "turnPrefixMessageIds" | "currentRequest" | "requiredReferences" | "previous"> & Readonly<{
  repository: Repository; threadId: string; researcherId: string; runId: string;
}>;

/** Owns the publish boundary. The caller supplies the final provider-shaped request. */
export class SessionContextController {
  private lastSourceRequest: LanguageModelV3CallOptions | undefined;
  private latestStatistics: SessionContextSnapshot["statistics"] | undefined;
  get compactionStatistics() { return this.latestStatistics; }
  private readonly counter = new ModelInputTokenCounter();
  constructor(private readonly options: ControllerOptions,
    private readonly generate = generateSessionContext) {}

  async prepare(request: LanguageModelV3CallOptions, currentRequestId?: string): Promise<LanguageModelV3CallOptions> {
    const prepared = await this.prepareSafely(request, currentRequestId);
    this.lastSourceRequest = request;
    return prepared;
  }

  async recover(failure: ModelRequestFailure, currentRequestId?: string) {
    if (!this.lastSourceRequest || !mayRecoverModelStep(this.options.selection.compactionEnabled, failure.code, failure.budget)) throw failure;
    const request = await this.prepareSafely(this.lastSourceRequest, currentRequestId, failure);
    return { request, budget: modelRequestBudget(request, this.options.selection.model, this.counter) };
  }

  private async prepareSafely(request: LanguageModelV3CallOptions, currentRequestId?: string, recovery?: ModelRequestFailure): Promise<LanguageModelV3CallOptions> {
    try {
      return await this.prepareContext(request, currentRequestId, recovery);
    } catch (error) {
      this.options.abortSignal.throwIfAborted();
      if (error instanceof AgentRunFailure) throw error;
      const code = providerFailureCode(error);
      if (code !== "INTERNAL_FAILURE") throw new AgentRunFailure(code);
      throw new ContextCandidateError();
    }
  }

  private async prepareContext(request: LanguageModelV3CallOptions, currentRequestId?: string, recovery?: ModelRequestFailure): Promise<LanguageModelV3CallOptions> {
    const { repository, threadId, researcherId, runId, selection, abortSignal } = this.options;
    abortSignal.throwIfAborted();
    const { checkpoint, messages: raw, recoveries } = await repository.contextInput(threadId, researcherId);
    const excluded = invalidRecoveryMessageIds(recoveries);
    let effective = checkpoint || excluded.length ? await this.withContext(request, raw, checkpoint?.snapshot, excluded) : modelFacingResearchRequest(request);
    const before = modelRequestBudget(effective, selection.model, this.counter);
    const threshold = Math.floor(selection.model.contextWindow * 0.9);
    if (!recovery && (!selection.compactionEnabled || (before.inputTokens < threshold && before.outputTokens > 0))) {
      if (before.outputTokens <= 0) throw new ModelRequestFailure("CONTEXT_TOO_LARGE", before);
      return effective;
    }
    const started = performance.now();
    const cycle = await repository.beginContextCycle(threadId, researcherId, runId);
    try {
      if ((cycle.checkpoint?.revision ?? 0) !== (checkpoint?.revision ?? 0)
        || JSON.stringify(cycle.sourceWatermark) !== JSON.stringify(freezeContextSource(raw))) {
        throw new ContextCandidateError();
      }
      const selected = selectContextHistory(raw, { recentTokens: Math.min(20_000, Math.floor(threshold / 2)), currentRequestId,
        fixedMessageIds: [sessionControlMessageId(runId)], excludedMessageIds: excluded, previous: checkpoint?.snapshot }, this.counter);
      if (!selected.removed.length) throw new ModelRequestFailure("CONTEXT_TOO_LARGE", before);
      const requestPosition = raw.findIndex((message) => message.id === currentRequestId);
      const turnPrefixMessageIds = requestPosition < 0 ? [] : raw.slice(requestPosition + 1).map((message) => message.id);
      const evidence = modelFacingResearchMessages(selected.removed);
      const generated = await this.generate({ ...this.options, removed: evidence,
        sourceParts: selected.removedParts,
        turnPrefixMessageIds,
        previous: checkpoint ? { memory: checkpoint.snapshot.memory, summary: checkpoint.snapshot.summary } : undefined,
        currentRequest: raw.find((message) => message.id === currentRequestId),
        requiredReferences: continuationReferences(evidence) });
      abortSignal.throwIfAborted();
      const date = new Date().toISOString().slice(0, 10);
      const snapshot: SessionContextSnapshot = {
        memory: generated.memory, summary: generated.summary,
        renderedMemory: generated.memory ? `Session memory (recorded ${date})\n${generated.memory}` : "",
        renderedSummary: `Session handoff (recorded ${date})\n${generated.summary}`,
        retainedParts: selected.retainedParts, sourceWatermark: [...cycle.sourceWatermark],
        statistics: { inputTokensBefore: before.inputTokens, inputTokensAfter: 0, outputTokensAfter: 1,
          elapsedMs: 0, auxiliaryInputTokens: generated.auxiliaryInputTokens, auxiliaryOutputTokens: generated.auxiliaryOutputTokens },
      };
      // Include data appended while the auxiliary models were working.
      const latest = await repository.rawContextMessages(threadId, researcherId);
      effective = await this.withContext(request, latest, snapshot, excluded);
      const after = modelRequestBudget(effective, selection.model, this.counter);
      if (after.inputTokens >= threshold || after.outputTokens <= 0) throw new ContextCandidateError();
      if (recovery && !recoveryImprovesBudget(recovery.code, recovery.budget, after)) throw new ModelRequestFailure("CONTEXT_TOO_LARGE", after);
      snapshot.statistics.inputTokensAfter = after.inputTokens;
      snapshot.statistics.outputTokensAfter = after.outputTokens;
      snapshot.statistics.elapsedMs = performance.now() - started;
      abortSignal.throwIfAborted();
      await repository.commitContextCycle(cycle, snapshot, abortSignal);
      this.latestStatistics = { ...snapshot.statistics };
      return effective;
    } finally {
      await repository.releaseContextCycle(cycle);
    }
  }

  private async withContext(request: LanguageModelV3CallOptions, raw: readonly MastraDBMessage[], snapshot: SessionContextSnapshot | undefined, excluded: readonly string[]): Promise<LanguageModelV3CallOptions> {
    const list = new MessageList({ threadId: this.options.threadId, resourceId: this.options.researcherId, logger: noopLogger });
    list.add(modelFacingResearchMessages(snapshot ? restoreContextTail(raw, snapshot, excluded) : raw.filter((message) => !excluded.includes(message.id))), "memory");
    const tail = await list.get.all.aiV6.llmPrompt();
    const prefix = request.prompt.filter((message) => message.role === "system");
    if (snapshot?.renderedMemory) prefix.push({ role: "system", content: snapshot.renderedMemory });
    if (snapshot) prefix.push({ role: "system", content: snapshot.renderedSummary });
    return { ...request, prompt: [...prefix, ...tail] };
  }
}

const RESOURCE_ID_OPERATIONS = new Set([
  "get_experiment", "cancel_experiment", "get_research_batch", "cancel_research_batch",
  "get_forward_test", "refresh_forward_test", "stop_forward_test",
]);

/** Exact continuation values are checked after summarization, never reconstructed. */
function continuationReferences(messages: readonly MastraDBMessage[]): string[] {
  const values = new Set<string>();
  function visit(value: unknown): void {
    if (Array.isArray(value)) { value.forEach(visit); return; }
    if (!value || typeof value !== "object") return;
    for (const [key, item] of Object.entries(value)) {
      if (/^(?:experiment_id|forward_test_id|plan_ref|signal_ref|data_ref|data_source_ref|account_ref|result_ref|evidence_ref|catalog_ref|compile_hash|expected_compile_hash|request_id|batch_id|folder_id|cursor|next_cursor|run_id)$/.test(key)
        && typeof item === "string" && item.length) values.add(item);
      else if (key === "signals" && item && typeof item === "object" && !Array.isArray(item)) {
        for (const signal of Object.values(item)) if (typeof signal === "string" && signal) values.add(signal);
      } else visit(item);
    }
  }
  function visitInput(toolName: string, args: unknown) {
    if (RESOURCE_ID_OPERATIONS.has(toolName.replace(/^thesistrace_/, "")) && args
      && typeof args === "object" && "id" in args && typeof args.id === "string" && args.id) {
      values.add(args.id);
    }
    visit(args);
  }
  for (const message of messages) for (const part of message.content.parts) {
    if (part.type !== "tool-invocation") continue;
    const { args, result, toolName } = part.toolInvocation;
    if (toolName === CODE_MODE_TOOL_NAME) {
      for (const read of readCodeModeReadThrough(args)?.calls ?? []) visitInput(read.name, read.input);
    } else visitInput(toolName, args);
    visit(result);
  }
  return [...values];
}
