"""FX Rates: each currency's daily close against USD, from the provider's
`<CCY>USD=X` pair. Ported from AsisTrader's `market_data/fx` and
`services/fx_service.py` (separate copies, ADR 0005).

- **USD is the anchor**: its rate is always 1 and it is never tracked or
  fetched.
- **Sub-unit currencies** (GBp: 1 GBP = 100 GBp) have no pair of their own.
  They are tracked as their parent, and their rates are the parent's divided
  by the sub-unit factor. Codes are case-sensitive for this reason (GBp is
  pence, GBP pounds), as the provider writes them.
- **Tracking.** A currency is tracked when an App passes it to `track`, and
  automatically as a Tracked Instrument's currency, from that Instrument's
  `since`. `since` only ever moves earlier. Tracked currencies are loaded by
  the `sync_currency` job (`tickbase.sync`) and kept fresh by the Nightly Run,
  with the same gap logic as Instruments.
- **Reads** (`query`) serve stored rates only and never fetch. With
  `include_prior`, each series also carries its latest rate before the range.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Literal

import sqlalchemy as sa
from sqlalchemy import Connection
from sqlalchemy.dialects.postgresql import insert as pg_insert

from tickbase import db, finished_bars
from tickbase.schema import fx_rates, instruments, tracked_currencies
from tickbase.yahoo import DailyBar

ANCHOR = "USD"

# Sub-unit currencies as Yahoo writes them → (parent, units per parent).
# GBX is an older alias of GBp; ZAc and ILA are Johannesburg's and Tel Aviv's.
SUBUNIT_CURRENCIES: dict[str, tuple[str, float]] = {
    "GBp": ("GBP", 100.0),
    "GBX": ("GBP", 100.0),
    "ZAc": ("ZAR", 100.0),
    "ILA": ("ILS", 100.0),
}

CURRENCY_CODE = re.compile(r"^[A-Za-z]{3}$")

# ok: tracked and loaded. pending: tracked, first load not finished (rates may
# be partial). untracked: no App or Tracked Instrument tracks it.
Status = Literal["ok", "pending", "untracked"]


def is_currency_code(code: str | None) -> bool:
    return bool(code) and CURRENCY_CODE.match(code) is not None


def normalize(currency: str) -> tuple[str, float]:
    """(the currency whose pair answers for it, divisor)."""
    return SUBUNIT_CURRENCIES.get(currency, (currency, 1.0))


def pairs_for(currencies: Iterable[str]) -> list[str]:
    """The currencies with a pair that answer for `currencies`: sub-units
    mapped to their parent, USD dropped, each once, in order."""
    canonical = (normalize(c)[0] for c in currencies)
    return list(dict.fromkeys(c for c in canonical if c != ANCHOR))


def pair_symbol(currency: str) -> str:
    """The provider's Symbol for a currency against USD ('EUR' → 'EURUSD=X')."""
    return f"{currency}USD=X"


# --- tracking ---------------------------------------------------------------


def track(conn: Connection, currencies: Iterable[str], since: date) -> None:
    """Track the pairs answering for `currencies` from `since` (only ever
    earlier). Codes that aren't currency codes are ignored. Not committed."""
    pairs = sorted(pairs_for(c for c in currencies if is_currency_code(c)))
    if not pairs:
        return
    # Sorted, so concurrent calls lock rows in the same order (no deadlocks).
    stmt = pg_insert(tracked_currencies).values([{"currency": c, "since": since} for c in pairs])
    conn.execute(
        stmt.on_conflict_do_update(
            index_elements=[tracked_currencies.c.currency],
            set_={"since": sa.func.least(tracked_currencies.c.since, stmt.excluded.since)},
        )
    )


def instrument_currencies(conn: Connection, symbols: list[str]) -> list[str]:
    """The stored currencies of these Instruments."""
    if not symbols:
        return []
    return list(
        conn.execute(
            sa.select(instruments.c.currency)
            .where(instruments.c.symbol.in_(symbols), instruments.c.currency.is_not(None))
            .distinct()
        ).scalars()
    )


def needs_load(currencies: Iterable[str], symbols: Iterable[str] = ()) -> list[str]:
    """The tracked pairs answering for `currencies` and for the currencies of
    `symbols` (stored facts) whose rates aren't loaded from their `since`."""
    with db.engine().connect() as conn:
        wanted = pairs_for([*currencies, *instrument_currencies(conn, list(symbols))])
        if not wanted:
            return []
        rows = conn.execute(
            sa.select(tracked_currencies.c.currency).where(
                tracked_currencies.c.currency.in_(wanted),
                sa.or_(
                    tracked_currencies.c.loaded_since.is_(None),
                    tracked_currencies.c.since < tracked_currencies.c.loaded_since,
                ),
            )
        ).scalars()
        pending = set(rows)
    return [c for c in wanted if c in pending]


def tracked(conn: Connection) -> list[str]:
    return list(
        conn.execute(sa.select(tracked_currencies.c.currency).order_by(tracked_currencies.c.currency)).scalars()
    )


# --- storage ----------------------------------------------------------------


def upsert_rates(conn: Connection, currency: str, bars: list[DailyBar]) -> int:
    """Store a pair's daily closes as `currency`'s rates, by (currency, date).
    Not committed."""
    rows = [{"currency": currency, "date": b.date, "rate": b.close} for b in bars if b.close is not None]
    if not rows:
        return 0
    stmt = pg_insert(fx_rates).values(rows)
    conn.execute(
        stmt.on_conflict_do_update(
            index_elements=[fx_rates.c.currency, fx_rates.c.date], set_={"rate": stmt.excluded.rate}
        )
    )
    return len(rows)


def stored_bounds(conn: Connection, currency: str) -> tuple[date | None, date | None]:
    row = conn.execute(
        sa.select(sa.func.min(fx_rates.c.date), sa.func.max(fx_rates.c.date)).where(fx_rates.c.currency == currency)
    ).one()
    return row[0], row[1]


# --- reads ------------------------------------------------------------------


@dataclass
class RateSeries:
    status: Status
    dates: list[date] = field(default_factory=list)
    rates: list[float] = field(default_factory=list)


@dataclass(frozen=True)
class RatesResult:
    # The last date included across all currencies (USD aside).
    as_of: date | None
    series: dict[str, RateSeries]


def query(
    currencies: list[str], since: date, until: date | None, include_prior: bool = False
) -> RatesResult:
    """Stored daily rates of each currency dated `since`..`until` (inclusive;
    open-ended without `until`). A sub-unit currency is served from its
    parent's rates; USD is 1 on every weekday of the range up to the last
    finished day.

    With `include_prior`, each series starts with the currency's latest rate
    before `since` when one is stored (for USD, the last finished weekday
    before `since`), so a reader can look up `since` itself, and the days
    after it, even when `since` has no rate of its own (a weekend, a holiday).
    """
    pairs = pairs_for(currencies)
    with db.engine().connect() as conn:
        loaded: dict[str, date | None] = {}
        rows = []
        prior: dict[str, sa.Row] = {}
        if pairs:
            loaded = dict(
                conn.execute(
                    sa.select(tracked_currencies.c.currency, tracked_currencies.c.loaded_since).where(
                        tracked_currencies.c.currency.in_(pairs)
                    )
                ).all()
            )
        if loaded:
            conditions = [fx_rates.c.currency.in_(list(loaded)), fx_rates.c.date >= since]
            if until is not None:
                conditions.append(fx_rates.c.date <= until)
            rows = conn.execute(
                sa.select(fx_rates.c.currency, fx_rates.c.date, fx_rates.c.rate)
                .where(*conditions)
                .order_by(fx_rates.c.currency, fx_rates.c.date)
            ).all()
            if include_prior:
                prior = {row.currency: row for row in _latest_before(conn, list(loaded), since)}

    by_pair: dict[str, list] = {c: [] for c in loaded}
    for row in rows:
        by_pair[row.currency].append(row)

    series: dict[str, RateSeries] = {}
    as_of: date | None = None
    for currency in currencies:
        pair, divisor = normalize(currency)
        if pair == ANCHOR:
            end = finished_bars.last_finished_day()
            if until is not None:
                end = min(end, until)
            days = _weekdays(since, end)
            if include_prior and since > date.min + timedelta(days=7):
                days = [finished_bars.last_weekday_before(min(since, finished_bars.today())), *days]
            series[currency] = RateSeries(status="ok", dates=days, rates=[1.0 / divisor] * len(days))
            continue
        if pair not in loaded:
            series[currency] = RateSeries(status="untracked")
            continue
        found = by_pair[pair]
        if pair in prior:
            found = [prior[pair], *found]
        series[currency] = RateSeries(
            status="ok" if loaded[pair] is not None else "pending",
            dates=[r.date for r in found],
            rates=[r.rate / divisor for r in found],
        )
        if found and (as_of is None or found[-1].date > as_of):
            as_of = found[-1].date
    return RatesResult(as_of=as_of, series=series)


def _latest_before(conn: Connection, currencies: list[str], day: date) -> list[sa.Row]:
    """Each currency's latest stored rate dated before `day`, however old."""
    return list(
        conn.execute(
            sa.select(fx_rates.c.currency, fx_rates.c.date, fx_rates.c.rate)
            .distinct(fx_rates.c.currency)
            .where(fx_rates.c.currency.in_(currencies), fx_rates.c.date < day)
            .order_by(fx_rates.c.currency, fx_rates.c.date.desc())
        ).all()
    )


def _weekdays(start: date, end: date) -> list[date]:
    out, day = [], start
    while day <= end:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out
