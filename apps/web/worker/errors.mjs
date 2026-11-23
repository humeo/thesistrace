const status = {
  INVALID_INPUT: 422,
  INVALID_PLAN: 422,
  ROW_TOO_LARGE: 413,
  CURSOR_EXPIRED: 410,
  DATA_REF_UNAVAILABLE: 409,
  IDEMPOTENCY_CONFLICT: 409,
  COMPILE_HASH_MISMATCH: 409,
  QUOTA_EXCEEDED: 429,
  SELECTION_REQUIRED: 409,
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

export function requireScopes(actor,requirements){
  for(const requirement of requirements){
    const alternatives=Array.isArray(requirement)?requirement:[requirement];
    if(!actor.owner && !alternatives.some(scope=>actor.scopes.has(scope)))
      throw new ResearchError("FORBIDDEN","Operation requires "+alternatives.join(" or "));
  }
}
