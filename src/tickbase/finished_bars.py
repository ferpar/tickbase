"""Which Daily Bars are finished, so Tickbase stores only those.

Ported from AsisTrader's `services/finished_bars.py` (a separate copy, ADR 0005).

A bar fetched while its session is still open carries a provisional close, and
gap filling never revisits a stored day, so a provisional bar would stay wrong
forever. Tickbase therefore stores only finished sessions; the price of a
session in progress is only ever a Quote.

The rule: **a bar is finished once its date is before today in UTC.** Yahoo
dates a daily bar by its exchange's local date, and every regular exchange
session closes before midnight UTC of that local date (the Americas close by
~21:00 UTC, Europe and Asia-Pacific earlier). So by the time UTC reaches D+1,
the session dated D is over everywhere. The rule is conservative, not exact: a
US bar becomes storable only at 00:00 UTC rather than at the 16:00 ET close.
It ignores holidays (there is simply no bar to store) and FX's near-24h
trading (Yahoo's FX daily bars are UTC/London days, which the rule also covers).

`today()` is the single clock every sync path reads; tests stub it.
"""

from datetime import date, datetime, timedelta, timezone

import pandas as pd


def today() -> date:
    """Today's date in UTC: the first day whose bar may still be unfinished."""
    return datetime.now(timezone.utc).date()


def last_finished_day() -> date:
    """The latest date whose Daily Bar is finished: yesterday, in UTC."""
    return today() - timedelta(days=1)


def last_weekday_before(day: date) -> date:
    """The last Monday-to-Friday date strictly before `day` (holidays ignored).

    The newest bar a regular series can have once `day` begins: a series that
    reaches it has no forward gap worth fetching yet.
    """
    previous = day - timedelta(days=1)
    while previous.weekday() >= 5:
        previous -= timedelta(days=1)
    return previous


def weekdays_between(start: date, end: date) -> int:
    """Monday-to-Friday dates in (start, end]; 0 when end <= start."""
    if end <= start:
        return 0
    days = (end - start).days
    full_weeks, rest = divmod(days, 7)
    count = full_weeks * 5
    for offset in range(1, rest + 1):
        if (start + timedelta(days=full_weeks * 7 + offset)).weekday() < 5:
            count += 1
    return count


def drop_unfinished(df: pd.DataFrame, end: date) -> pd.DataFrame:
    """The rows of a yfinance frame dated on or before `end`.

    Yahoo can hand back the live bar even when the requested range stops
    before it, so a fetch trims its result rather than trusting the range.
    """
    if df is None or df.empty:
        return df
    keep = [(idx.date() if hasattr(idx, "date") else idx) <= end for idx in df.index]
    return df[keep]
