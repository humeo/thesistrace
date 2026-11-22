"""Public errors shared by the research use cases and their transports."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field

type ErrorCode = Literal[
    "INVALID_INPUT", "INVALID_PLAN", "REF_KIND_MISMATCH", "DATA_REF_UNAVAILABLE",
    "NOT_FOUND", "FORBIDDEN", "IDEMPOTENCY_CONFLICT", "COMPILE_HASH_MISMATCH", "STATE_CONFLICT",
    "CURSOR_EXPIRED", "ROW_TOO_LARGE", "QUOTA_EXCEEDED", "TEMPORARILY_UNAVAILABLE",
    "EXECUTION_FAILED",
]
JsonPointer = Annotated[str, Field(max_length=1024, pattern=r"^(?:/(?:[^~/]|~[01])*)*$")]


def json_pointer(parts: tuple[str | int, ...] | list[str | int]) -> str:
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in parts)


class Issue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    code: str = Field(min_length=1, max_length=200)
    path: JsonPointer
    message: str = Field(min_length=1, max_length=2048)


class BusinessError(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    code: ErrorCode
    message: str = Field(min_length=1, max_length=2048)
    retryable: bool
    path: JsonPointer | None = Field(default=None, exclude_if=lambda value: value is None)
    issues: list[Issue] = Field(default_factory=list, max_length=100, exclude_if=lambda v: not v)
    retry_after_ms: int | None = Field(default=None, gt=0, exclude_if=lambda value: value is None)
    trace_id: str | None = Field(default=None, exclude_if=lambda value: value is None)


class ErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    error: BusinessError

    @classmethod
    def from_code(
        cls, code: ErrorCode, message: str, *, path: str | None = None,
        issues: list[Issue] | None = None, retry_after_ms: int | None = None,
        trace_id: str | None = None,
    ) -> Self:
        return cls(error=BusinessError(
            code=code, message=message, retryable=code == "TEMPORARILY_UNAVAILABLE",
            path=path, issues=issues or [], retry_after_ms=retry_after_ms, trace_id=trace_id,
        ))
