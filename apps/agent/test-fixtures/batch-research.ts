import type { RecordedToolCall } from "./scripted-trajectory.js";

export const BATCH_ID = "batch_0123456789abcdef0123";
export const CHILD_IDS = ["run_0123456789abcdef0123", "run_abcdef0123456789abcd"] as const;
export const BATCH_TOOL_NAMES = [
  "lookup_catalog",
  "submit_research_batch",
  "list_research_batches",
  "get_research_batch",
  "read_result",
] as const;
export type BatchFixtureMode = "factor_evaluation" | "strategy_sweep";

export function catalogPage() {
  return {
    catalog_ref: "catalog.local",
    data_ref: "snapshot.local",
    data_source_ref: "source.local",
    items: [
      {
        id: "close",
        kind: "field",
        detail: { coverage: { available_from: "2024-01-02", published_through: "2024-01-31" } },
      },
      ...["abs", "pct_change", "rank"].map((id) => ({ id, kind: "operator" })),
    ],
    next_cursor: null,
  };
}

export function batchFixtureOutput(mode: BatchFixtureMode, call: RecordedToolCall): Record<string, unknown> {
  switch (call.name) {
    case "lookup_catalog":
      return catalogPage();
    case "submit_research_batch":
      return { batch_id: BATCH_ID, state: "queued", replayed: false };
    case "list_research_batches":
      return { items: [{ batch_id: BATCH_ID, batch_kind: mode, state: "succeeded" }], next_cursor: null };
    case "get_research_batch":
      return batchDetail(mode);
    case "read_result": {
      const value = call.input.result_ref === "result.first" ? 0.12 : -0.12;
      const values =
        call.input.table === "portfolio_daily_account"
          ? { session: "2024-01-03" }
          : { metric_id: mode === "factor_evaluation" ? "mean_daily_rank_ic" : "total_return", value };
      return {
        result_ref: call.input.result_ref,
        table: call.input.table,
        rows: [{ values }],
        next_cursor: null,
        private_provenance: "private-batch-core-provenance",
      };
    }
    case "render_a2ui":
      return { rendered: true, a2ui_operations: [] };
    default:
      throw new Error(`Unexpected batch tool: ${call.name}`);
  }
}

export function batchDetail(mode: BatchFixtureMode, state = "succeeded") {
  const keys =
    mode === "factor_evaluation" ? ["positive-price-rank", "negative-price-rank"] : ["focused", "broad"];
  return {
    batch_id: BATCH_ID,
    batch_kind: mode,
    state,
    items: CHILD_IDS.map((experiment_id, i) => ({
      experiment_id,
      item_key: keys[i],
      state,
      result_ref: state === "succeeded" ? ["result.first", "result.second"][i] : null,
    })),
  };
}
