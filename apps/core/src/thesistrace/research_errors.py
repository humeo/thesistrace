"""Public errors shared by the research use cases and their transports."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

type ErrorCode = Literal[
    "INVALID_INPUT", "INVALID_PLAN", "REF_KIND_MISMATCH", "DATA_REF_UNAVAILABLE",
    "NOT_FOUND", "FORBIDDEN", "IDEMPOTENCY_CONFLICT", "COMPILE_HASH_MISMATCH", "STATE_CONFLICT",
    "CURSOR_EXPIRED", "ROW_TOO_LARGE", "QUOTA_EXCEEDED", "TEMPORARILY_UNAVAILABLE",
    "EXECUTION_FAILED", "SELECTION_REQUIRED", "INPUT_NOT_READY",
]
JsonPointer = Annotated[str, Field(max_length=1024, pattern=r"^(?:/(?:[^~/]|~[01])*)*$")]


ResourceId = Annotated[
    str, Field(strict=True, min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._~-]*$")
]


class Span(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    start: int = Field(ge=0)
    end: int = Field(ge=0)


class RequiredSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    max_active: int = Field(ge=1)
    eligible_ids: list[ResourceId] = Field(min_length=1, max_length=50)


class MissingInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    session: date
    catalog_id: str = Field(min_length=1, max_length=200)


def json_pointer(parts: tuple[str | int, ...] | list[str | int]) -> str:
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in parts)


class Issue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    code: str = Field(min_length=1, max_length=200)
    path: JsonPointer
    span: Span | None = Field(default=None, exclude_if=lambda v: v is None)
    item_key: ResourceId | None = Field(default=None, exclude_if=lambda v: v is None)
    message: str = Field(min_length=1, max_length=2048)


class BusinessError(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    code: ErrorCode
    message: str = Field(min_length=1, max_length=2048)
    retryable: bool
    path: JsonPointer | None = Field(default=None, exclude_if=lambda value: value is None)
    issues: list[Issue] = Field(default_factory=list, max_length=100, exclude_if=lambda v: not v)
    retry_after_ms: int | None = Field(default=None, gt=0, exclude_if=lambda value: value is None)
    trace_id: ResourceId | None = Field(default=None, exclude_if=lambda value: value is None)
    selection: RequiredSelection | None = Field(default=None, exclude_if=lambda v: v is None)
    missing_input: MissingInput | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def validate_details(self) -> Self:
        if (self.code == "SELECTION_REQUIRED") != (self.selection is not None):
            raise ValueError("Only SELECTION_REQUIRED must supply a selection")
        if (self.code == "INPUT_NOT_READY") != (self.missing_input is not None):
            raise ValueError("Only INPUT_NOT_READY must identify missing input")
        return self


class ErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    error: BusinessError

    @classmethod
    def from_code(
        cls, code: ErrorCode, message: str, *, path: str | None = None,
        issues: list[Issue] | None = None, retry_after_ms: int | None = None,
        trace_id: str | None = None, missing_input: MissingInput | None = None,
    ) -> Self:
        return cls(error=BusinessError(
            code=code, message=message, retryable=code == "TEMPORARILY_UNAVAILABLE",
            path=path, issues=issues or [], retry_after_ms=retry_after_ms,
            trace_id=trace_id, missing_input=missing_input,
        ))


class ResearchOperationError(ValueError):
    """An expected refusal of a research operation, with public diagnostic facts."""

    def __init__(self, code: ErrorCode, message: str, *, path: str | None = None,
                 issues: list[Issue] | None = None, missing_input: MissingInput | None = None):
        super().__init__(message)
        self.response = ErrorResponse.from_code(
            code, message, path=path, issues=issues, missing_input=missing_input,
            retry_after_ms=2000 if code == "TEMPORARILY_UNAVAILABLE" else None,
        )
