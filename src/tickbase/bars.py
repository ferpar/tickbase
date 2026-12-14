"""Reading Daily Bars in bulk. Reads only what is stored: it never calls the
provider, so a read stays fast and a mistyped Symbol never triggers a download
(ADR 0004). Getting data stored is `track`'s job."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Literal

import sqlalchemy as sa

from tickbase import db, finished_bars, tracking
from tickbase.schema import daily_bars, tracked_instruments

Field = Literal["open", "high", "low", "close", "adj_close", "volume"]
FIELDS: tuple[Field, ...] = ("open", "high", "low", "close", "adj_close", "volume")

# untracked: no App tracks it; nothing is stored or fetched.
# pending: tracked, its first load hasn't finished (bars may be partial).
# stale: tracked, but no new bars for about 10 trading days.
# ok: tracked and loaded.
Status = Literal["ok", "pending", "stale", "untracked"]


@dataclass
class Series:
    status: Status
    dates: list[date] = field(default_factory=list)
    columns: dict[str, list] = field(default_factory=dict)


@dataclass(frozen=True)
class BarsResult:
    # The date of the last finished session included, across all Symbols.
    as_of: date | None
    series: dict[str, Series]


def query(symbols: list[str], since: date, until: date | None, fields: list[Field]) -> BarsResult:
    """Stored bars of each Symbol (already normalized) dated `since`..`until`
    (inclusive; open-ended without `until`), one list per field."""
    with db.engine().connect() as conn:
        tracked = {
            row.symbol: row
            for row in conn.execute(
                sa.select(
                    tracked_instruments.c.symbol,
                    tracked_instruments.c.since,
                    tracked_instruments.c.loaded_since,
                ).where(tracked_instruments.c.symbol.in_(symbols))
            )
        }
        known = list(tracked)
        latest: dict[str, date] = {}
        rows = []
        if known:
            latest = dict(
                conn.execute(
                    sa.select(daily_bars.c.symbol, sa.func.max(daily_bars.c.date))
                    .where(daily_bars.c.symbol.in_(known))
                    .group_by(daily_bars.c.symbol)
                ).all()
            )
            conditions = [daily_bars.c.symbol.in_(known), daily_bars.c.date >= since]
            if until is not None:
                conditions.append(daily_bars.c.date <= until)
            rows = conn.execute(
                sa.select(daily_bars.c.symbol, daily_bars.c.date, *(daily_bars.c[f] for f in fields))
                .where(*conditions)
                .order_by(daily_bars.c.symbol, daily_bars.c.date)
            ).all()

    today = finished_bars.today()
    series: dict[str, Series] = {}
    for symbol in symbols:
        row = tracked.get(symbol)
        if row is None:
            status: Status = "untracked"
        elif row.loaded_since is None:
            status = "pending"
        elif tracking.is_stale(latest.get(symbol), row.since, today):
            status = "stale"
        else:
            status = "ok"
        series[symbol] = Series(status=status, columns={f: [] for f in fields})

    as_of: date | None = None
    for row in rows:
        s = series[row.symbol]
        s.dates.append(row.date)
        for i, f in enumerate(fields, start=2):
            s.columns[f].append(row[i])
        if as_of is None or row.date > as_of:
            as_of = row.date
    return BarsResult(as_of=as_of, series=series)
