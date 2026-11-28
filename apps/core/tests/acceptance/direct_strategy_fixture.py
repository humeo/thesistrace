SESSIONS = ("2026-08-03", "2026-08-04", "2026-08-05", "2026-08-06", "2026-08-07")
SOURCE = """from quantgrove import Decision

SETTINGS = {}


def decide(data, account, state):
    if data.session == SETTINGS.get("fail_session"):
        raise ValueError("deliberate program failure")
    state["count"] = state.get("count", 0) + 1
    output = None
    if not account._values["positions"]:
        candidate = data.candidate_details[0]["instrument_id"]
        output = {
            "reason": "enter_visible_candidate",
            "allocation": {
                "mode": "rebalance",
                "instrument_ids": [candidate],
                "relative_weights": {candidate: "1"},
                "exposure": 1.0,
            },
            "position_limits": {},
        }

    decision = output
    return None if decision is None else Decision(decision)
"""


def command(request_id, *, end=SESSIONS[2], parameters=None):
    return {
        "request_id": request_id,
        "folder_id": "folder_default",
        "name": "Direct Python",
        "research_kind": "strategy_backtest",
        "strategy_mode": "direct",
        "start_date": SESSIONS[0],
        "end_date": end,
        "universe": "top300",
        "initial_cash_cny": "100000",
        "program": {
            "source": SOURCE.replace("SETTINGS = {}", f"SETTINGS = {parameters or {}!r}"),
        },
    }
