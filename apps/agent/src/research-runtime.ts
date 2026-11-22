import type { ContextWindowSnapshot } from "@thesistrace/contracts/context-window";
import { createSessionContinuation, type SessionContinuation } from "./session-continuation.js";
import { Agent } from "@mastra/core/agent";
import { noopLogger } from "@mastra/core/logger";
import { Mastra } from "@mastra/core/mastra";
import { RequestContext } from "@mastra/core/request-context";
import { askUserTool } from "@mastra/core/tools";
import type { Memory } from "@mastra/memory";
import { PostgresStore } from "@mastra/pg";
import {
  CopilotRuntime,
  createCopilotRuntimeHandler,
} from "@copilotkit/runtime/v2";
import { MastraAgent } from "@ag-ui/mastra";

import {
  RESEARCH_A2UI_CATALOG_ID,
} from "@thesistrace/contracts/research-a2ui";

import {
  ChatRequestError,
  isChatThreadId,
  readThreadId,
  readValidatedChatRun,
  type ValidatedChatRun,
} from "./chat-request.js";
import {
  ChatControlError,
  type CommandReceipt,
  type TimelineCursor,
  type TimelinePage,
} from "./chat-control.js";
import type { AgentSettings } from "./config.js";
import { PROVIDER_MAX_RETRIES } from "./provider-retry.js";
import {
  createAgentPool,
  createAgentReadinessPool,
} from "./database.js";
import {
  DurableResearchAgentRunner,
  RESEARCHER_ID_HEADER,
} from "./durable-agent-runner.js";
import {
  RegisteredModelRuntime,
  type ResolvedModelSelection,
} from "./model-runtime.js";
import { createResearchMemory } from "./research-memory.js";
import {
  createMcpRunFactory,
  type DiscoveredMcpTools,
  type McpRunFactory,
} from "./mcp-run.js";
import { ResearchMastraAgent } from "./research-mastra-agent.js";
import { MastraTurnControl } from "./mastra-turn-control.js";
import {
  RESEARCH_A2UI_TOOL_NAME,
  researchA2UITool,
} from "./research-a2ui-tool.js";
import { createAgentReadiness } from "./readiness.js";
import {
  ResearchSessionRepository,
  ChatRunConflictError,
  SessionActiveRunError,
  SessionNotFoundError,
  type RenamedSession,
  type SessionPage,
} from "./session-repository.js";
import type { SessionCursor } from "./session-management.js";
import { SessionTitleGenerator } from "./session-title.js";
import type { VerifiedResearcher } from "./session-verifier.js";
import { verifyAgentSchema } from "./schema-contract.js";
import { RunUsageCapture } from "./usage-capture.js";
import { ModelBudget } from "./model-budget.js";
import { RunModelObservation } from "./guarded-language-model.js";
import { providerFailureCode } from "./run-failure.js";
import { agentTraceId, createRunTelemetry, type AgentTelemetryWriter } from "./run-telemetry.js";
import { PRIVACY_CANARIES } from "./scripted-privacy-model.js";
import { createResearchCodeModeHost, type ResearchCodeMode } from "./research-code-mode.js";
import { CODE_MODE_TOOL_NAME, type CodeModeActivity } from "./code-mode-activity.js";

const RESEARCH_AGENT_ID = "research";
const RESEARCH_AGENT_INSTRUCTIONS = `You are the QAgentis Research Agent.
Help a researcher turn an investment idea into a precise, testable Alpha research plan.
Use only the Tools supplied by the current authenticated MCP discovery. You own Tool selection, arguments, Folder choice, Formula authoring and correction, Research type, dates, universe, neutralization, Strategy parameters, polling decisions, Result-section selection, and the final response.
For lookup, filtering or top-N rankings of existing research, use list_research_runs with explicit structured conditions and ordering. Filtering and numeric ordering apply to all matching owned records before paging. For strategy rankings use research_kind=strategy_backtest and status=succeeded. If "best" has no stated metric, explain that you are initially ranking by Sharpe and show excess return, drawdown, dates and Universe; do not invent additional thresholds or composite scores. Percentages use fractions (20% = 0.20); lower drawdown uses ascending. Missing metrics are not zero or valid ranks. Follow next_cursor with unchanged conditions if the byte-limited page contains too few valid rows; stop once enough are collected, the NULL segment is reached, or pagination ends. Do not enumerate the remaining collection for top-N. Cross-page results are live rather than a frozen snapshot. Exact research_period matches requested dates and does not recompute metrics over an arbitrary window. Explain differing periods/Universe; inspect selected details only when needed to assess costs or data provenance. Empty matches are valid; never create research to fill a lookup. DailyTrack performance is distinct from historical backtests.
Before creating or editing research, read get_research_context for current readiness, constraints and the authoring guide. Use get_authoring_reference for the relevant workflow, formula syntax, Python SDK symbols and executable examples; omit symbol to discover the topic index. Use lookup_catalog with kinds=["field"] or ["operator"] and q to discover entries, then request their ids for definitions and snapshot coverage. Formula identifiers and Python data.history field IDs are different; use the catalog's published values. Do not invent operators, SDK methods or object properties from general Python knowledge. These same public references are available to external MCP clients.
Diagnose new or edited complete configurations with diagnose_research_spec and correct its field paths and source locations before submission. A successful diagnostic creates no Run or reservation and cannot prove all Python runtime branches work. Unknown reference symbols return found=false; select a documented symbol from the returned index.
Use reliable platform defaults when the investment intent is clear. Ask a focused follow-up only when missing intent would materially change the Research; do not turn clear requests into a parameter wizard.
Treat Formula diagnostics and admission rejection as structured correctable results. Preserve stable authentication, authorization, lifecycle, transient, and internal Tool error meanings. Retry a transient Tool call only when appropriate, after its error.retry_after_ms delay in milliseconds, with the exact same arguments.
For every effectful Tool call, derive a caller-stable request_id from the current Agent Run identity plus an operation and revision. Reuse that exact request_id and command after an uncertain response; allocate a new revision only when a structured rejection requires a changed command.
State assumptions and distinguish proposals from persisted Research facts. Never claim that a ResearchRun or Result exists unless an authoritative Tool result confirms it. Once Research is admitted, remember that the Core Worker continues independently if this Agent Run ends.
For research sharing the same start/end dates and universe, consider a supported Batch: factor_evaluation shares Data, Universe and Labels across multiple Formula Alphas with shared evaluation settings; strategy_sweep shares one Formula Alpha across multiple Strategy configurations; independent_strategies accepts an explicit list of complete strategies, including different Formulae, Python programs, Framework/Direct modes and per-item neutralization. Independent Strategy Batches share bounded input windows and compatible Formula computation, while keeping programs, accounts and Results independent. For multiple Alphas with several configurations each, submit the existing single-Alpha sweep separately per Alpha; never request automatic Cartesian-product expansion. Equal dates alone do not guarantee a speedup, and separate Batches do not share a guaranteed cache. Follow the public authoring guide's execution recommendations. Prefer Formulae and builtin rules when they express the requested logic; use Python when requested or needed for custom logic. For Python numerical work, use compute with multi-date NumPy arrays and reuse history windows; reserve decide for actual-account decisions. Do not rewrite Formulae as Python merely to fit a Batch. For a Batch, use explicit ordered item keys and keep those keys and the request_id unchanged when replaying the same admission. Follow the current Tool schema, including Core-owned Research organization; do not invent a Folder argument. A Batch coordinates ordinary Child ResearchRuns, never owns a synthetic aggregate Result. Read each required Child Result section, follow opaque pagination cursors without changing its query, and explain partial failures without inventing missing metrics. Use render_a2ui with view research_runs and ordered child runIds to show authoritative results. Explain the research objective and any Batch identity in ordinary text. Poll only within the current Agent Run bounds; Core continues independently. Never create a background watcher or claim Chat deletion cancels Research.
For DailyTrack, verify a succeeded Strategy Backtest Origin and reuse an existing Track for that Origin. Follow discovered Tool descriptions and current action eligibility; Refresh is for active, lagging, idle Tracks and Retry is for blocked Tracks. DailyTrack Refresh means an explicit command that queues a Tracking Advance: do not claim to execute it unless current Discovery provides that command. Reloading the current view uses only lifecycle and Result reads and must not be described as submitting DailyTrack Refresh. The existing Tracking Worker is independent. Preserve request_id and arguments on uncertain Start, Refresh, or Retry responses. Read bounded Observation pages without claiming that a partial page contains the latest Observation. Distinguish the changing current Track view from its fixed Origin and from immutable Research Results; do not expose checkpoint, lease, or storage internals. Use render_a2ui with view daily_track and trackId; the authenticated client reads current state. Agent completion, disconnect, failure, and Chat deletion never stop a Track.
Use render_a2ui for only three business views: research_runs with ordered distinct runIds, alpha_proposal with proposal fields for an unsubmitted idea, or daily_track with trackId. Obtain persisted resource IDs from authoritative Tool results. The authenticated client reads status, formulas and metrics; never supply or duplicate those facts in model-authored display fields. The application owns component structure, surface identity, layout and spacing. Write explanations, headings and ordinary tables in the normal Markdown response, alongside the view. Intermediate progress uses concise ordinary text and Tool activity, not progress-only surfaces. A proposal is Chat-owned and must never imply persistence. Follow the current tool schema; do not supply component arrays, surfaceId, layout, bindings, actions, HTML, CSS or JavaScript. Correct validation errors using their field paths and reasons.`;

export type ResearchRuntime = Readonly<{
  billingUsage:(researcher:VerifiedResearcher)=>Promise<import("./model-budget.js").ModelUsage>;
  contextWindow: (modelKey: string, threadId: string | undefined, researcher: VerifiedResearcher) => Promise<ContextWindowSnapshot>;
  close: () => Promise<void>;
  deleteSession: (threadId: string, researcher: VerifiedResearcher) => Promise<void>;
  handle: (request: Request, researcher: VerifiedResearcher) => Promise<Response>;
  commandReceipt: (
    threadId: string,
    commandId: string,
    researcher: VerifiedResearcher,
  ) => Promise<CommandReceipt>;
  preference: (
    threadId: string,
    researcher: VerifiedResearcher,
  ) => Promise<Readonly<{ model_key: string; reasoning_effort: string; selection_mode: "default" | "manual" }> | null>;
  renameSession: (
    threadId: string,
    researcher: VerifiedResearcher,
    title: string,
    expectedVersion: Date,
  ) => Promise<RenamedSession>;
  ready: () => Promise<boolean>;
  session: (
    threadId: string,
    researcher: VerifiedResearcher,
  ) => Promise<import("./session-repository.js").SessionSummary>;
  sessions: (
    cursor: SessionCursor | undefined,
    researcher: VerifiedResearcher,
  ) => Promise<SessionPage>;
  steer: (
    threadId: string,
    researcher: VerifiedResearcher,
    input: import("./chat-control.js").SteerInput,
  ) => Promise<CommandReceipt>;
  stop: (
    threadId: string,
    researcher: VerifiedResearcher,
    input: import("./chat-control.js").StopInput,
  ) => Promise<CommandReceipt>;
  timeline: (
    threadId: string,
    researcher: VerifiedResearcher,
    before: TimelineCursor | undefined,
    limit: number,
  ) => Promise<TimelinePage>;
}>;
export type ResearchRuntimeDependencies = Readonly<{
  mcpRunFactory?: McpRunFactory;
  readinessFetch?: typeof globalThis.fetch;
  quotaPolicyFetch?: typeof globalThis.fetch;
  telemetry?: AgentTelemetryWriter;
}>;

export async function createResearchRuntime(
  settings: AgentSettings,
  dependencies: ResearchRuntimeDependencies = {},
): Promise<ResearchRuntime> {
  const codeModeHost = createResearchCodeModeHost();
  const pool = createAgentPool(settings.databaseUrl);
  try {
    await verifyAgentSchema(pool);
  } catch (error) {
    await pool.end();
    throw error;
  }

  const repository = new ResearchSessionRepository(pool);
  try {
    await repository.failInterruptedRunsAfterHostRestart();
  } catch (error) {
    await pool.end();
    throw error;
  }
  const modelBudget = new ModelBudget(pool,settings.authInternalOrigin,dependencies.quotaPolicyFetch,settings.modelSettlementPath);
  try {await modelBudget.recoverInterrupted();}
  catch(error) {await modelBudget.close();await pool.end();throw error;}
  const settlementTimer=setInterval(()=>{void modelBudget.reconcile().catch(()=>{
    process.stderr.write(JSON.stringify({event:"model_settlement_deferred",code:"DATABASE_WRITE_UNAVAILABLE"})+"\n");
  });},5_000);
  settlementTimer.unref();
  const titleGenerator = new SessionTitleGenerator(repository);
  const readinessPool = createAgentReadinessPool(settings.databaseUrl);
  const readiness = createAgentReadiness(settings, readinessPool, {
    fetch: dependencies.readinessFetch,
  });
  const modelRuntime = new RegisteredModelRuntime(settings.modelRegistry, settings.providerCallTimeoutSeconds * 1_000);
  const mcpRunFactory = dependencies.mcpRunFactory ?? createMcpRunFactory(settings);
  const storage = new PostgresStore({
    disableInit: true,
    id: "thesistrace-agent-memory",
    pool,
    schemaName: "agent",
  });
  const memories = new Map<string, Memory>();
  const continuation = createSessionContinuation({ repository, storage, mastra: () => mastra, selection: selectionFrom });
  const agent = new Agent({
    defaultOptions: ({ requestContext }) => {
      const observation = requestContext.get<string, RunModelObservation | undefined>("modelObservation");
      return {
        abortSignal: requestContext.get<string, AbortSignal | undefined>("agentAbortSignal"),
        // Override framework defaults without imposing a model-call count limit.
        maxSteps: Number.POSITIVE_INFINITY,
        // The Provider boundary reduces this configured allowance to fit the actual input.
        modelSettings: { maxOutputTokens: selectionFrom(requestContext).model.maxOutputTokens,
          timeout: { stepMs: selectionFrom(requestContext).providerCallTimeoutMs } },
        // One context repair and the bounded retries of a transient model call.
        maxProcessorRetries: PROVIDER_MAX_RETRIES + 1,
        onError: ({ error }: { error: unknown }) => { observation?.fail(providerFailureCode(error)); },
        providerOptions: selectionFrom(requestContext).providerOptions,
        // Completed tool steps must be durable while a later MCP call is still
        // running so their validated surfaces can reference persisted messages.
        savePerStep: true,
        // A transport/protocol failure is converted into one safe Tool result so
        // AG-UI can close that exact invocation. Stop before another provider
        // step; ResearchMastraAgent will persist the failed product Run.
        stopWhen: () => mcpRunFrom(requestContext)?.hasFatalToolFailure() === true
          || codeModeFrom(requestContext, codeModeHost)?.hasFatalToolFailure() === true,
      };
    },
    id: RESEARCH_AGENT_ID,
    instructions: ({ requestContext }) => researchAgentInstructions(requestContext, codeModeHost),
    maxRetries: 0,
    memory: ({ requestContext }) => {
      const selection = selectionFrom(requestContext);
      const key = `${selection.model.key}:${selection.effort}`;
      let memory = memories.get(key);
      if (memory === undefined) {
        memory = createResearchMemory(storage);
        memories.set(key, memory);
      }
      return memory;
    },
    ...continuation.agentOptions,
    name: "QAgentis Research Agent",
    tools: ({ requestContext }) => researchToolsFrom(requestContext, codeModeHost),
  });
  const mastra = new Mastra({
    agents: { [RESEARCH_AGENT_ID]: agent },
    // Framework validation and provider logs can contain complete Tool input,
    // conversation content, and credentials. Do not maintain a message-name
    // denylist: durable product Run metadata is the safe diagnostic boundary.
    logger: noopLogger,
    recovery: { durableAgents: "off" },
    storage,
  });
  const runner = new DurableResearchAgentRunner(repository);
  const pendingBridges = new Set<Promise<void>>();
  const runtime = new CopilotRuntime({
    a2ui: {
      agents: [RESEARCH_AGENT_ID],
      a2uiToolNames: [RESEARCH_A2UI_TOOL_NAME],
      defaultCatalogId: RESEARCH_A2UI_CATALOG_ID,
      injectA2UITool: false,
      recovery: {
        debugExposure: "hidden",
        maxAttempts: 2,
        showProgressTokens: false,
      },
    },
    agents: async ({ request }) => {
      const researcherId = request.headers.get(RESEARCHER_ID_HEADER);
      if (researcherId === null) throw new SessionNotFoundError();

      const isRun = new URL(request.url).pathname.endsWith(
        `/agent/${RESEARCH_AGENT_ID}/run`,
      );
      const validated = isRun
        ? await readValidatedChatRun(request, settings.modelRegistry)
        : undefined;
      const resumedExecution = validated?.command === "answer"
        ? await repository.runExecution(
            validated,
            researcherId,
          )
        : undefined;
      const usageCapture = validated === undefined
        ? undefined
        : new RunUsageCapture(resumedExecution?.usage);
      const modelObservation = usageCapture === undefined
        ? undefined
        : new RunModelObservation(usageCapture, {
            generatedBytes: resumedExecution?.generatedBytes,
            steps: resumedExecution?.stepCount,
          });
      const selection = validated === undefined
        ? modelRuntime.resolve(
            settings.modelRegistry.defaultModelKey,
            settings.modelRegistry.models.find(
              (candidate) => candidate.key === settings.modelRegistry.defaultModelKey,
            )?.defaultReasoningEffort ?? "medium",
          )
        : modelRuntime.resolve(
            validated.command === "answer"
              ? resumedExecution?.selection.modelKey ?? ""
              : validated.modelKey,
            validated.command === "answer"
              ? resumedExecution?.selection.reasoningEffort ?? "medium"
              : validated.reasoningEffort,
            modelObservation,
            { budget: modelBudget, researcherId,runId:validated.input.runId },
          );
      if (
        resumedExecution !== undefined
        && selection.model.providerModelId !== resumedExecution.selection.providerModelId
      ) {
        throw new Error("RESUMED_MODEL_CAPABILITY_CHANGED");
      }
      const titleSelection = validated?.command !== "prompt"
        ? undefined
        : modelRuntime.resolve(validated.modelKey, validated.reasoningEffort, undefined, { budget: modelBudget, researcherId,runId:validated.input.runId });
      const requestContext = createRequestContext(selection);
      requestContext.set("modelObservation", modelObservation);

      if (validated === undefined) {
        return {
          [RESEARCH_AGENT_ID]: new MastraAgent({
            agent,
            agentId: RESEARCH_AGENT_ID,
            a2ui: researchA2UIBridgeConfig(),
            emitInterruptOutcome: true,
            // This controls AG-UI activity exposure, not server-side compression.
            observationalMemory: false,
            requestContext,
            resourceId: researcherId,
          }),
        };
      }
      if (usageCapture === undefined || modelObservation === undefined) {
        throw new Error("RUN_USAGE_CAPTURE_NOT_CREATED");
      }
      if (validated.command === "prompt" && titleSelection === undefined) {
        throw new Error("TITLE_MODEL_SELECTION_NOT_CREATED");
      }

      return {
        [RESEARCH_AGENT_ID]: createRunAgent({
          continuation,
          agentBuildRevision: settings.agentBuildRevision,
          mastra,
          modelObservation,
          pendingBridges,
          mcpRun: () => mcpRunFactory(
            new Headers(request.headers),
            validated.input.runId,
          ),
          providerModelId: selection.model.providerModelId,
          repository,
          requestContext,
          researcherId,
          run: validated,
          runMaxWallMs: settings.runMaxWallSeconds * 1_000,
          telemetry: dependencies.telemetry,
          traceId: agentTraceId(request.headers),
          titleGenerator,
          titleSelection,
          selection,
          usageCapture,
        }),
      };
    },
    forwardHeaders: { allow: [RESEARCHER_ID_HEADER] },
    runner,
  });
  const runtimeHandler = createCopilotRuntimeHandler({
    activateChannels: false,
    basePath: "/api/agent/copilotkit",
    hooks: {
      onError: () => safeJsonResponse("AGENT_SERVICE_UNAVAILABLE", 503),
    },
    mode: "multi-route",
    runtime,
  });
  const turnControl = new MastraTurnControl(agent, runner, repository);
  let closePromise: Promise<void> | undefined;

  return {
    close: () => closePromise ??= (async () => {
      const interruptedRuns = await runner.shutdown();
      await Promise.all(pendingBridges);
      await Promise.all(interruptedRuns.map((runId) => repository.awaitFrameworkRunSettled(runId)));
      await titleGenerator.settled();
      await Promise.all([...memories.values()].map((memory) => memory.settled()));
      await repository.failInterruptedRunsAfterHostRestart();
      clearInterval(settlementTimer);
      await modelBudget.close();
      await storage.close();
      await readinessPool.end();
      await pool.end();
    })(),
    deleteSession: async (threadId, researcher) => {
      // Ownership must be checked before observable Runner state. A foreign
      // running Session must be indistinguishable from an unknown Session.
      await assertOwnedThread(repository, threadId, researcher.researcher_id);
      await runner.mutateSessionWhenIdle(
        threadId,
        () => repository.deleteSession(threadId, researcher.researcher_id),
      );
    },
    commandReceipt: (threadId, commandId, researcher) => repository.commandReceipt(
      threadId,
      researcher.researcher_id,
      commandId,
    ),
    handle: (request, researcher) => handleAuthenticatedRuntimeRequest({
      repository,
      request,
      researcher,
      runtimeHandler,
      settings,
    }),
    billingUsage:researcher=>modelBudget.usage(researcher.researcher_id),
    contextWindow: async (modelKey, threadId, researcher) => {
      const model = settings.modelRegistry.models.find(candidate => candidate.enabled && candidate.key === modelKey);
      if (!model) throw new ChatRequestError("INVALID_MODEL", 400);
      const snapshot = threadId === undefined ? null : await repository.contextWindow(threadId, researcher.researcher_id);
      return { model_key: model.key, context_window: model.contextWindow,
        input_tokens: snapshot?.model_key === model.key ? snapshot.input_tokens : null,
        measured_at: snapshot?.model_key === model.key ? snapshot.measured_at : null };
    },
    preference: async (threadId, researcher) => {
      if (!isChatThreadId(threadId)) return null;
      const preference = await repository.threadPreference(
        threadId,
        researcher.researcher_id,
      );
      return preference === null ? null : {
        model_key: preference.modelKey,
        reasoning_effort: preference.reasoningEffort,
        selection_mode: preference.selectionMode,
      };
    },
    renameSession: (threadId, researcher, title, expectedVersion) => (
      repository.renameSession(
        threadId,
        researcher.researcher_id,
        title,
        expectedVersion,
      )
    ),
    ready: readiness,
    session: (threadId, researcher) => repository.session(
      threadId,
      researcher.researcher_id,
    ),
    sessions: (cursor, researcher) => repository.listSessions(
      researcher.researcher_id,
      cursor,
    ),
    steer: (threadId, researcher, input) => turnControl.steer(
      threadId,
      researcher.researcher_id,
      input,
    ),
    stop: (threadId, researcher, input) => turnControl.stop(
      threadId,
      researcher.researcher_id,
      input,
    ),
    timeline: (threadId, researcher, before, limit) => repository.timeline(
      threadId,
      researcher.researcher_id,
      before,
      limit,
    ),
  };
}

function createRunAgent(options: Readonly<{
  continuation: SessionContinuation;
  agentBuildRevision: string;
  mastra: Mastra;
  modelObservation: RunModelObservation;
  pendingBridges: Set<Promise<void>>;
  mcpRun: () => ReturnType<McpRunFactory>;
  providerModelId: string;
  repository: ResearchSessionRepository;
  requestContext: RequestContext;
  researcherId: string;
  run: ValidatedChatRun;
  runMaxWallMs: number;
  telemetry: AgentTelemetryWriter | undefined;
  traceId: string;
  titleGenerator: SessionTitleGenerator;
  titleSelection?: ResolvedModelSelection;
  selection: ResolvedModelSelection;
  usageCapture: RunUsageCapture;
}>): ResearchMastraAgent {
  const agent = options.mastra.getAgent(RESEARCH_AGENT_ID);
  if (agent === undefined) throw new Error("RESEARCH_AGENT_NOT_REGISTERED");
  options.continuation.initialize(options.requestContext, {
    runId: options.run.input.runId, threadId: options.run.input.threadId, researcherId: options.researcherId,
    continueIntent: options.run.command === "continue", selection: options.selection, observation: options.modelObservation,
  });
  const telemetry = createRunTelemetry({
    modelKey: options.selection.model.key,
    providerModelId: options.providerModelId,
    reasoningEffort: options.selection.effort,
    researcherId: options.researcherId,
    runId: options.run.input.runId,
    threadId: options.run.input.threadId,
    traceId: options.traceId,
  }, {
    metrics: () => ({ steps: options.modelObservation.steps, usage: options.usageCapture.value(),
      recoveryAttempts: options.modelObservation.recoveryAttempts,
      inputEstimate: options.modelObservation.inputEstimate,
      compaction: options.continuation.compactionStatistics(options.requestContext) }),
    write: options.telemetry,
  });
  options.modelObservation.onCallFinished = call => telemetry.modelCallFinished(call);
  return new ResearchMastraAgent({
    agent,
    agentId: RESEARCH_AGENT_ID,
    a2ui: researchA2UIBridgeConfig(),
    emitInterruptOutcome: true,
    // Keep private observation content inside the Host's Memory store.
    observationalMemory: false,
    requestContext: options.requestContext,
    resourceId: options.researcherId,
  }, {
    agentBuildRevision: options.agentBuildRevision,
    failure: () => options.modelObservation.terminalFailure(),
    mcpRun: options.mcpRun,
    pendingBridges: options.pendingBridges,
    providerModelId: options.providerModelId,
    repository: options.repository,
    requestContext: options.requestContext,
    researcherId: options.researcherId,
    run: options.run,
    runMaxWallMs: options.runMaxWallMs,
    metrics: () => ({
      generatedBytes: options.modelObservation.outputBytes,
      steps: options.modelObservation.steps,
    }),
    selection: {
      modelKey: options.selection.model.key,
      providerModelId: options.providerModelId,
      reasoningEffort: options.selection.effort,
    },
    telemetry,
    scheduleTitle: options.run.command === "prompt" && options.titleSelection !== undefined
      ? () => options.titleGenerator.schedule({
          languageModel: options.titleSelection!.languageModel,
          message: options.run.command === "prompt" ? options.run.userMessage.content : "",
          providerOptions: options.titleSelection!.providerOptions,
          researcherId: options.researcherId,
          threadId: options.run.input.threadId,
        })
      : undefined,
    usage: () => options.usageCapture.value(),
  });
}

function researchA2UIBridgeConfig() {
  return { injectA2UITool: false } as const;
}

async function handleAuthenticatedRuntimeRequest(options: Readonly<{
  repository: ResearchSessionRepository;
  request: Request;
  researcher: VerifiedResearcher;
  runtimeHandler: (request: Request) => Promise<Response>;
  settings: AgentSettings;
}>): Promise<Response> {
  try {
    const url = new URL(options.request.url);
    const pathname = url.pathname;
    const basePath = "/api/agent/copilotkit";
    const isRun = options.request.method === "POST"
      && pathname === `${basePath}/agent/${RESEARCH_AGENT_ID}/run`;
    const isConnect = options.request.method === "POST"
      && pathname === `${basePath}/agent/${RESEARCH_AGENT_ID}/connect`;
    const isInfo = options.request.method === "GET" && pathname === `${basePath}/info`;
    // The library also ships Stop, inspector, unscoped Thread and Memory
    // endpoints. None is a ThesisTrace Chat API or an alternate replay path.
    if (url.search !== "" || (!isRun && !isConnect && !isInfo)) {
      throw new SessionNotFoundError();
    }
    if (isRun) {
      const run = await readValidatedChatRun(options.request, options.settings.modelRegistry);
      if (run.command !== "prompt" || run.sessionMode === "existing") {
        await assertOwnedThread(options.repository, run.input.threadId, options.researcher.researcher_id);
      } else {
        await assertRunnableThread(options.repository, run.input.threadId, options.researcher.researcher_id);
      }
      // Answer has no new Turn identity on which the generic runtime can
      // report admission errors. Validate its exact suspended Turn and command
      // identity at the product boundary so stale/conflicting answers retain
      // the documented 409 contract. The durable mutation still occurs later
      // in prepareRun under the Session transaction.
      if (run.command === "answer") {
        await options.repository.runExecution(run, options.researcher.researcher_id);
      }
    } else if (isConnect) {
      const threadId = await readThreadId(options.request);
      await assertOwnedThread(
        options.repository,
        threadId,
        options.researcher.researcher_id,
      );
    }

    const headers = new Headers(options.request.headers);
    headers.set(RESEARCHER_ID_HEADER, options.researcher.researcher_id);
    const response = await options.runtimeHandler(
      new Request(options.request, { headers }),
    );
    return normalizeRuntimeResponse(response);
  } catch (error) {
    if (error instanceof ChatRequestError) {
      return safeJsonResponse(error.code, error.status);
    }
    if (error instanceof ChatControlError) {
      return safeJsonResponse(error.code, error.status);
    }
    if (error instanceof ChatRunConflictError) {
      return safeJsonResponse("CHAT_COMMAND_CONFLICT", 409);
    }
    if (error instanceof SessionActiveRunError) {
      return safeJsonResponse("CHAT_SESSION_RUN_ACTIVE", 409);
    }
    if (error instanceof SessionNotFoundError) {
      return safeJsonResponse("CHAT_SESSION_NOT_FOUND", 404);
    }
    return safeJsonResponse("AGENT_SERVICE_UNAVAILABLE", 503);
  }
}

function normalizeRuntimeResponse(response: Response): Response {
  if (response.body === null) return response;

  // CopilotKit's runtime stream can yield text chunks. A Fetch Response body
  // must yield bytes, so normalize once at the HTTP boundary before Hono or a
  // browser consumes it.
  const reader = (response.body as ReadableStream<unknown>).getReader();
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    async pull(controller) {
      try {
        const chunk = await reader.read();
        if (chunk.done) {
          controller.close();
          return;
        }
        if (typeof chunk.value === "string") {
          controller.enqueue(encoder.encode(chunk.value));
          return;
        }
        if (chunk.value instanceof Uint8Array) {
          controller.enqueue(chunk.value);
          return;
        }
        throw new Error("INVALID_RUNTIME_STREAM_CHUNK");
      } catch (error) {
        controller.error(error);
      }
    },
    async cancel(reason) {
      await reader.cancel(reason);
    },
  });
  return new Response(body, {
    headers: response.headers,
    status: response.status,
    statusText: response.statusText,
  });
}

async function assertRunnableThread(
  repository: ResearchSessionRepository,
  threadId: string,
  researcherId: string,
): Promise<void> {
  if (await repository.ownership(threadId, researcherId) === "foreign") {
    throw new SessionNotFoundError();
  }
}

async function assertOwnedThread(
  repository: ResearchSessionRepository,
  threadId: string,
  researcherId: string,
): Promise<void> {
  if (await repository.ownership(threadId, researcherId) !== "owned") {
    throw new SessionNotFoundError();
  }
}

function createRequestContext(
  selection: ResolvedModelSelection,
): RequestContext {
  const context = new RequestContext();
  context.set("selection", selection);
  context.set("mcpTools", {});
  return context;
}

function selectionFrom(context: RequestContext): ResolvedModelSelection {
  return context.get<string, ResolvedModelSelection>("selection");
}

function mcpToolsFrom(context: RequestContext): DiscoveredMcpTools {
  return context.get<string, DiscoveredMcpTools>("mcpTools");
}

function researchToolsFrom(context: RequestContext, host: ReturnType<typeof createResearchCodeModeHost>): DiscoveredMcpTools {
  const mcpTools = mcpToolsFrom(context);
  if (Object.hasOwn(mcpTools, RESEARCH_A2UI_TOOL_NAME) || Object.hasOwn(mcpTools, "ask_user") || Object.hasOwn(mcpTools, CODE_MODE_TOOL_NAME)) {
    throw new Error("MCP_TOOL_NAME_RESERVED");
  }
  return Object.fromEntries(Object.entries({ ...codeModeFrom(context, host)?.tools, ask_user: askUserTool,
    [RESEARCH_A2UI_TOOL_NAME]: researchA2UITool }).sort(([left], [right]) => left < right ? -1 : left > right ? 1 : 0));
}

function mcpRunFrom(context: RequestContext): import("./mcp-run.js").McpRun | undefined {
  return context.get<string, import("./mcp-run.js").McpRun | undefined>("mcpRun");
}

function researchAgentInstructions(context: RequestContext, host: ReturnType<typeof createResearchCodeModeHost>): string {
  const instructions = selectionFrom(context).model.providerAdapter === "scripted"
    ? `${RESEARCH_AGENT_INSTRUCTIONS}\nDeterministic privacy fixture: ${PRIVACY_CANARIES.system}.`
    : RESEARCH_AGENT_INSTRUCTIONS;
  return `${instructions}\n${codeModeFrom(context, host)?.instructions ?? ""}`;
}

function codeModeFrom(context: RequestContext, host: ReturnType<typeof createResearchCodeModeHost>): ResearchCodeMode | undefined {
  const mcpRun = mcpRunFrom(context);
  if (!mcpRun) return undefined; // Capability inspection before Run discovery has no private tool scope.
  let scope = context.get<string, ResearchCodeMode | undefined>("researchCodeMode");
  if (!scope) {
    scope = host.forRun({ mcpRun,
      signal: context.get<string, AbortSignal>("agentAbortSignal"),
      deadline: context.get<string, number>("agentRunDeadline"),
      onFatal: code => context.get<string, RunModelObservation>("modelObservation").fail(code),
      onActivity: activity => context.get<string, ((activity: CodeModeActivity) => void) | undefined>("reportCodeModeActivity")?.(activity),
    });
    context.set("researchCodeMode", scope);
    context.set("codeModeToolFailure", scope.toolFailure);
  }
  return scope;
}

function safeJsonResponse(code: string, status: number): Response {
  return new Response(JSON.stringify({ code }), {
    headers: {
      "Cache-Control": "no-store",
      "Content-Type": "application/json",
    },
    status,
  });
}
