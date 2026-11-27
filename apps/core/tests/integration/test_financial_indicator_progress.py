from uuid import uuid4

import pytest

from thesistrace._postgres import PostgresDatabase
from thesistrace.adapters.tushare_financial_indicator import TushareFinancialIndicatorProvider
from thesistrace.data.financial_indicator_collection import FinancialIndicatorCollector
from thesistrace.data.financial_indicator_progress import FinancialIndicatorProgressStore
from thesistrace.entrypoints.schema import initialize_core


@pytest.mark.parametrize("values, pending", [((None,), False), ((2, 2), False), ((2, 3), True)])
def test_indicator_report_presence_requires_one_accepted_version(
    core_settings, tmp_path, values, pending,
):
    from datetime import UTC, datetime

    from thesistrace.data.generation_store import HistoricalInstrumentIdentity
    from thesistrace.data.source import RawSourceResponse

    initialize_core(core_settings.database_url)
    database = PostgresDatabase(core_settings.database_url)
    database.open()
    instrument = "report-version-" + uuid4().hex

    class Provider:
        def query_raw(self, api_name, *, params, fields):
            return RawSourceResponse(tuple(fields), tuple(
                tuple({"ts_code": "000001.SZ", "ann_date": "20260828", "end_date": "20260630",
                       "eps": value}.get(field) for field in fields)
                for value in values
            ))

    try:
        result = FinancialIndicatorCollector(
            database, tmp_path, TushareFinancialIndicatorProvider(Provider()),
            clock=lambda: datetime(2026, 8, 29, tzinfo=UTC),
        ).collect(
            collection_key=instrument,
            identity=HistoricalInstrumentIdentity(instrument, "000001.SZ"),
            start_date="20260101", end_date="20260829", checked_through="2026-08-29",
            required_reports=(("2026-06-30", "2026-08-29"),),
        )
        assert result.pending_reports == ((("2026-06-30", "2026-08-29"),) if pending else ())
        assert (
            FinancialIndicatorProgressStore(database).pending(instrument) == result.pending_reports
        )
    finally:
        with database.transaction() as tx:
            tx.execute(
                "DELETE FROM data.financial_report_targets WHERE instrument_id=%s", (instrument,),
            )
            tx.execute(
                "DELETE FROM data.financial_indicator_reconciliation WHERE instrument_id=%s",
                (instrument,),
            )
        database.close()


def test_indicator_pending_survives_unmatched_collection_and_reopens(core_settings):
    initialize_core(core_settings.database_url)
    database = PostgresDatabase(core_settings.database_url)
    database.open()
    instrument = "indicator-" + uuid4().hex
    try:
        store = FinancialIndicatorProgressStore(database)
        store.require_report(instrument, report_period="2020-03-31", announced_on="2020-04-20")
        store.require_report(instrument, report_period="2020-03-31", announced_on="2020-04-20")
        store.record_reconciliation(
            instrument,
            checked_through="2020-05-01",
            observed_reports=(),
            observation_sha256="a" * 64,
        )
        reopened = FinancialIndicatorProgressStore(database)
        assert reopened.pending(instrument) == (("2020-03-31", "2020-04-20"),)
        assert reopened.reconciled_through(instrument) == "2020-05-01"
        store.record_reconciliation(
            instrument,
            checked_through="2020-05-02",
            observed_reports=(("2020-03-31", "2020-04-19"),),
            observation_sha256="b" * 64,
        )
        assert reopened.pending(instrument) == ()
        store.record_reconciliation(
            instrument,
            checked_through="2020-05-03",
            observed_reports=(("2020-03-31", "2020-04-20"),),
            observation_sha256="c" * 64,
        )
        assert reopened.pending(instrument) == ()
        store.require_report(instrument, report_period="2020-03-31", announced_on="2020-05-04")
        assert reopened.pending(instrument) == ()
    finally:
        with database.transaction() as tx:
            tx.execute(
                "DELETE FROM data.financial_report_targets WHERE instrument_id=%s",
                (instrument,),
            )
            tx.execute(
                "DELETE FROM data.financial_indicator_reconciliation WHERE instrument_id=%s",
                (instrument,),
            )
        database.close()


def test_indicator_collector_retains_pending_on_failure_and_resolves_saved_response(
    core_settings, tmp_path
):
    from datetime import UTC, datetime

    import pytest

    from thesistrace.adapters.tushare_provider import TushareSourceError
    from thesistrace.data.generation_store import HistoricalInstrumentIdentity
    from thesistrace.data.source import DataSourceError, RawSourceResponse

    initialize_core(core_settings.database_url)
    database = PostgresDatabase(core_settings.database_url)
    database.open()
    instrument = "indicator-" + uuid4().hex
    identity = HistoricalInstrumentIdentity(instrument, "000001.SZ")

    class Provider:
        failing = True

        def query_raw(self, api_name, *, params, fields):
            if self.failing:
                raise TushareSourceError("UPSTREAM_UNAVAILABLE", source_code=None)
            row = {"ts_code": "000001.SZ", "end_date": "20200331", "ann_date": "20200420", "eps": 2}
            return RawSourceResponse(
                fields=tuple(fields), items=(tuple(row.get(f) for f in fields),)
            )

    provider = Provider()
    collector = FinancialIndicatorCollector(
        database,
        tmp_path,
        TushareFinancialIndicatorProvider(provider),
        clock=lambda: datetime(2020, 5, 1, tzinfo=UTC),
    )
    request = dict(
        collection_key="collect-" + instrument,
        identity=identity,
        start_date="20190101",
        end_date="20200501",
        checked_through="2020-05-01",
        required_reports=(("2020-03-31", "2020-04-20"),),
    )
    try:
        with pytest.raises(DataSourceError):
            collector.collect(**request)
        progress = FinancialIndicatorProgressStore(database)
        assert progress.pending(instrument) == request["required_reports"]
        assert progress.reconciled_through(instrument) is None
        provider.failing = False
        completed = collector.collect(**request)
        assert completed.pending_reports == ()
        assert len(completed.observation_sha256s) == 1
        provider.failing = True
        assert collector.collect(**request) == completed
    finally:
        with database.transaction() as tx:
            tx.execute(
                "DELETE FROM data.financial_report_targets WHERE instrument_id=%s",
                (instrument,),
            )
            tx.execute(
                "DELETE FROM data.financial_indicator_reconciliation WHERE instrument_id=%s",
                (instrument,),
            )
        database.close()


def test_indicator_requirement_rejects_an_unknown_report_period(core_settings):
    import pytest

    initialize_core(core_settings.database_url)
    database = PostgresDatabase(core_settings.database_url)
    database.open()
    try:
        with pytest.raises((TypeError, ValueError)):
            FinancialIndicatorProgressStore(database).require_report(
                "invalid-period",
                report_period=None,
                announced_on="2020-04-20",
            )
    finally:
        database.close()
