from thesistrace.data.financial_indicator_progress import FinancialIndicatorProgressStore


def test_report_period_resolves_even_when_supplier_publication_date_differs(indicator_database):
    database, instrument = indicator_database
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
