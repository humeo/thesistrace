const status = {
  INVALID_INPUT: 422,
  INVALID_PLAN: 422,
  OPEN_TIME_UNVERIFIABLE: 422,
  ROW_TOO_LARGE: 413,
  CURSOR_EXPIRED: 410,
  DATA_REF_UNAVAILABLE: 409,
  IDEMPOTENCY_CONFLICT: 409,
  COMPILE_HASH_MISMATCH: 409,
  QUOTA_EXCEEDED: 429,
  STATE_CONFLICT: 409,
  NOT_FOUND: 404,
  FORBIDDEN: 403,
  TEMPORARILY_UNAVAILABLE: 503,
};

export class ResearchError extends Error {
  constructor(code, message, path) {
    super(message);
    this.status = status[code];
    this.body = { error: { code, message, retryable: this.status === 503, ...(path && { path }) } };
  }
}
