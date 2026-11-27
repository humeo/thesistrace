from uuid import uuid4

from thesistrace._postgres import PostgresDatabase
from thesistrace.data.financial_indicator_progress import FinancialIndicatorProgressStore
from thesistrace.entrypoints.schema import initialize_core


def test_report_period_resolves_even_when_supplier_publication_date_differs(core_settings):
    initialize_core(core_settings.database_url)
    database = PostgresDatabase(core_settings.database_url)
    database.open()
    instrument = "report-" + uuid4().hex
    try:
        progress = FinancialIndicatorProgressStore(database)
        progress.require_report(instrument, report_period="2026-06-30", announced_on="2026-08-29")
        progress.record_reconciliation(
            instrument,
            checked_through="2026-09-11",
            observed_reports=(("2026-03-31", "2026-04-20"),),
            observation_sha256="a" * 64,
        )
        assert progress.pending(instrument) == (("2026-06-30", "2026-08-29"),)
        progress.record_reconciliation(
            instrument,
            checked_through="2026-09-11",
            observed_reports=(("2026-06-30", "2026-08-28"),),
            observation_sha256="b" * 64,
        )
        assert FinancialIndicatorProgressStore(database).pending(instrument) == ()
    finally:
        database.close()
