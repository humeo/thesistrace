"""Versioned definitions used by research plans and both catalogue transports."""

from __future__ import annotations

from functools import cache
from hashlib import sha256
from typing import Annotated, Literal, Self
from uuid import UUID

from psycopg import OperationalError
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from thesistrace._paging import CollectionPagination, InvalidPageCursor
from thesistrace.data.admission import DatasetAdmissionService, DatasetAdmissionSnapshot
from thesistrace.data.fields import alpha_field_catalog
from thesistrace.publication.serialization import canonical_json_bytes
from thesistrace.research_definition import RESEARCH_UNIVERSES
from thesistrace.research_errors import ResourceId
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
        detail["parameters_schema"] = {
            "type": "object", "properties": {"horizon_sessions": {"type": "integer", "minimum": 1}},
            "required": ["horizon_sessions"], "additionalProperties": False,
        }
        detail["metric_key"] = {"id": identifier, "version": "1"}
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
    entries.sort(key=lambda entry: (entry.kind, entry.id))
    version = sha256(canonical_json_bytes([entry.model_dump() for entry in entries])).hexdigest()
    return f"catalog_{version}", tuple(entries), families


class CatalogLookupError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class ResearchCatalog:
    def __init__(
        self,
        snapshots: DatasetAdmissionService,
        pagination: CollectionPagination,
    ) -> None:
        self._snapshots = snapshots
        self._pagination = pagination

    def lookup(self, owner: UUID, query: CatalogQuery) -> CatalogPage:
        catalog_ref, entries, families = definitions()
        if query.catalog_ref is not None and query.catalog_ref != catalog_ref:
            raise CatalogLookupError("NOT_FOUND", "Catalog version was not found")
        try:
            snapshot = (
                self._snapshots.resolve(query.data_ref)
                if query.data_ref is not None
                else self._snapshots.current()
            )
        except (OperationalError, PoolTimeout) as error:
            raise CatalogLookupError(
                "TEMPORARILY_UNAVAILABLE", "Catalog data is unavailable"
            ) from error
        if query.data_ref is not None and snapshot is None:
            raise CatalogLookupError("DATA_REF_UNAVAILABLE", "Requested dataset is unavailable")
        data_ref = None if snapshot is None else snapshot.generation_manifest_sha256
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
        if data_ref is not None:
            additions.append(
                CatalogEntry(
                    id=data_ref,
                    kind="dataset",
                    name=data_ref,
                    summary="Published research snapshot.",
                    detail={"definition_ref": data_ref, "coverage": coverage},
                )
            )
        for entry in sorted((*entries, *additions), key=lambda e: (e.kind, e.id)):
            if query.market is not None and query.market != "CN_A":
                break
            if query.kinds is not None and entry.kind not in query.kinds:
                continue
            if query.ids is not None and entry.id not in query.ids:
                continue
            if query.q and query.q.strip().casefold() not in (
                f"{entry.id} {entry.name} {entry.summary}".casefold()
            ):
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
                query={
                    **query.model_dump(exclude={"limit", "cursor"}),
                    "catalog_ref": catalog_ref,
                    "data_ref": data_ref,
                },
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
            raise CatalogLookupError("INVALID_INPUT", "Invalid catalogue cursor") from error


def _coverage(snapshot: DatasetAdmissionSnapshot | None, family: str | None = None) -> dict | None:
    if snapshot is None:
        return None
    if family is not None:
        covered = snapshot.family_coverage.get(family)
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
    return {
        "available_from": start.isoformat(),
        "available_to": end.isoformat(),
        "published_through": min(end, published).isoformat(),
        "known_gaps": [
            {"from": lower.isoformat(), "to": upper.isoformat()} for lower, upper in gaps
        ],
    }
