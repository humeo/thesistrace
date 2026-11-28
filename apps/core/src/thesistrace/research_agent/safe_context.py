from __future__ import annotations

from collections.abc import Collection, Mapping
from hashlib import sha256

from thesistrace.operational_events import is_safe_event_identifier
from thesistrace.research_agent.models import ResearchAgentToolErrorContext


def safe_tool_call_context(
    tool_name: str,
    arguments: Mapping[str, object],
    *,
    known_tool_names: Collection[str],
    structured_response: object = None,
) -> ResearchAgentToolErrorContext:
    values: dict[str, str] = {
        "tool_name": (
            tool_name
            if tool_name in known_tool_names
            else digested_identifier("tool", tool_name)
        )
    }
    resources = (
        ("run_id", "experiment_id", {"get_experiment", "cancel_experiment"}),
        ("batch_id", "batch_id", {"get_research_batch", "cancel_research_batch"}),
        ("track_id", "forward_test_id",
         {"get_forward_test", "refresh_forward_test", "stop_forward_test"}),
    )
    for field, output_key, resource_calls in resources:
        canonical = (
            structured_response.get(output_key) if isinstance(structured_response, dict) else None
        )
        if isinstance(canonical, str) and canonical:
            values[field] = (
                canonical if is_safe_event_identifier(canonical)
                else digested_identifier(field, canonical)
            )
        elif tool_name in resource_calls:
            supplied = arguments.get("id")
            if isinstance(supplied, str) and supplied:
                values[field] = digested_identifier(field, supplied)
    request_id = arguments.get("request_id")
    if isinstance(request_id, str) and request_id:
        values["request_id"] = digested_identifier("request", request_id.strip())
    return ResearchAgentToolErrorContext.model_validate(values)


def digested_identifier(kind: str, value: str) -> str:
    digest = sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()[:32]
    return f"{kind}_{digest}"
