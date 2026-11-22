export const DURABLE_TOOL_OUTCOME_FIELD = "thesistrace/agent-tool-outcome";
export const DURABLE_TOOL_FAILURE = "failed";

export function coreBusinessError(value: unknown): Record<string, unknown> | undefined {
  if (value === null || typeof value !== "object" || !("error" in value)) return undefined;
  const error = value.error;
  if (error === null || typeof error !== "object" || !("code" in error) || typeof error.code !== "string") return undefined;
  return error as Record<string, unknown>;
}
