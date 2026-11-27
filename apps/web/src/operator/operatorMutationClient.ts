import { OperatorPageNotFoundError } from "./operatorDirectoryClient";

export type OperatorMutationErrorCode =
  | "invalid-target"
  | "invalid-otp"
  | "invalid-proof"
  | "protected-target"
  | "rate-limited"
  | "request-invalid"
  | "unavailable";

export class OperatorMutationError extends Error {
  readonly code: OperatorMutationErrorCode;

  constructor(code: OperatorMutationErrorCode) {
    super(code);
    this.name = "OperatorMutationError";
    this.code = code;
  }
}

export async function confirmSessionRevocationProof(
  researcherId: string,
  otp: string,
  signal: AbortSignal,
): Promise<Readonly<{ expiresAt: string; proof: string }>> {
  const value = await operatorPost(
    "/api/auth/operator/proofs",
    {
      operation: "researcher.sessions.revoke",
      otp,
      researcher_id: researcherId,
    },
    signal,
  );
  if (
    !hasExactKeys(value, ["expires_at", "proof"])
    || !isIsoTimestamp(value.expires_at)
    || typeof value.proof !== "string"
    || !isOpaqueProof(value.proof)
  ) {
    throw new OperatorMutationError("unavailable");
  }
  return { expiresAt: value.expires_at, proof: value.proof };
}

export async function submitSessionRevocation(
  researcherId: string,
  proof: string,
  signal: AbortSignal,
): Promise<Readonly<{
  researcherId: string;
  revokedSessionCount: number;
}>> {
  const value = await operatorPost(
    "/api/auth/operator/researchers/sessions/revoke",
    { proof, researcher_id: researcherId },
    signal,
  );
  if (
    !hasExactKeys(value, [
      "researcher_id",
      "revoked_session_count",
      "status",
    ])
    || value.researcher_id !== researcherId
    || typeof value.revoked_session_count !== "number"
    || !Number.isSafeInteger(value.revoked_session_count)
    || value.revoked_session_count < 0
    || (value.status !== "updated" && value.status !== "no_change")
  ) {
    throw new OperatorMutationError("unavailable");
  }
  return {
    researcherId: value.researcher_id,
    revokedSessionCount: value.revoked_session_count,
  };
}

async function operatorPost(
  path: string,
  body: Readonly<Record<string, string>>,
  signal: AbortSignal,
): Promise<unknown> {
  let response: Response;
  try {
    response = await fetch(path, {
      body: JSON.stringify(body),
      credentials: "same-origin",
      headers: { "content-type": "application/json" },
      method: "POST",
      signal,
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw new OperatorMutationError("unavailable");
  }
  if (response.status === 404) throw new OperatorPageNotFoundError();
  if (!response.ok) {
    throw new OperatorMutationError(await responseErrorCode(response));
  }
  try {
    return await response.json();
  } catch {
    throw new OperatorMutationError("unavailable");
  }
}

async function responseErrorCode(
  response: Response,
): Promise<OperatorMutationErrorCode> {
  let code: unknown;
  try {
    const value: unknown = await response.json();
    code = isRecord(value) ? value.code : undefined;
  } catch {
    return "unavailable";
  }
  if (code === "OPERATOR_CODE_INVALID") return "invalid-otp";
  if (code === "OPERATOR_PROOF_INVALID") return "invalid-proof";
  if (code === "OPERATOR_SESSION_TARGET_PROTECTED") return "protected-target";
  if (code === "OPERATOR_SESSION_TARGET_INVALID") return "invalid-target";
  if (code === "OPERATOR_REQUEST_INVALID") return "request-invalid";
  if (code === "AUTH_RATE_LIMITED") return "rate-limited";
  return "unavailable";
}

function hasExactKeys(
  value: unknown,
  keys: readonly string[],
): value is Record<string, unknown> {
  return isRecord(value)
    && Object.keys(value).sort().join(",") === [...keys].sort().join(",");
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isIsoTimestamp(value: unknown): value is string {
  if (typeof value !== "string") return false;
  const parsed = new Date(value);
  return Number.isFinite(parsed.getTime())
    && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$/.test(value);
}

function isOpaqueProof(value: string): boolean {
  return /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\.[A-Za-z0-9_-]{43}$/i
    .test(value);
}
