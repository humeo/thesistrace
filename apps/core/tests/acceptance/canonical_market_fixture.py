from __future__ import annotations

import copy
import hashlib
from datetime import UTC, datetime

from thesistrace._postgres import PostgresDatabase
from thesistrace.data import DatasetLifecycle, MountedGenerationStore
from thesistrace.data.canonical_mapping import field_catalog
from thesistrace.data.financial_candidate import (
    FinancialCandidateStore,
    FinancialDiscoveryPublication,
)
from thesistrace.data.financial_collection import (
    CompletedFinancialCollection,
    FinancialCollectionContract,
    FinancialDateShard,
    FinancialShardCheckpoint,
    RawFinancialBatchStore,
)
from thesistrace.entrypoints.runtime import CoreSettings
from thesistrace.fixture import build_minimal_canonical_fixture
from thesistrace.publication.serialization import canonical_json_bytes


def _canonical(
    sessions: tuple[str, ...],
    *,
    price_offset: int,
    available_field_id: str,
) -> dict[str, object]:
    template = build_minimal_canonical_fixture(price_offset=price_offset)
    instrument_id = str(template["instruments"][0]["instrument_id"])
    price = template["prices"][0]
    state = template["trading_states"][0]
    limit = template["price_limits"][0]
    universe = {"instrument_ids": [instrument_id], "status": "available"}
    return {
        **template,
        "field_catalog": [
            {
                **template["field_catalog"][0],
                "name": (
                    "close" if available_field_id == "price.close.adjusted" else "volume"
                ),
                "field_id": available_field_id,
            }
        ],
        "research_calendar": list(sessions),
        "prices": [{**price, "session": session} for session in sessions],
        "trading_states": [{**state, "session": session} for session in sessions],
        "price_limits": [{**limit, "session": session} for session in sessions],
        "base_pool": [
            {"session": session, "instrument_ids": [instrument_id]} for session in sessions
        ],
        "liquidity_universes": {
            name: [{"session": session, **universe} for session in sessions]
            for name in ("top300", "top1000", "top2000", "top3000")
        },
    }


def _two_instrument_canonical(
    sessions: tuple[str, ...],
    *,
    corrected: bool,
) -> dict[str, object]:
    template = build_minimal_canonical_fixture()
    instrument_ids = ("equity:000001.SZ", "equity:000002.SZ")
    ts_codes = ("000001.SZ", "000002.SZ")
    instruments: list[dict[str, object]] = []
    industries: list[dict[str, object]] = []
    for instrument_id, ts_code in zip(instrument_ids, ts_codes, strict=True):
        instrument = copy.deepcopy(template["instruments"][0])
        instrument.update(instrument_id=instrument_id, ts_code=ts_code)
        instruments.append(instrument)
        industry = copy.deepcopy(template["industry_membership"][0])
        industry.update(
            instrument_id=instrument_id,
            sw2021_l1="801010",
            sw2021_l2="801011",
            sw2021_l3="850111",
        )
        industries.append(industry)

    prices: list[dict[str, object]] = []
    states: list[dict[str, object]] = []
    limits: list[dict[str, object]] = []
    price_template = template["prices"][0]
    for session in sessions:
        closes = ("1", "30") if corrected and session == "2026-08-05" else ("20", "10")
        for instrument_id, close, open_price in zip(
            instrument_ids,
            closes,
            ("20", "10"),
            strict=True,
        ):
            price = copy.deepcopy(price_template)
            high = str(max(int(close), int(open_price)))
            low = str(min(int(close), int(open_price)))
            price.update(
                instrument_id=instrument_id,
                session=session,
                open_raw=open_price,
                open_adj=f"{int(open_price):.8f}",
                close_raw=close,
                close_adj=f"{int(close):.8f}",
                high_raw=high,
                high_adj=f"{int(high):.8f}",
                low_raw=low,
                low_adj=f"{int(low):.8f}",
                pre_close_raw=close,
                change_raw="0",
                pct_change_raw="0",
            )
            prices.append(price)
            states.append(
                {
                    "instrument_id": instrument_id,
                    "session": session,
                    "state": "normal",
                }
            )
            limits.append(
                {
                    "instrument_id": instrument_id,
                    "session": session,
                    "lower": "0.01",
                    "upper": "100",
                }
            )
    universe = {
        name: [
            {
                "session": session,
                "instrument_ids": list(instrument_ids),
                "status": "available",
            }
            for session in sessions
        ]
        for name in ("top300", "top1000", "top2000", "top3000")
    }
    return {
        **template,
        "field_catalog": [
            next(
                row
                for row in field_catalog(sessions[0])
                if row["field_id"] == "price.close.adjusted"
            )
        ],
        "instruments": instruments,
        "industry_membership": industries,
        "research_calendar": list(sessions),
        "prices": prices,
        "trading_states": states,
        "price_limits": limits,
        "base_pool": [
            {"session": session, "instrument_ids": list(instrument_ids)} for session in sessions
        ],
        "liquidity_universes": universe,
    }


def _publish_composite_head(
    settings: CoreSettings,
    *,
    sessions: tuple[str, ...],
    all_market_fields: bool = False,
    corrected: bool = False,
    daily_fields: bool = False,
    mismatched_ttm: bool = False,
    financial_through: str | None = None,
    financial_readiness_status: str = "ready",
    industry_through: str | None = None,
    expected_manifest: str | None = None,
    operation_id: str = "composite-e2e",
    benchmark_snapshot_sha256: str | None = None,
) -> str:
    observation_through = financial_through or sessions[-1]
    finished_date = max(observation_through, "2026-08-05")
    store = MountedGenerationStore(settings.data_mount)
    market_canonical = _two_instrument_canonical(sessions, corrected=corrected)
    if all_market_fields:
        market_canonical["field_catalog"] = [
            row for row in field_catalog(sessions[0]) if row["alpha_authorable"]
        ]
    if daily_fields:
        from thesistrace.data.canonical_mapping import daily_basic_field_catalog
        from thesistrace.data.fields import DAILY_BASIC_FIELDS

        market_canonical["daily_basic_sessions"] = [{"session": session} for session in sessions]
        market_canonical["daily_basic"] = [{
            **dict.fromkeys(field.source_column for field in DAILY_BASIC_FIELDS),
            "session": price["session"], "instrument_id": price["instrument_id"],
            "source_close": "999", "pe": "15", "turnover_rate": "0.025",
        } for price in market_canonical["prices"]]
        market_canonical["field_catalog"].extend(daily_basic_field_catalog(sessions[-1]))
    prepared_at = datetime(2026, 8, 5, 10, tzinfo=UTC)
    if expected_manifest is None:
        market = store.materialize(
            market_canonical,
            prepared_at=prepared_at,
            source_name="composite-alpha-test",
            source_lineage={"fixture": "composite-alpha"},
        )
    else:
        predecessor = store.validate_generation(expected_manifest)
        market = store.materialize_refresh(
            predecessor_manifest_sha256=expected_manifest,
            replacement_canonical=market_canonical,
            replace_from_session=predecessor.research_sessions[-1],
            prepared_at=prepared_at,
            source_name="composite-alpha-test",
            source_lineage={"fixture": "composite-alpha"},
        )
    if industry_through is not None:
        canonical = _two_instrument_canonical(sessions, corrected=False)
        industry = store.materialize_industry_candidate(
            market.manifest_sha256,
            list(canonical["industry_membership"]),
            observation_through_session=industry_through,
        )
        market = store.compose_industry_candidate(
            market.manifest_sha256,
            industry.manifest_sha256,
            prepared_at=datetime(2026, 8, 5, 10, 30, tzinfo=UTC),
            publication_coordinate="d" * 64,
        )
    endpoint_fields = {
        "income": (
            "ts_code",
            "ann_date",
            "f_ann_date",
            "end_date",
            "report_type",
            "comp_type",
            "end_type",
            "total_revenue",
            "n_income_attr_p",
            "revenue",
            "n_income",
            "oper_cost",
            "rd_exp",
            "invest_income",
            "fv_value_chg_gain",
            "non_oper_income",
            "non_oper_exp",
            "update_flag",
        ),
        "balancesheet": (
            "ts_code",
            "ann_date",
            "f_ann_date",
            "end_date",
            "report_type",
            "comp_type",
            "end_type",
            "total_assets",
            "total_liab",
            "total_hldr_eqy_exc_min_int",
            "money_cap", "accounts_receiv", "notes_receiv", "oth_receiv", "prepayment",
            "inventories", "acct_payable", "contract_assets", "contract_liab", "goodwill",
            "st_borr", "lt_borr", "bond_payable", "non_cur_liab_due_1y", "oth_eqt_tools",
            "update_flag",
        ),
        "cashflow": (
            "ts_code",
            "ann_date",
            "f_ann_date",
            "end_date",
            "report_type",
            "comp_type",
            "end_type",
            "n_cashflow_act",
            "c_cash_equ_end_period",
            "c_pay_acq_const_fiolta",
            "c_fr_sale_sg",
            "c_paid_goods_s",
            "n_recp_disp_fiolta",
            "n_disp_subs_oth_biz",
            "c_paid_invest",
            "c_recp_borrow",
            "c_prepay_amt_borr",
            "update_flag",
        ),
    }
    values = {
        "income": (("100", "10", *("10",) * 8),
                   ("200", "20", *("20",) * 8)),
        "balancesheet": (
            ("1000", "400", "600", "200", *("10",) * 14),
            ("2000", "800", "1200", "100", *("20",) * 14),
        ),
        "cashflow": (("30", "50", *("5",) * 8),
                     ("60", "75", *("10",) * 8)),
    }
    raw = RawFinancialBatchStore(settings.data_mount)
    checkpoints: list[FinancialShardCheckpoint] = []
    for endpoint in ("income", "balancesheet", "cashflow"):
        fields = endpoint_fields[endpoint]
        for index, (instrument_id, ts_code) in enumerate(
            (("equity:000001.SZ", "000001.SZ"), ("equity:000002.SZ", "000002.SZ"))
        ):
            item = [
                ts_code,
                "20100420",
                "",
                "20091231",
                "1",
                "1",
                "4",
                *values[endpoint][index],
                "0",
            ]
            items = [item]
            if mismatched_ttm and endpoint == "income":
                for period, amount in (("20090331", "50"), ("20100331", "60")):
                    quarter = list(item)
                    quarter[3], quarter[6], quarter[7] = period, "1", amount
                    items.append(quarter)
            payload_sha256 = hashlib.sha256(
                canonical_json_bytes({"fields": list(fields), "items": items})
            ).hexdigest()
            payload = {
                "format": "thesistrace-raw-financial-batch",
                "version": 1,
                "source_contract_version": "tushare-financial-ordinary-v2",
                "endpoint": endpoint,
                "parameters": {"ts_code": ts_code},
                "returned_fields": list(fields),
                "items": items,
                "row_count": len(items),
                "source_date_extent": ["20100420", "20100420"],
                "payload_sha256": payload_sha256,
            }
            checkpoints.append(
                FinancialShardCheckpoint(
                    ordinal=len(checkpoints),
                    endpoint=endpoint,
                    instrument_id=instrument_id,
                    ts_code=ts_code,
                    shard="complete-history",
                    status="completed",
                    batch_sha256=raw.store(canonical_json_bytes(payload)),
                    collected_at="2026-08-05T09:00:00+00:00",
                    first_observed_at="2026-08-05T09:00:00+00:00",
                )
            )
    contract = FinancialCollectionContract(
        capability_sha256="e" * 64,
        endpoint_fields=tuple(endpoint_fields.items()),
        suspected_truncation_row_counts=(
            ("income", None),
            ("balancesheet", None),
            ("cashflow", None),
        ),
        shards=(FinancialDateShard("complete-history"),),
    )
    collection = CompletedFinancialCollection(
        idempotency_key=operation_id,
        generation_manifest_sha256=market.manifest_sha256,
        contract=contract,
        finished_at=f"{finished_date}T10:00:00+00:00",
        target_count=len(checkpoints),
        shards=tuple(checkpoints),
    )
    candidates = FinancialCandidateStore(settings.data_mount)
    if financial_readiness_status == "ready":
        financial = candidates.materialize(
            collection,
            observation_through_session=observation_through,
        )
    else:
        assert financial_readiness_status in {"ready_with_pending", "ready_with_gaps"}
        assert expected_manifest is not None
        prior_generation = store.validate_generation(expected_manifest)
        prior_financial_manifest = prior_generation.financial_candidate_manifest_sha256
        assert prior_financial_manifest is not None
        prior_financial = candidates.reopen(prior_financial_manifest)
        pending_count = 1 if financial_readiness_status == "ready_with_pending" else 0
        gap_count = 1 if financial_readiness_status == "ready_with_gaps" else 0
        financial = candidates.rebuild_daily(
            collection,
            prior_candidate_manifest_sha256=prior_financial_manifest,
            discovery=FinancialDiscoveryPublication(
                baseline_session=(
                    prior_financial.discovery_baseline_session
                    or prior_financial.observation_through_session
                ),
                attempted_through_session=observation_through,
                complete_through_session=(
                    observation_through
                    if financial_readiness_status == "ready_with_pending"
                    else prior_financial.observation_through_session
                ),
                source_lineage_sha256="f" * 64,
                readiness_status=financial_readiness_status,
                pending_instrument_count=pending_count,
                discovery_gap_count=gap_count,
                earliest_unresolved_date=observation_through,
            ),
        )
    composite = store.compose_financial_candidate(
        market.manifest_sha256,
        financial.manifest_sha256,
        prepared_at=datetime.fromisoformat(f"{finished_date}T11:00:00+00:00"),
    )
    database = PostgresDatabase(settings.database_url)
    database.open()
    try:
        lifecycle = DatasetLifecycle(database, settings.data_mount)
        lifecycle.protect_candidate(
            operation_id=operation_id,
            generation_manifest_sha256=composite.manifest_sha256,
            lease_seconds=60,
        )
        lifecycle.compare_and_swap_head(
            expected_generation_manifest_sha256=expected_manifest,
            candidate_generation_manifest_sha256=composite.manifest_sha256,
            operation_id=operation_id,
            benchmark_snapshot_sha256=benchmark_snapshot_sha256,
        )
    finally:
        database.close()
    return composite.manifest_sha256
