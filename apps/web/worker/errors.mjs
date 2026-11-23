const status = {
  INVALID_INPUT: 422,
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
