"""Frozen 0017 settlement of a position increased on the final day."""

from test_manual_strategy_ledger import SESSIONS, A, B, _alpha_matrix, _canonical, _run

from thesistrace.migrations.archived_settlement import _verified_buy_quantities
from thesistrace.research_kernel.strategy_events import strategy_event_rows


def test_signed_children_preserve_sellable_shares_when_fill_precision_changes():
    prices = {
        SESSIONS[0]: {A: "200", B: "200"},
        SESSIONS[1]: {A: "200", B: "200"},
        SESSIONS[2]: {A: ("10", "200.2"), B: ("10", "199.8")},
        SESSIONS[3]: {A: ("10", "200.2"), B: ("10", "199.8")},
    }
    signals = _alpha_matrix({day: ((A, 2), (B, 1)) for day in SESSIONS})
    strategy = _run(_canonical(opens=prices), signals, holdings_count=2)
    events = strategy_event_rows(strategy, sessions=SESSIONS)

    def replay():
        yield events, SESSIONS

    # Original child-order Parquet, independently produced with the 0017 kernel c910ce8a6.
    signed = "f37cc9ee9c29b74eea26260a3da1ee1628497b69a3a77a38bc0d86873754585d"
    bought = _verified_buy_quantities([signed], SESSIONS[2], replay())
    assert bought == {B: 1600}
    assert 26500 - bought[B] == 24900
    assert _verified_buy_quantities(["0" * 64], SESSIONS[2], replay()) is None
    assert _verified_buy_quantities([signed, signed], SESSIONS[2], replay()) is None
