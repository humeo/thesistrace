import { z } from "zod/v3";
import { i18n } from "../i18n";
import { formatNumber } from "../i18n/format";

export type RunError = { code: "loadError" | "runNotFound" | "runForbidden" | "trackingError" | "trackingExists" | "trackingResult" | "trackingNotCompleted" | "trackingStrategy" | "trackingProgram" | "trackingRequestConflict" }
  | { code: "trackingLimit"; limit: number };
export type CancelError = "cancelError" | "cancelBatch" | "cancelConflict" | "cancelState";
export type HttpActionError = { status: number | null };
const errorSchema = z.object({ detail: z.object({ code: z.string(), limit: z.number().int().nonnegative().safe().nullable().optional() }) });

export async function readTrackingError(response: Response): Promise<RunError> {
  if (response.status !== 409) return { code: "trackingError" };
  const result = errorSchema.safeParse(await response.json().catch(() => null));
  if (!result.success) return { code: "trackingError" };
  const detail = result.data.detail;
  switch (detail.code) {
    case "ACTIVE_DAILY_TRACK_LIMIT_REACHED": return detail.limit == null ? { code: "trackingError" } : { code: "trackingLimit", limit: detail.limit };
    case "DAILY_TRACK_ALREADY_EXISTS": return { code: "trackingExists" };
    case "TRACKING_RESULT_UNAVAILABLE": return { code: "trackingResult" };
    case "TRACKING_RUN_NOT_SUCCEEDED": return { code: "trackingNotCompleted" };
    case "TRACKING_STRATEGY_REQUIRED": return { code: "trackingStrategy" };
    case "TRACKING_PROGRAM_ENVIRONMENT_OBSOLETE": return { code: "trackingProgram" };
    case "TRACKING_REQUEST_CONFLICT": return { code: "trackingRequestConflict" };
    default: return { code: "trackingError" };
  }
}

export async function readCancelError(response: Response): Promise<CancelError> {
  if (response.status !== 409) return "cancelError";
  const result = errorSchema.safeParse(await response.json().catch(() => null));
  if (!result.success) return "cancelError";
  switch (result.data.detail.code) {
    case "BATCH_CANCELLATION_REQUIRED": return "cancelBatch";
    case "CANCEL_REQUEST_CONFLICT": return "cancelConflict";
    case "RUN_NOT_CANCELLABLE": return "cancelState";
    default: return "cancelError";
  }
}

export function formatRunError(error: RunError): string {
  return error.code === "trackingLimit" ? i18n.t("runs:trackingLimit", { limit: formatNumber(error.limit) }) : i18n.t(`runs:${error.code}`);
}

const executionFailures = {
  "InsufficientCalculationWarmup": "failures.InsufficientCalculationWarmup",
  "SelectedDataInvalid": "failures.SelectedDataInvalid",
  "ResourceExhausted": "failures.ResourceExhausted",
  "InfrastructureUnavailable": "failures.InfrastructureUnavailable",
  "StrategyRuntimeUnavailable": "failures.StrategyRuntimeUnavailable",
  "CheckpointIntegrityFailure": "failures.CheckpointIntegrityFailure",
  "ContractMismatch": "failures.ContractMismatch",
  "CalculationFailure": "failures.CalculationFailure",
  "PermanentExecutionFailure": "failures.PermanentExecutionFailure",
  "WorkerLost": "failures.WorkerLost",
  "UserCancelled": "failures.UserCancelled"
} as const;

export function formatExecutionFailure(reason: string): string {
  if (Object.hasOwn(executionFailures, reason)) return i18n.t(`runs:${executionFailures[reason as keyof typeof executionFailures]}`);
  // Only host-owned protocol codes select a specific cause. Guest exception
  // names and English messages are displayed as detail, never classified.
  let detail = reason;
  let key: "pythonTimeout" | "pythonBootstrapTimeout" | "pythonFailure" = "pythonFailure";
  for (const [code, translation] of [
    ["PYTHON_EXECUTION_TIMEOUT", "pythonTimeout"],
    ["PYTHON_BOOTSTRAP_TIMEOUT", "pythonBootstrapTimeout"],
  ] as const) {
    if (reason.startsWith(`${code}: `)) {
      key = translation;
      detail = reason.slice(code.length + 2);
      break;
    }
  }
  // Validate the existing bounded public program envelope before displaying it.
  const program = reason.length <= 512
    ? /^program ([a-f0-9]{12})(?: on (\d{4}-\d{2}-\d{2}))?(?:, line ([1-9]\d*))?: (\S[\s\S]*)$/.exec(detail)
    : null;
  if (program) {
    const [, id, session, line, cause] = program;
    return i18n.t(`runs:${key}`, { detail: i18n.t("runs:programDetail", {
      program: id, session: session ? i18n.t("runs:programSession", { session }) : "",
      line: line ? i18n.t("runs:programLine", { line }) : "", cause,
    }) });
  }
  return i18n.t("runs:executionFailure");
}

export type OrganizationError = HttpActionError | { code: "folderMissing" };
export async function readOrganizationError(response: Response): Promise<OrganizationError> {
  const result = errorSchema.safeParse(await response.json().catch(() => null));
  return response.status === 409 && result.success && result.data.detail.code === "FOLDER_NOT_FOUND"
    ? { code: "folderMissing" } : { status: response.status };
}

export type BatchCancelError = "cancelError" | "cancelConflict" | "cancelRequestConflict";
export async function readBatchCancelError(response: Response): Promise<BatchCancelError> {
  if (response.status !== 409) return "cancelError";
  const result = errorSchema.safeParse(await response.json().catch(() => null));
  if (!result.success) return "cancelError";
  switch (result.data.detail.code) {
    case "BATCH_NOT_CANCELLABLE": return "cancelConflict";
    case "BATCH_CANCEL_REQUEST_CONFLICT": return "cancelRequestConflict";
    default: return "cancelError";
  }
}
