"""Quotes: the latest price of an Instrument, with the time it was taken.

Stored, never fetched while a request waits (ADR 0003). The `quotes` table
keeps each Symbol's latest Quote; `/v1/quotes` answers from it (`lookup`).

- **Hourly refresh** (`refresh_tracked`, the worker's `tasks.refresh_quotes`,
  every hour on weekdays): every Tracked Instrument's Quote, the one checked
  longest ago first. A refresh a throttle stopped goes on later with the
  ones it hadn't checked (`not_since`), never from the start: a refresh too
  big for one burst would otherwise be throttled at the same place for ever.
- **On demand**: a requested Symbol that `needs_refresh` (no stored row yet,
  or untracked and last checked over `UNTRACKED_MAX_AGE` ago) is answered
  from what is stored (`pending` if nothing) and the route queues a one-off
  refresh of it (`tasks.refresh_quote`, deduplicated per Symbol). Tracked
  Instruments are left to the hourly refresh; any other Symbol, a mistyped
  one included, is fetched at most once an hour, and only while Apps ask
  for it.
- **Fetching** (`refresh`): chunks of `QUOTE_CHUNK_SIZE`, each chunk's
  Symbols fetched in parallel threads (`yahoo.fetch_last_price`), each chunk
  inside `throttle.guard()`. While Yahoo fetches are paused it raises
  `throttle.Throttled` without calling Yahoo; a throttle met in a chunk
  stores what that chunk got, pauses Yahoo fetches and raises `Throttled`,
  so later chunks keep the Quotes they have.
- **Storing**: a price replaces the stored price, currency and `as_of`; an
  answer without a price only moves `checked_at`, so a Quote once stored
  stays (with its time) until a newer price replaces it. A failed fetch
  writes nothing, except on a one-off refresh's last attempt, which records
  the check (so a Symbol Yahoo keeps failing on is retried hourly, not on
  every request). A Symbol's first answer without a price is retried like a
  failure (yfinance reports some failed lookups as an unknown Symbol), so a
  new Symbol reads `no_price` only once its retries agree. Only a price
  resets the throttle's backoff, for the same reason, and only once the whole
  refresh got through: Yahoo answers the first chunks after any pause, so
  resetting on those would keep every pause at its shortest.
- **Currency**: the Instrument's stored facts' currency, else the one stored
  with its Quote, else Yahoo's `fast_info` (`yahoo.fetch_currency`).
- A Symbol longer than any Yahoo Symbol (`SYMBOL`) is `no_price`, never
  stored or fetched.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Literal

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from tickbase import db, throttle, yahoo
from tickbase.schema import SYMBOL, instruments, quotes, tracked_instruments
from tickbase.symbols import normalize_symbols

logger = logging.getLogger(__name__)

# Yahoo throttles bursts, so a refresh goes in sequential chunks (as
# `/v1/quotes` fetched before Quotes were stored), each chunk's Symbols in
# parallel.
QUOTE_CHUNK_SIZE = 30
QUOTE_FETCH_THREADS = 8
# An untracked Symbol asked for is refreshed again once its last check is this
# old (Apps accept a Quote about an hour old, ADR 0003).
UNTRACKED_MAX_AGE = timedelta(hours=1)

# no_price: Yahoo answered without a price (unknown, delisted, not traded yet).
# pending: no Quote is stored yet; a refresh of it is queued.
ErrorCode = Literal["no_price", "pending"]


@dataclass(frozen=True)
class Quote:
    price: float
    currency: str | None
    # When the price was taken (UTC).
    as_of: datetime


@dataclass(frozen=True)
class QuoteError:
    code: ErrorCode


QuoteResult = Quote | QuoteError


@dataclass(frozen=True)
class StoredQuote:
    price: float | None
    currency: str | None
    as_of: datetime | None
    checked_at: datetime


def now() -> datetime:
    """The current time in UTC, to the second. Tests stub it."""
    return datetime.now(timezone.utc).replace(microsecond=0)


def needs_refresh(stored: StoredQuote | None, tracked: bool, at: datetime) -> bool:
    """Whether a Symbol asked for at `at` needs a one-off refresh: it has no
    stored row, or it isn't tracked (so the hourly refresh skips it) and was
    last checked `UNTRACKED_MAX_AGE` ago or more."""
    if stored is None:
        return True
    return not tracked and at - stored.checked_at >= UNTRACKED_MAX_AGE


# --- reading ----------------------------------------------------------------


def _load(symbols: Sequence[str]) -> tuple[dict[str, StoredQuote], set[str]]:
    """The stored Quotes of `symbols` and which of them are tracked."""
    with db.engine().connect() as conn:
        rows = conn.execute(sa.select(quotes).where(quotes.c.symbol.in_(symbols))).all()
        tracked = set(
            conn.execute(
                sa.select(tracked_instruments.c.symbol).where(tracked_instruments.c.symbol.in_(symbols))
            ).scalars()
        )
    stored = {
        row.symbol: StoredQuote(price=row.price, currency=row.currency, as_of=row.as_of, checked_at=row.checked_at)
        for row in rows
    }
    return stored, tracked


@dataclass(frozen=True)
class Lookup:
    # Every requested Symbol (normalized, in request order): its stored Quote
    # or why there is none.
    results: dict[str, QuoteResult]
    # The Symbols to queue a one-off refresh for (`needs_refresh`).
    to_refresh: list[str]


def lookup(symbols: Sequence[str]) -> Lookup:
    """`/v1/quotes`: the stored Quote of each Symbol, never fetching. A Symbol
    with no stored row is `pending`, one Yahoo never priced `no_price`."""
    wanted = normalize_symbols(list(symbols))
    if not wanted:
        return Lookup(results={}, to_refresh=[])
    storable = [s for s in wanted if len(s) <= SYMBOL.length]
    stored, tracked = _load(storable) if storable else ({}, set())
    at = now()
    results: dict[str, QuoteResult] = {}
    for symbol in wanted:
        row = stored.get(symbol)
        if len(symbol) > SYMBOL.length:
            results[symbol] = QuoteError("no_price")
        elif row is None:
            results[symbol] = QuoteError("pending")
        elif row.price is None or row.as_of is None:
            results[symbol] = QuoteError("no_price")
        else:
            results[symbol] = Quote(price=row.price, currency=row.currency, as_of=row.as_of.astimezone(timezone.utc))
    to_refresh = [s for s in storable if needs_refresh(stored.get(s), s in tracked, at)]
    return Lookup(results=results, to_refresh=to_refresh)


# --- refreshing -------------------------------------------------------------


@dataclass
class RefreshReport:
    priced: int = 0
    # Yahoo answered without a price; a Quote already stored is kept.
    unpriced: int = 0
    # Symbol → error, for fetches that failed (not throttles); their stored
    # Quotes are kept.
    failed: dict[str, yahoo.ProviderError] = field(default_factory=dict)


def _fetch_one(symbol: str) -> float | None | yahoo.ProviderError:
    try:
        return yahoo.fetch_last_price(symbol)
    except yahoo.ProviderError as exc:
        return exc


def _fetch(symbols: list[str]) -> dict[str, float | None | yahoo.ProviderError]:
    if len(symbols) == 1:
        return {symbols[0]: _fetch_one(symbols[0])}
    with ThreadPoolExecutor(max_workers=min(QUOTE_FETCH_THREADS, len(symbols))) as pool:
        return dict(zip(symbols, pool.map(_fetch_one, symbols)))


def _currencies(symbols: list[str]) -> dict[str, str | None]:
    """Each priced Symbol's currency: stored facts', else its stored Quote's,
    else Yahoo's `fast_info` (looked up in parallel)."""
    if not symbols:
        return {}
    with db.engine().connect() as conn:
        facts = dict(
            conn.execute(
                sa.select(instruments.c.symbol, instruments.c.currency).where(
                    instruments.c.symbol.in_(symbols), instruments.c.currency.is_not(None)
                )
            ).all()
        )
        kept = dict(
            conn.execute(
                sa.select(quotes.c.symbol, quotes.c.currency).where(
                    quotes.c.symbol.in_(symbols), quotes.c.currency.is_not(None)
                )
            ).all()
        )
    known = {s: facts.get(s) or kept.get(s) for s in symbols}
    missing = [s for s, c in known.items() if c is None]
    if missing:
        with ThreadPoolExecutor(max_workers=min(QUOTE_FETCH_THREADS, len(missing))) as pool:
            known.update(zip(missing, pool.map(yahoo.fetch_currency, missing)))
    return known


def _store(prices: dict[str, float], unpriced: list[str], currencies: dict[str, str | None], at: datetime) -> None:
    with db.engine().begin() as conn:
        if prices:
            stmt = insert(quotes)
            conn.execute(
                stmt.on_conflict_do_update(
                    index_elements=[quotes.c.symbol],
                    set_={
                        "price": stmt.excluded.price,
                        "currency": stmt.excluded.currency,
                        "as_of": stmt.excluded.as_of,
                        "checked_at": stmt.excluded.checked_at,
                    },
                ),
                [
                    {"symbol": s, "price": p, "currency": currencies.get(s), "as_of": at, "checked_at": at}
                    for s, p in prices.items()
                ],
            )
        if unpriced:
            stmt = insert(quotes)
            conn.execute(
                stmt.on_conflict_do_update(
                    index_elements=[quotes.c.symbol], set_={"checked_at": stmt.excluded.checked_at}
                ),
                [{"symbol": s, "checked_at": at} for s in unpriced],
            )


def refresh(symbols: Sequence[str]) -> RefreshReport:
    """Fetch and store the Quotes of `symbols` (normalized), chunk by chunk.
    Raises `throttle.Throttled` while Yahoo fetches are paused, or once a
    chunk meets a throttle (after storing what that chunk got); the stored
    Quotes of the chunks not fetched are kept."""
    report = RefreshReport()
    for start in range(0, len(symbols), QUOTE_CHUNK_SIZE):
        chunk = list(symbols[start : start + QUOTE_CHUNK_SIZE])
        with throttle.guard():
            fetched = _fetch(chunk)
            at = now()
            prices = {s: r for s, r in fetched.items() if isinstance(r, float)}
            unpriced = [s for s, r in fetched.items() if r is None]
            _store(prices, unpriced, _currencies(list(prices)), at)
            report.priced += len(prices)
            report.unpriced += len(unpriced)
            errors = {s: r for s, r in fetched.items() if isinstance(r, yahoo.ProviderError)}
            for symbol, error in errors.items():
                if not isinstance(error, yahoo.RateLimited):
                    logger.warning("Quote refresh failed for %s: %s", symbol, error)
                    report.failed[symbol] = error
            throttled = next((e for e in errors.values() if isinstance(e, yahoo.RateLimited)), None)
            if throttled is not None:
                raise throttled
    if report.priced:
        throttle.clear()
    return report


def tracked_symbols(not_since: datetime | None = None) -> list[str]:
    """The Tracked Instruments, the ones whose Quote was checked longest ago
    first (never checked before all). With `not_since`, only those not
    checked since then."""
    t = tracked_instruments
    query = (
        sa.select(t.c.symbol)
        .select_from(t.outerjoin(quotes, quotes.c.symbol == t.c.symbol))
        .order_by(quotes.c.checked_at.asc().nulls_first(), t.c.symbol)
    )
    if not_since is not None:
        query = query.where(sa.or_(quotes.c.checked_at.is_(None), quotes.c.checked_at < not_since))
    with db.engine().connect() as conn:
        return list(conn.execute(query).scalars())


def refresh_tracked(not_since: datetime | None = None) -> RefreshReport:
    """The hourly refresh: every Tracked Instrument's Quote, or, to go on with
    a refresh a throttle stopped, those not checked since it started."""
    return refresh(tracked_symbols(not_since))


RefreshOutcome = Literal["priced", "no_price", "not_needed"]


def refresh_if_needed(symbol: str, last_attempt: bool = True) -> RefreshOutcome:
    """A one-off refresh of one requested Symbol: fetched only if it still
    `needs_refresh` (the hourly refresh, or another one-off, may have
    refreshed it since it was queued; ADR 0001: a job works out its own
    work). Raises `throttle.Throttled` while throttled.

    A failed fetch, or a new Symbol's first answer without a price, raises
    `yahoo.ProviderError` so the job retries; on the `last_attempt` it is
    recorded as checked instead (keeping any stored price), so the Symbol is
    fetched again an hour later at most."""
    stored, tracked = _load([symbol])
    row = stored.get(symbol)
    if not needs_refresh(row, symbol in tracked, now()):
        return "not_needed"
    with throttle.guard():
        result = _fetch_one(symbol)
        if isinstance(result, yahoo.RateLimited):
            raise result
    if isinstance(result, float):
        _store({symbol: result}, [], _currencies([symbol]), now())
        throttle.clear()
        return "priced"
    if last_attempt or (result is None and row is not None):
        _store({}, [symbol], {}, now())
        return "no_price"
    if result is None:
        raise yahoo.ProviderError(f"Yahoo has no price for {symbol} yet")
    raise result
