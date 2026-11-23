"""Versioned definitions used by research plans and both catalogue transports."""

from __future__ import annotations

from functools import cache
from hashlib import sha256
from importlib.metadata import version as distribution_version
from typing import Annotated, Literal, Self
from uuid import UUID

from psycopg import OperationalError
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from thesistrace._paging import CollectionPagination, InvalidPageCursor
from thesistrace.data.admission import DatasetAdmissionService, DatasetAdmissionSnapshot
from thesistrace.data.fields import alpha_field_catalog
from thesistrace.data.head_store import DatasetHeadError
from thesistrace.data.lifecycle import DataLifecycleError
from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_authoring.programs import MODULES, RUNTIME_REF, parameter_schema
from thesistrace.research_authoring.service import (
    DIRECT_SOURCE_TEMPLATE,
    FRAMEWORK_SOURCE_TEMPLATES,
)
from thesistrace.research_definition import (
    RESEARCH_UNIVERSES,
    SimulationCosts,
    default_simulation_costs,
)
from thesistrace.research_errors import ResearchOperationError, ResourceId
from thesistrace.research_kernel.alpha_builtins import BUILTIN_DEFINITIONS

type CatalogKind = Literal[
    "field",
    "operator",
    "universe",
    "market_rules",
    "cost_model",
    "strategy_rule",
    "metric",
    "dataset",
    "data_source",
    "authoring_reference",
    "runtime",
    "module",
    "calendar",
]
Symbol = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^\S+$")]
DATA_SOURCE = "cn_a_daily"
MARKET_RULES_REF = "cn_a_daily_lots_v1"
COST_MODEL_REF = "cn_a_standard_costs_v1"
ZERO_COST_REF = "zero_costs_v1"
COMMISSION_REF = "cn_a_commission_3bp_v1"


def cost_models():
    standard = default_simulation_costs()
    zero = SimulationCosts(**dict.fromkeys(SimulationCosts.model_fields, "0"))
    return {COST_MODEL_REF: standard, ZERO_COST_REF: zero,
            COMMISSION_REF: zero.model_copy(update={"commission_rate_all_in": "0.0003"})}


class CatalogQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    q: str | None = Field(default=None, min_length=1, max_length=256)
    ids: list[Symbol] | None = Field(default=None, min_length=1, max_length=50)
    kinds: list[CatalogKind] | None = Field(default=None, min_length=1, max_length=13)
    market: Symbol | None = None
    frequency: Literal["1d"] | None = None
    catalog_ref: ResourceId | None = None
    data_ref: ResourceId | None = None
    limit: int = Field(default=20, ge=1, le=100)
    cursor: str | None = Field(default=None, min_length=1, max_length=4096)

    @field_validator("ids", "kinds")
    @classmethod
    def unique_values(cls, values):
        if values is not None and len(set(values)) != len(values):
            raise ValueError("Catalog filter values must be unique")
        return sorted(values) if values else values

    @model_validator(mode="after")
    def check_mode(self) -> Self:
        if self.q is not None and self.ids is not None:
            raise ValueError("Select either keywords or exact catalog IDs")
        return self


class CatalogEntry(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    kind: CatalogKind
    name: str
    summary: str
    detail: dict | None = Field(default=None, exclude_if=lambda v: v is None)


class CatalogPage(BaseModel):
    model_config = ConfigDict(frozen=True)
    view: Literal["summary", "detail"]
    language_version: Literal[1] = 1
    market: Literal["CN_A"] = "CN_A"
    frequency: Literal["1d"] = "1d"
    timezone: Literal["Asia/Shanghai"] = "Asia/Shanghai"
    catalog_ref: str
    data_ref: str | None
    data_source_ref: str | None
    items: list[CatalogEntry]
    next_cursor: str | None


def _rule(kind: CatalogKind, identifier: str, name: str, semantics: str) -> CatalogEntry:
    detail = {
        "definition_ref": identifier,
        "semantics": semantics,
        "parameters_schema": {"type": "object", "additionalProperties": False},
    }
    if kind == "metric":
        if identifier in {"mean_daily_rank_ic", "quintile_returns"}:
            detail["parameters_schema"] = {
                "type": "object",
                "properties": {"horizon_sessions": {"type": "integer", "minimum": 1}},
                "required": ["horizon_sessions"],
                "additionalProperties": False,
            }
        detail["metric_key"] = {
            "id": identifier, "version": "close-1" if identifier == "benchmark_return" else "1",
        }
    return CatalogEntry(id=identifier, kind=kind, name=name, summary=semantics, detail=detail)


@cache
def definitions() -> tuple[str, tuple[CatalogEntry, ...], dict[str, str]]:
    entries = []
    families = {}
    for field in alpha_field_catalog():
        identifier = field.alpha.identifier
        families[identifier] = field.family_id
        entries.append(
            CatalogEntry(
                id=identifier,
                kind="field",
                name=field.display_name or identifier,
                summary=f"{field.field_id} · {field.description}",
                detail={
                    "value_type": {"int64": "integer", "decimal": "decimal"}.get(
                        field.physical_type,
                        "number",
                    ),
                    "unit": field.unit,
                    "frequency": "1d",
                    "adjustment": "point_in_time"
                    if field.field_id.endswith(".adjusted")
                    else "none",
                    "known_at": field.availability,
                    "missing_rule": field.missingness,
                    "coverage": None,
                },
            )
        )
    for op in BUILTIN_DEFINITIONS:
        parameters = ", ".join(parameter.name for parameter in op.parameters)
        entries.append(
            CatalogEntry(
                id=op.identifier,
                kind="operator",
                name=op.identifier,
                summary=op.description,
                detail={
                    "signature": f"{op.identifier}({parameters})",
                    "returns": op.result_rule,
                    "lookback_rule": op.lookback_rule,
                    "missing_rule": op.missing_value_behavior,
                },
            )
        )
    entries.extend(
        (
            _rule(
                "calendar",
                "cn_a_sessions",
                "A股交易日历",
                "XSHG (Asia/Shanghai), " + distribution_version("exchange-calendars"),
            ),
            _rule(
                "market_rules",
                MARKET_RULES_REF,
                "A股日频成交规则",
                "Buy in lots of 100 shares with settled available cash; "
                "sell settled holdings first.",
            ),
            _rule(
                "cost_model",
                COST_MODEL_REF,
                "A股标准费率",
                default_simulation_costs().model_dump_json(),
            ),
            _rule("cost_model", COMMISSION_REF, "双边万分之三佣金",
                  cost_models()[COMMISSION_REF].model_dump_json()),
            _rule("cost_model", ZERO_COST_REF, "零费用模型", "No fees or slippage."),
        )
    )
    for universe in RESEARCH_UNIVERSES:
        entries.append(
            _rule("universe", universe, universe, "Daily published universe membership.")
        )
    entries.extend(
        (
            _rule(
                "metric",
                "mean_daily_rank_ic",
                "平均每日 Rank IC",
                "Equal-weight mean of valid daily Spearman rank correlations.",
            ),
            _rule(
                "metric",
                "quintile_returns",
                "五组未来收益",
                "Mean forward returns for five ordered score groups.",
            ),
        )
    )
    for key, title, method in (
        ("total_return", "策略收益", "Closing net assets relative to starting equity."),
        ("max_drawdown", "最大回撤", "Maximum decline from a previous closing equity peak."),
        ("turnover", "换手率", "Mean one-way turnover per rebalance."),
        ("total_fees", "总费用", "Total settled transaction fees in CNY."),
        ("benchmark_return", "基准收益", "Return from the fixed CSI 300 closing index level."),
    ):
        entries.append(_rule("metric", key, title, method))
    for ref, (slot, _, semantics, properties) in MODULES.items():
        name = ref.rsplit(".", 1)[0]
        entries.append(CatalogEntry(id=name, name=name, kind="module", summary=semantics,
            detail={"definition_ref": ref, "semantics": semantics, "slot": slot,
                    "parameters_schema": parameter_schema(properties)}))
    sdk = "sdk.python.daily"
    entries.append(CatalogEntry(id="python.daily", name="Daily Python", kind="runtime",
        summary="Versioned strategy and module runtime.", detail={"definition_ref": RUNTIME_REF,
            "semantics": "Execute Python source against the daily quantgrove SDK.",
            "authoring_reference_id": sdk}))
    entries.append(CatalogEntry(id=sdk, name="Daily Python SDK", kind="authoring_reference",
        summary="Decision and computation entry points, with examples for the four module slots.",
        detail={"topic": "python.strategy", "symbol": "decide",
                "body": "decide(data, account, state) may return None or a quantgrove decision. "
                        "compute(data, state) returns Values for decide or Targets directly. "
                        "data.history reads only values observable on the decision date. "
                        "Examples are ordered as direct, universe, alpha, portfolio, risk.",
                "examples": [{"language": "python", "source": source} for source in (
                    DIRECT_SOURCE_TEMPLATE, *FRAMEWORK_SOURCE_TEMPLATES.values())]}))
    entries.sort(key=lambda entry: (entry.kind, entry.id))
    version = sha256(canonical_json_bytes([entry.model_dump() for entry in entries])).hexdigest()
    return f"catalog_{version}", tuple(entries), families


class ResearchCatalog:
    def __init__(
        self,
        snapshots: DatasetAdmissionService,
        pagination: CollectionPagination,
    ) -> None:
        self._snapshots = snapshots
        self._pagination = pagination

    def lookup(self, owner: UUID, query: CatalogQuery) -> CatalogPage:
        try:
            return self._lookup(owner, query)
        except (OperationalError, PoolTimeout, DataLifecycleError, DatasetHeadError) as error:
            raise ResearchOperationError(
                "TEMPORARILY_UNAVAILABLE", "Catalog data is unavailable"
            ) from error

    def _lookup(self, owner: UUID, query: CatalogQuery) -> CatalogPage:
        catalog_ref, entries, families = definitions()
        if query.catalog_ref is not None and query.catalog_ref != catalog_ref:
            raise ResearchOperationError("NOT_FOUND", "Catalog version was not found")
        term = None if query.q is None else query.q.strip().casefold()
        page_query = {
            "operation": "lookup_catalog",
            "catalog_ref": catalog_ref,
            **query.model_dump(exclude={"q", "limit", "cursor", "data_ref", "catalog_ref"}),
            "q": term,
        }
        requested_ref = query.data_ref
        if query.cursor:
            try:
                pinned = self._pagination.version(
                    query.cursor,
                    identity=str(owner),
                    query=page_query,
                )
            except InvalidPageCursor as error:
                raise ResearchOperationError("INVALID_INPUT", "Invalid catalog cursor") from error
            if requested_ref is not None and requested_ref != pinned:
                raise ResearchOperationError("INVALID_INPUT", "Snapshot differs from cursor")
            requested_ref = pinned
        if requested_ref is None:
            snapshot = None if query.cursor else self._snapshots.current()
        else:
            snapshot = self._snapshots.resolve(requested_ref)
        if requested_ref is not None and snapshot is None:
            code = "CURSOR_EXPIRED" if query.cursor else "DATA_REF_UNAVAILABLE"
            raise ResearchOperationError(code, "Requested dataset is unavailable")
        data_ref = (
            None
            if snapshot is None
            else (snapshot.publication_ref or snapshot.generation_manifest_sha256)
        )
        available = (
            set()
            if snapshot is None
            else {
                f.alpha.identifier
                for f in alpha_field_catalog()
                if f.field_id in snapshot.available_field_ids
            }
        )
        view = "summary" if query.ids is None else "detail"
        items = []
        coverage = _coverage(snapshot)
        additions = [
            CatalogEntry(
                id=DATA_SOURCE,
                kind="data_source",
                name="A股日频数据",
                summary="Daily research data source.",
                detail={"definition_ref": DATA_SOURCE, "coverage": coverage},
            )
        ]
        if data_ref and (query.kinds is None or "dataset" in query.kinds):
            requested_datasets = (
                None if query.ids is None else [ref for ref in query.ids if len(ref) == 64]
            )
            refs = self._snapshots.published_through(data_ref, requested_datasets)
            for ref in refs:
                selected = snapshot if ref == data_ref else None
                if query.ids and selected is None:
                    selected = self._snapshots.resolve(ref)
                    if selected is None:
                        continue
                additions.append(
                    CatalogEntry(
                        id=ref,
                        kind="dataset",
                        name=ref,
                        summary="Published research snapshot.",
                        detail={"definition_ref": ref, "coverage": _coverage(selected)},
                    )
                )
        for entry in sorted((*entries, *additions), key=lambda e: (e.kind, e.id)):
            if query.market is not None and query.market != "CN_A":
                break
            if query.kinds is not None and entry.kind not in query.kinds:
                continue
            if query.ids is not None and entry.id not in query.ids:
                continue
            if term and term not in (f"{entry.id} {entry.name} {entry.summary}".casefold()):
                continue
            detail = None
            if view == "detail":
                detail = entry.detail
                if entry.kind == "field" and entry.id in available:
                    detail = {**detail, "coverage": _coverage(snapshot, families[entry.id])}
            items.append(entry.model_copy(update={"detail": detail}))
        try:
            return self._pagination.page(
                items,
                identity=str(owner),
                cursor=query.cursor,
                limit=query.limit,
                query=page_query,
                version=data_ref,
                build=lambda rows, cursor: CatalogPage(
                    view=view,
                    catalog_ref=catalog_ref,
                    data_ref=data_ref,
                    data_source_ref=DATA_SOURCE,
                    items=rows,
                    next_cursor=cursor,
                ),
            )
        except InvalidPageCursor as error:
            raise ResearchOperationError("INVALID_INPUT", "Invalid catalogue cursor") from error


def _coverage(snapshot: DatasetAdmissionSnapshot | None, family: str | None = None) -> dict | None:
    if snapshot is None:
        return None
    if family is not None:
        covered = snapshot.family_observation_ranges.get(family) or snapshot.family_coverage.get(
            family
        )
        if covered is None:
            return None
        start, end = covered.start, covered.end
    else:
        start, end = snapshot.coverage_start, snapshot.coverage_end
    if family is None:
        # The dataset end is the published market watermark. Report known
        # quality gaps across its families, without counting a shared interval twice.
        gaps = sorted(set(snapshot.family_gap_ranges.values()))
        published = snapshot.data_through_session
    else:
        gaps = [snapshot.family_gap_ranges[family]] if family in snapshot.family_gap_ranges else []
        published = snapshot.family_published_through.get(family, snapshot.data_through_session)
    return coverage_values(start, end, published, gaps)


def coverage_values(start, end, published, gaps):
    return {
        "available_from": start.isoformat(),
        "available_to": end.isoformat(),
        "published_through": None if published is None else min(end, published).isoformat(),
        "known_gaps": [
            {"from": lower.isoformat(), "to": upper.isoformat()} for lower, upper in gaps
        ],
    }
