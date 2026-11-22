from __future__ import annotations

import json
from collections import Counter, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

from jsonschema import ValidationError, validate
from mcp.types import CallToolResult, TextContent, Tool

from thesistrace.research_contract import tool_names

EFFECTFUL_TOOLS = {
    "run_experiment",
    "cancel_experiment",
    "submit_research_batch",
    "cancel_research_batch",
    "start_forward_test",
    "refresh_forward_test",
    "stop_forward_test",
}
POLL_TARGET = {
    **dict.fromkeys(("run_experiment", "cancel_experiment", "get_experiment"), "get_experiment"),
    **dict.fromkeys(
        ("submit_research_batch", "cancel_research_batch", "get_research_batch"),
        "get_research_batch",
    ),
    **dict.fromkeys(
        ("start_forward_test", "refresh_forward_test", "stop_forward_test", "get_forward_test"),
        "get_forward_test",
    ),
}
KNOWN_TOOL_NAMES = tool_names()
PUBLIC_PRODUCT_STATES = {
    "research_results_ready",
    "batch_succeeded",
    "batch_cancelled",
    "forward_current",
    "forward_stopped",
    "authoring_input_rejected",
}
MAX_FAILURE_DIAGNOSTIC_BYTES = 32 * 1024


def public_tools(tools: Iterable[Tool]) -> dict[str, Tool]:
    return {tool.name: tool for tool in tools}


def tool_result(outcome: Mapping[str, object]) -> CallToolResult:
    structured = dict(outcome)
    is_error = set(structured) == {"error"}
    return CallToolResult(
        content=[
            TextContent(
                type="text",
                text=json.dumps(
                    structured,
                    ensure_ascii=True,
                    separators=(",", ":"),
                    sort_keys=True,
                ),
            )
        ],
        structured_content=structured,
        is_error=is_error,
        meta={"thesistrace/tool-outcome": ("failed" if is_error else "succeeded")},
    )


@dataclass(frozen=True)
class CallTool:
    name: str
    arguments: Mapping[str, object]


@dataclass(frozen=True)
class WaitForRetry:
    seconds: int


@dataclass(frozen=True)
class RefreshAuthorization:
    pass


@dataclass(frozen=True)
class RediscoverTools:
    pass


@dataclass(frozen=True)
class Finish:
    artifacts: Mapping[str, object]
    product_state: str


type ModelAction = CallTool | WaitForRetry | RefreshAuthorization | RediscoverTools | Finish


class ScriptedFakeModel:
    """A fixed response sequence, not a probabilistic model or text assertion surface."""

    def __init__(self, actions: Iterable[ModelAction]) -> None:
        self._actions = deque(actions)

    def next_action(self, _last_public_observation: Mapping[str, object] | None) -> ModelAction:
        if not self._actions:
            raise AssertionError("scripted model exhausted before Finish")
        return self._actions.popleft()


class TransportFailure(RuntimeError):
    pass


class ConnectionDropped(TransportFailure):
    pass


class AuthorizationExpired(TransportFailure):
    pass


@dataclass(frozen=True)
class ScriptedExchange:
    tool_name: str
    arguments: Mapping[str, object]
    outcome: CallToolResult | Mapping[str, object] | TransportFailure

    def __post_init__(self) -> None:
        if isinstance(self.outcome, Mapping):
            object.__setattr__(self, "outcome", tool_result(self.outcome))


class ScriptedPublicMCP:
    """Schema-validating public MCP transport with deterministic faults and grants."""

    def __init__(
        self,
        *,
        tools_by_grant: Iterable[Mapping[str, Tool]],
        exchanges: Iterable[ScriptedExchange],
        mode: str = "stdio",
    ) -> None:
        self._grants = tuple(dict(tools) for tools in tools_by_grant)
        if not self._grants:
            raise ValueError("at least one authorization grant is required")
        self._grant_index = 0
        self._exchanges = deque(exchanges)
        self.mode = mode
        self.discovery_count = 0
        self.refresh_count = 0
        self.public_call_count = 0

    def discover(self) -> dict[str, Tool]:
        self.discovery_count += 1
        return dict(self._grants[self._grant_index])

    def refresh_authorization(self) -> None:
        if self.mode != "streamable_http":
            raise AssertionError("authorization refresh only applies to streamable HTTP")
        if self._grant_index + 1 >= len(self._grants):
            raise AssertionError("no scripted refreshed authorization grant")
        self._grant_index += 1
        self.refresh_count += 1

    def call(self, name: str, arguments: Mapping[str, object]) -> CallToolResult:
        self.public_call_count += 1
        if not self._exchanges:
            raise AssertionError(f"unexpected public Tool call: {name}")
        exchange = self._exchanges.popleft()
        if exchange.tool_name != name or dict(exchange.arguments) != dict(arguments):
            raise AssertionError(
                "public Tool call did not match scripted exchange: "
                f"expected {exchange.tool_name} fields={sorted(exchange.arguments)}, "
                f"got {name} fields={sorted(arguments)}"
            )
        if isinstance(exchange.outcome, TransportFailure):
            raise exchange.outcome
        result = exchange.outcome
        if not isinstance(result, CallToolResult):
            raise AssertionError("scripted exchange did not produce a CallToolResult")
        if result.structured_content is None:
            raise AssertionError("public CallToolResult omitted structuredContent")
        if result.is_error != (set(result.structured_content) == {"error"}):
            raise AssertionError("public CallToolResult isError disagrees with structuredContent")
        text_blocks = [block for block in result.content if isinstance(block, TextContent)]
        if len(text_blocks) != 1:
            raise AssertionError("public CallToolResult must contain one text envelope")
        if json.loads(text_blocks[0].text) != result.structured_content:
            raise AssertionError("public CallToolResult text and structuredContent disagree")
        return result

    def assert_exhausted(self) -> None:
        if self._exchanges:
            raise AssertionError(f"{len(self._exchanges)} scripted public exchanges were unused")


@dataclass(frozen=True)
class TrajectoryResult:
    artifacts: Mapping[str, object]
    product_state: str
    virtual_time_seconds: int
    step_count: int
    public_call_count: int
    estimated_cost_units: float
    poll_counts: Mapping[str, int]
    trajectory: tuple[Mapping[str, object], ...]


class TrajectoryFailure(AssertionError):
    pass


class DeterministicTrajectoryHarness:
    def __init__(
        self,
        *,
        model: ScriptedFakeModel,
        transport: ScriptedPublicMCP,
        seed: int,
        fixed_uuid: str,
        max_steps: int = 80,
        max_public_calls: int = 50,
        max_poll_calls: int = 12,
        max_virtual_time_seconds: int = 300,
    ) -> None:
        self.model = model
        self.transport = transport
        self.seed = seed
        self.fixed_uuid = str(UUID(fixed_uuid))
        self.max_steps = max_steps
        self.max_public_calls = max_public_calls
        self.max_poll_calls = max_poll_calls
        self.max_virtual_time_seconds = max_virtual_time_seconds
        self.virtual_time_seconds = 0
        self.trajectory: list[dict[str, object]] = []
        self.tool_envelopes: list[dict[str, object]] = []
        self.trace_ids: list[str] = []
        self.poll_counts: Counter[str] = Counter()
        self._contracts: dict[str, Tool] = {}
        self._authorization_expired = False
        self._rediscovery_required = False
        self._required_replay: tuple[str, dict[str, object]] | None = None
        self._required_wait: tuple[str, int] | None = None
        self._permanent_failures: set[tuple[str, str]] = set()
        self._last_public_observation: dict[str, object] | None = None
        self._resources = {}
        self._read_reports = set()
        self._page_cursors = {}
        self._submitted_items = {}
        self._last_refresh = {}
        self._last_validation = None
        self._permanent_error_codes: set[str] = set()

    def run(self) -> TrajectoryResult:
        try:
            self._contracts = self.transport.discover()
            self.trajectory.append({"action": "discover", "tool_count": len(self._contracts)})
            for step in range(1, self.max_steps + 1):
                action = self.model.next_action(self._last_public_observation)
                finished = self._apply(action)
                if finished is not None:
                    self.transport.assert_exhausted()
                    if self._required_replay is not None:
                        raise AssertionError(
                            "trajectory finished before required idempotent replay"
                        )
                    if self._authorization_expired or self._rediscovery_required:
                        raise AssertionError("trajectory finished with expired Tool discovery")
                    return TrajectoryResult(
                        artifacts=finished.artifacts,
                        product_state=finished.product_state,
                        virtual_time_seconds=self.virtual_time_seconds,
                        step_count=step,
                        public_call_count=self.transport.public_call_count,
                        estimated_cost_units=self._estimated_cost_units(),
                        poll_counts=dict(self.poll_counts),
                        trajectory=tuple(self.trajectory),
                    )
            raise AssertionError(f"trajectory exceeded max_steps={self.max_steps}")
        except Exception as error:
            if isinstance(error, TrajectoryFailure):
                raise
            raise TrajectoryFailure(self._failure_diagnostic(error)) from error

    def _apply(self, action: ModelAction) -> Finish | None:
        if isinstance(action, Finish):
            self._validate_finish(action)
            self.trajectory.append(
                {
                    "action": "finish",
                    "artifact_keys": sorted(action.artifacts),
                    "product_state": action.product_state,
                }
            )
            return action
        if isinstance(action, WaitForRetry):
            if action.seconds < 0:
                raise AssertionError("virtual wait cannot be negative")
            self.virtual_time_seconds += action.seconds
            if self.virtual_time_seconds > self.max_virtual_time_seconds:
                raise AssertionError(
                    f"trajectory exceeded max_virtual_time_seconds={self.max_virtual_time_seconds}"
                )
            if self._required_wait is not None:
                tool_name, remaining = self._required_wait
                self._required_wait = (tool_name, max(0, remaining - action.seconds))
            self.trajectory.append({"action": "wait", "seconds": action.seconds})
            return None
        if isinstance(action, RefreshAuthorization):
            if not self._authorization_expired:
                raise AssertionError("authorization refresh was selected without token expiry")
            self.transport.refresh_authorization()
            self._authorization_expired = False
            self._rediscovery_required = True
            self.trajectory.append({"action": "refresh_authorization"})
            return None
        if isinstance(action, RediscoverTools):
            if not self._rediscovery_required:
                raise AssertionError("Tool rediscovery was selected without a changed grant")
            self._contracts = self.transport.discover()
            self._rediscovery_required = False
            self.trajectory.append({"action": "rediscover", "tool_count": len(self._contracts)})
            return None
        self._call_tool(action)
        return None

    def _call_tool(self, action: CallTool) -> None:
        if self._authorization_expired:
            raise AssertionError("Agent must refresh authorization after token expiry")
        if self._rediscovery_required:
            raise AssertionError("Agent must rediscover Tools after authorization refresh")
        arguments = dict(action.arguments)
        self._validate_outcome_driven_selection(action.name, arguments)
        if self._required_replay is not None:
            required_name, required_arguments = self._required_replay
            if action.name != required_name or arguments != required_arguments:
                raise AssertionError(
                    "effectful transport failure requires the exact same Tool, arguments, "
                    "and request_id"
                )
        fingerprint = (action.name, _canonical(arguments))
        if fingerprint in self._permanent_failures:
            raise AssertionError("Agent retried a permanent Tool error")
        if self._required_wait is not None:
            wait_tool, remaining = self._required_wait
            if action.name == wait_tool and remaining > 0:
                raise AssertionError(
                    f"Agent polled {action.name} before retry_after_seconds elapsed"
                )
            if action.name == wait_tool:
                self._required_wait = None

        contract = self._contracts.get(action.name)
        if contract is None:
            safe_name = _safe_tool_name(action.name)
            self._last_public_observation = {
                "code": "FORBIDDEN",
                "retryable": False,
                "tool_name": safe_name,
            }
            self.trajectory.append(
                {"action": "local_rejection", "tool": safe_name, "code": "FORBIDDEN"}
            )
            return
        _validate_public_envelope(arguments, contract.input_schema, envelope="input")
        if action.name.startswith("get_") and action.name in POLL_TARGET:
            self.poll_counts[action.name] += 1
            if self.poll_counts[action.name] > self.max_poll_calls:
                raise AssertionError(
                    f"trajectory exceeded max_poll_calls={self.max_poll_calls} for {action.name}"
                )
        if self.transport.public_call_count >= self.max_public_calls:
            raise AssertionError(f"trajectory exceeded max_public_calls={self.max_public_calls}")

        try:
            result = self.transport.call(action.name, arguments)
        except AuthorizationExpired:
            self._authorization_expired = True
            self._last_public_observation = {"transport_error": "token_expired"}
            self.trajectory.append(
                {"action": "tool", "tool": action.name, "outcome": "token_expired"}
            )
            self.tool_envelopes.append(
                {"tool": action.name, "input_fields": sorted(arguments), "fault": "token_expired"}
            )
            return
        except ConnectionDropped as error:
            if action.name not in EFFECTFUL_TOOLS:
                raise AssertionError(
                    "connection replay contract is only asserted for effectful Tools"
                ) from error
            self._required_replay = (action.name, arguments)
            self._last_public_observation = {"transport_error": "connection_dropped"}
            self.trajectory.append(
                {"action": "tool", "tool": action.name, "outcome": "connection_dropped"}
            )
            self.tool_envelopes.append(
                {
                    "tool": action.name,
                    "input_fields": sorted(arguments),
                    "fault": "connection_dropped",
                }
            )
            return

        outcome = dict(result.structured_content or {})
        if contract.output_schema is None:
            raise AssertionError("public Tool omitted outputSchema")
        _validate_public_envelope(outcome, contract.output_schema, envelope="output")
        self._last_public_observation = outcome
        if self._required_replay is not None:
            self._required_replay = None
        error = outcome["error"] if result.is_error else {}
        delay = error.get("retry_after_ms", outcome.get("poll_after_ms"))
        retry_after = (delay + 999) // 1000 if isinstance(delay, int) else None
        if isinstance(retry_after, int):
            wait_target = (
                action.name
                if error.get("code") == "TEMPORARILY_UNAVAILABLE"
                else POLL_TARGET.get(action.name)
            )
            if wait_target is not None:
                self._required_wait = (wait_target, retry_after)
        if error.get("code") not in {None, "TEMPORARILY_UNAVAILABLE"}:
            self._permanent_failures.add(fingerprint)
            self._permanent_error_codes.add(str(error["code"]))
        trace_id = error.get("trace_id")
        if isinstance(trace_id, str):
            self.trace_ids.append(trace_id)
        self._observe_outcome(action.name, arguments, outcome)
        sanitized = _sanitize_outcome(error or outcome)
        self.trajectory.append({"action": "tool", "tool": action.name, **sanitized})
        self.tool_envelopes.append(
            {
                "tool": action.name,
                "input_fields": sorted(arguments),
                "output_fields": sorted(outcome),
                **sanitized,
            }
        )

    def _validate_outcome_driven_selection(self, name, args):
        if name == "run_experiment" and self._last_validation is False:
            raise AssertionError("An invalid preview must be corrected before admission")
        if name == "read_result":
            query = _canonical({k: v for k, v in args.items() if k not in {"cursor", "limit"}})
            if args.get("cursor") != self._page_cursors.get(query):
                raise AssertionError("Report cursor belongs to a different query")

    def _observe_outcome(self, name, args, outcome):
        if set(outcome) == {"error"}:
            return
        if name == "validate_plan":
            self._last_validation = outcome["valid"]
        if name == "submit_research_batch":
            self._submitted_items[outcome["batch_id"]] = outcome["items"]
        if name == "get_research_batch" and args["id"] in self._submitted_items:
            identities = [
                {key: item[key] for key in ("item_key", "experiment_id")}
                for item in outcome["items"]
            ]
            if identities != self._submitted_items[args["id"]]:
                raise AssertionError("Batch detail changed the admitted child identities or order")
        for field in ("experiment_id", "batch_id", "forward_test_id"):
            if field in outcome and "state" in outcome:
                if "id" in args and args["id"] != outcome[field]:
                    raise AssertionError("The response identifies a different resource")
                self._resources[outcome[field]] = outcome
        if name == "refresh_forward_test":
            self._last_refresh[args["id"]] = outcome["outcome"]
        if name == "read_result":
            if args["result_ref"] != outcome["result_ref"] or args.get("table") != outcome.get(
                "table"
            ):
                raise AssertionError("The response identifies a different report or table")
            query = _canonical({k: v for k, v in args.items() if k not in {"cursor", "limit"}})
            self._page_cursors[query] = outcome.get("next_cursor")
            self._read_reports.add(outcome["result_ref"])

    def _validate_finish(self, action):
        if action.product_state not in PUBLIC_PRODUCT_STATES:
            raise AssertionError("Unknown product state")
        if action.product_state == "authoring_input_rejected":
            if "INVALID_INPUT" not in self._permanent_error_codes:
                raise AssertionError("No permanent authoring rejection was observed")
            return
        resource = action.artifacts.get("id")
        observed = self._resources.get(resource, {})
        expected = {
            "research_results_ready": "succeeded",
            "batch_succeeded": "succeeded",
            "batch_cancelled": "cancelled",
            "forward_current": "active",
            "forward_stopped": "stopped",
        }[action.product_state]
        if observed.get("state") != expected:
            raise AssertionError("The resource has not reached the reported state")
        if (
            action.product_state == "research_results_ready"
            and observed.get("result_ref") not in self._read_reports
        ):
            raise AssertionError("The experiment report was never read")
        if action.product_state == "batch_succeeded" and any(
            item["result_ref"] not in self._read_reports
            for item in observed["items"]
            if item["state"] == "succeeded"
        ):
            raise AssertionError("A completed batch member's report was never read")
        if (
            action.product_state == "forward_current"
            and self._last_refresh.get(resource) != "up_to_date"
        ):
            raise AssertionError("The last refresh did not report up to date")
        if any(self._page_cursors.values()):
            raise AssertionError("A report page remains unread")

    def _estimated_cost_units(self) -> float:
        return (
            float(self.transport.public_call_count)
            + self.transport.discovery_count * 0.25
            + self.transport.refresh_count * 0.25
        )

    def _failure_diagnostic(self, error: Exception) -> str:
        diagnostic = {
            "error_type": type(error).__name__,
            "error_digest": sha256(str(error).encode()).hexdigest()[:16],
            "seed": self.seed,
            "fixed_uuid": self.fixed_uuid,
            "max_steps": self.max_steps,
            "max_public_calls": self.max_public_calls,
            "max_poll_calls": self.max_poll_calls,
            "max_virtual_time_seconds": self.max_virtual_time_seconds,
            "virtual_time_seconds": self.virtual_time_seconds,
            "trajectory": self.trajectory,
            "tool_envelopes": self.tool_envelopes,
            "trace_ids": self.trace_ids,
            "sanitized_state": {
                "authorization_expired": self._authorization_expired,
                "rediscovery_required": self._rediscovery_required,
                "replay_required": self._required_replay is not None,
                "wait_required": self._required_wait,
                "remaining_exchange_count": len(self.transport._exchanges),
            },
        }
        encoded = json.dumps(diagnostic, ensure_ascii=True, sort_keys=True)
        if len(encoded.encode()) <= MAX_FAILURE_DIAGNOSTIC_BYTES:
            return encoded
        bounded = {
            **{
                key: value
                for key, value in diagnostic.items()
                if key not in {"trajectory", "tool_envelopes"}
            },
            "trajectory": self.trajectory[-8:],
            "tool_envelopes": self.tool_envelopes[-8:],
            "diagnostic_truncated": True,
        }
        encoded = json.dumps(bounded, ensure_ascii=True, sort_keys=True)
        if len(encoded.encode()) <= MAX_FAILURE_DIAGNOSTIC_BYTES:
            return encoded
        minimal = {
            "error_type": type(error).__name__,
            "error_digest": sha256(str(error).encode()).hexdigest()[:16],
            "seed": self.seed,
            "fixed_uuid": self.fixed_uuid,
            "diagnostic_truncated": True,
        }
        return json.dumps(minimal, ensure_ascii=True, sort_keys=True)


def _canonical(value: Mapping[str, object]) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def _safe_tool_name(value: str) -> str:
    if value in KNOWN_TOOL_NAMES:
        return value
    digest = sha256(value.encode()).hexdigest()[:16]
    return f"unknown_tool_{digest}"


def _validate_public_envelope(
    value: Mapping[str, object],
    schema: Mapping[str, object],
    *,
    envelope: str,
) -> None:
    try:
        validate(value, schema)
    except ValidationError as error:
        path = ".".join(str(part) for part in error.absolute_path) or "<root>"
        raise AssertionError(
            f"public Tool {envelope} failed JSON Schema at {path} ({error.validator})"
        ) from None


def _sanitize_outcome(outcome: Mapping[str, object]) -> dict[str, object]:
    sanitized: dict[str, object] = {}
    for key in (
        "outcome",
        "code",
        "state",
        "replayed",
        "poll_after_ms",
        "retry_after_ms",
        "trace_id",
    ):
        if key in outcome:
            sanitized[key] = outcome[key]
    if "next_cursor" in outcome:
        sanitized["next_cursor_present"] = outcome["next_cursor"] is not None
    if "items" in outcome and isinstance(outcome["items"], list):
        sanitized["item_count"] = len(outcome["items"])
    return sanitized
