"""Trading sessions for the daily mainland equity market."""

from bisect import bisect_left
from datetime import date
from functools import cache


@cache
def exchange_sessions() -> tuple[date, ...]:
    """The published Shanghai calendar can outlast the last observed market price."""
    from exchange_calendars import get_calendar
    from exchange_calendars.exchange_calendar_xshg import XSHGExchangeCalendar

    calendar = get_calendar(
        "XSHG", start=XSHGExchangeCalendar.bound_min(), end=XSHGExchangeCalendar.bound_max()
    )
    return tuple(calendar.sessions.date)


def previous_exchange_session(session: date) -> date | None:
    days = exchange_sessions()
    index = bisect_left(days, session)
    if 0 < index < len(days) and days[index] == session:
        return days[index - 1]
    return None
