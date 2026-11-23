"""Publish the compiler facts the Gateway needs to admit work while compute is offline."""

from bisect import bisect_right
from datetime import date

from thesistrace.data.admission import family_quality
from thesistrace.data.dependencies import generation_family_coverage
from thesistrace.data.exchange_calendar import exchange_sessions
from thesistrace.data.fields import alpha_field_catalog
from thesistrace.data.generation_store import MountedGenerationAdmission
from thesistrace.industry_catalog import SW2021_L1
from thesistrace.research_authoring.catalog import coverage_values, definitions
from thesistrace.research_definition import RESEARCH_UNIVERSES
from thesistrace.research_kernel.alpha_builtins import BUILTIN_DEFINITIONS
from thesistrace.research_kernel.common_inputs import COMMON_INPUT_WORK, COMMON_INPUTS
from thesistrace.research_kernel.expression_limits import (
    MAX_EFFECTIVE_LOOKBACK,
    MAX_ESTIMATED_WORK,
    MAX_EXPRESSION_DEPTH,
    MAX_EXPRESSION_NODES,
)


def catalog_document() -> dict:
    ref, entries, _ = definitions()
    return {"catalog_ref": ref, "entries": [entry.model_dump(mode="json") for entry in entries]}


def admission_manifest(data_ref: str, snapshot: MountedGenerationAdmission) -> dict:
    catalog_ref, entries, _ = definitions()
    calendar = exchange_sessions()
    last = date.fromisoformat(snapshot.research_calendar[-1])
    generation = snapshot.generation
    through = date.fromisoformat(generation.data_through_session)
    covered = generation_family_coverage(generation)
    gaps, watermarks, observations = family_quality(generation)
    field_coverage = {}
    for family, bounds in (covered | observations).items():
        field_coverage[family] = coverage_values(
            bounds.start,
            bounds.end,
            watermarks.get(family, through),
            [gaps[family]] if family in gaps else [],
        )
    return {
        "data_ref": data_ref,
        "catalog_ref": catalog_ref,
        "generation_sha256": snapshot.generation.manifest_sha256,
        "research_sessions": list(snapshot.research_calendar),
        "calendar_tail": [day.isoformat() for day in calendar[bisect_right(calendar, last) :]],
        "data_coverage": coverage_values(
            date.fromisoformat(snapshot.research_calendar[0]),
            last,
            through,
            sorted(set(gaps.values())),
        ),
        "field_coverage": field_coverage,
        "catalog_fields": {
            field.alpha.identifier: field.family_id for field in alpha_field_catalog()
        },
        "family_coverage": {key: bounds.model_dump(mode="json") for key, bounds in covered.items()},
        "fields": {
            field.alpha.identifier: field.family_id
            for field in alpha_field_catalog()
            if field.field_id in snapshot.generation.field_availability
        },
        "universes": list(RESEARCH_UNIVERSES),
        "metrics": [
            entry.id
            for entry in entries
            if entry.kind == "metric"
            and "horizon_sessions" in entry.detail["parameters_schema"].get("required", [])
        ],
        "operators": {
            op.identifier: {
                "parameters": [p.rule for p in op.parameters],
                "result": op.result_rule,
                "lookback": op.lookback_rule,
                "base_work": op.work.base_operations,
                "window_work": op.work.per_window_operations,
            }
            for op in BUILTIN_DEFINITIONS
        },
        "common_inputs": {
            name: {"industry": industry} for name, (_, industry) in COMMON_INPUTS.items()
        },
        "industry_codes": list(SW2021_L1),
        "limits": {
            "nodes": MAX_EXPRESSION_NODES,
            "depth": MAX_EXPRESSION_DEPTH,
            "lookback": MAX_EFFECTIVE_LOOKBACK,
            "work": MAX_ESTIMATED_WORK,
            "common_work": COMMON_INPUT_WORK,
        },
    }
