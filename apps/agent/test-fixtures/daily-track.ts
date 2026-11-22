import type { RecordedToolCall } from "./scripted-trajectory.js";

export const TRACK_ID = "track_0123456789abcdef0123";
export const ORIGIN_RUN_ID = "run_0123456789abcdef0123";
export const DAILY_TRACK_TOOL_NAMES = [
  "get_experiment",
  "lookup_catalog",
  "list_forward_tests",
  "get_forward_test",
  "start_forward_test",
  "refresh_forward_test",
  "stop_forward_test",
  "read_result",
] as const;

export function dailyTrackDetail(state = "active", advance = "succeeded", session = "2024-01-31") {
  return {
    forward_test_id: TRACK_ID,
    state,
    decision_through: session,
    result_ref: "report.forward",
    last_advance: { state: advance },
  };
}

export function dailyTrackFixtureOutput(
  call: RecordedToolCall,
  session = "2024-01-31",
): Record<string, unknown> {
  switch (call.name) {
    case "get_experiment":
      return {
        experiment_id: ORIGIN_RUN_ID,
        kind: "strategy_backtest",
        state: "succeeded",
        plan_ref: "plan.source",
        run: { initial_state: { kind: "cash", currency: "CNY", amount: "100000.00" } },
      };
    case "lookup_catalog":
      return { data_source_ref: "source.local", items: [], next_cursor: null };
    case "list_forward_tests":
      return { items: [{ forward_test_id: TRACK_ID, state: "active" }], next_cursor: null };
    case "start_forward_test":
    case "stop_forward_test":
    case "refresh_forward_test":
      return { forward_test_id: TRACK_ID, replayed: false };
    case "get_forward_test":
      return dailyTrackDetail("active", "succeeded", session);
    case "read_result":
      return {
        result_ref: call.input.result_ref,
        view: "manifest",
        owner: { kind: "forward_test", forward_test_id: TRACK_ID },
      };
    case "render_a2ui":
      return { rendered: true, a2ui_operations: [] };
    default:
      throw new Error(`Unexpected tracking tool: ${call.name}`);
  }
}
