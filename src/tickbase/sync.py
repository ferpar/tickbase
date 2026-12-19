"""Loading a Tracked Instrument's Daily Bars (first loads, extending history
backwards, filling the forward gap, restating), and a tracked currency's FX
Rates the same way (`sync_currency`).

Follows the job-safety rules of ADR 0001:

- **The database is the checkpoint.** `sync_instrument` recomputes its gaps
  from the stored bounds (and `tracked_instruments.loaded_since`) on every
  run, and upserts bars by (Symbol, date), so running it again, or after a
  crash, is always safe.
- **Contiguous chunks.** A gap is fetched in windows of `WINDOW_DAYS` and each
  window is committed on its own, growing outward from what is stored: a
  backward gap newest window first, a forward gap oldest window first. A crash
  between windows leaves a contiguous series, and gap detection (which only
  looks before the earliest and after the latest bar) picks up from there.
- **One loader per Symbol.** A per-Symbol Postgres advisory lock is held for
  the whole run, by the inline path of `track` and by the job alike. Whoever
  waits for it recomputes the gaps afterwards and finds nothing left to fetch.

- **Restatement is all or nothing.** Yahoo restates every earlier bar when a
  Split or a dividend happens (raw closes by Splits, adjusted closes by both;
  ADR 0002), so filling the forward gap alone would leave the stored series
  in the old basis next to new bars in the new one. When a forward window
  brings a dividend or a Split not stored yet, nothing of it is stored:
  `restate` re-fetches the whole stored range up to the end of the gap and
  replaces the stored bars and Splits in one transaction. A failure (fetch or
  write) leaves the previous series as it was, and since the forward bars
  weren't stored either, the next run sees the same gap and tries again.
  Backward gaps never restate: older bars come in the provider's current
  basis, which is the stored series' basis once restated.

- **Backing off when Yahoo throttles.** Both loaders run inside
  `throttle.guard()`: while Yahoo fetches are paused they raise
  `throttle.Throttled` without calling Yahoo, a throttle met mid-run is
  recorded and raised the same way (windows committed before it stay), and a
  run that fetched cleanly resets the backoff (`tickbase.throttle`).

- **The History Floor, one window a night.** A Tracked Instrument's `since`
  is the History Floor (`config.history_floor`), or an App's earlier date
  (`tracking.record`). A load an App asked for (`track`, inline or queued:
  `asked_since`) brings in the App's range in full and nothing older, so
  adding a Symbol stays fast. Any other run (the Nightly Run's) fills the
  forward gap first, then fetches at most one window (`WINDOW_DAYS`) of the
  backward gap, the newest, so the series deepens towards `since` one window
  a night and that night's fresh bars never wait on it. `loaded_since`
  records how deep it got. A window older than the stored series that comes
  back empty means the provider's history starts after it (the listing
  date): `loaded_since` moves straight to `since`, so the range is never
  asked for again.

Currencies follow the same rules with their own lock (`currency_lock`): the
rates are the daily closes of the `<CCY>USD=X` pair (`tickbase.fx`), and
there is nothing to restate. A currency's backward gap is loaded in one run,
not a window a night: there are few, and each is a handful of requests.

The Nightly Run (`tickbase.nightly`) queues the same `sync_instrument` job for
every Tracked Instrument, and `sync_currency` for every tracked currency, so
the forward gaps are filled every night.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

import sqlalchemy as sa
from sqlalchemy import Connection
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import OperationalError

from tickbase import db, finished_bars, fx, instruments, throttle, yahoo
from tickbase.schema import daily_bars, splits, tracked_currencies, tracked_instruments
from tickbase.yahoo import DailyBar, History, ProviderError, Split

logger = logging.getLogger(__name__)

# Each window is one Yahoo request and one commit. Five years is ~1250 bars:
# a typical first load is one or a few requests, and a crash loses at most
# one window's work.
WINDOW_DAYS = 5 * 365

# Rows per INSERT statement, well under Postgres' 65535 bind parameters.
INSERT_CHUNK_ROWS = 1000

# First key of the two-key advisory locks, so Tickbase's per-Symbol and
# per-currency locks can't collide with each other or with other advisory
# locks in the database.
SYMBOL_LOCK_NAMESPACE = 7301
CURRENCY_LOCK_NAMESPACE = 7302

Outcome = Literal["ready", "not_found", "untracked"]


class SymbolBusy(Exception):
    """Another loader held the Symbol's (or currency's) lock for longer than
    we would wait."""


class SymbolUnknown(Exception):
    """The provider said it doesn't know the Symbol (or a currency's pair),
    but the caller asked not to untrack it on that one answer (see
    `sync_instrument`)."""


@dataclass(frozen=True)
class Gaps:
    """Inclusive date ranges still to fetch (None when there is nothing), and
    the `loaded_since` the series reaches once `backward` is stored (None:
    unchanged)."""

    backward: tuple[date, date] | None
    forward: tuple[date, date] | None
    reaches: date | None


def plan_gaps(
    since: date,
    loaded_since: date | None,
    earliest: date | None,
    latest: date | None,
    today: date,
    one_window: bool = False,
) -> Gaps:
    """What a Tracked Instrument is missing, from its stored bounds.

    Backward: from `since` up to just before what is covered, where covered
    starts at the earliest stored bar, or at `loaded_since` if the provider
    was already asked further back and had nothing. Forward: after the latest
    stored bar, once the latest finished weekday is past it.

    `one_window` is the Nightly Run's pace towards the History Floor: the
    backward gap is cut to its newest `WINDOW_DAYS`, and a series loaded with
    no bars at all has none (there is nothing to deepen below).
    """
    last_finished = today - timedelta(days=1)
    known = [d for d in (earliest, loaded_since) if d is not None]
    covered = min(known) if known else None

    if covered is None:
        # Nothing stored and never loaded: the whole range is one backward gap.
        backward = (since, last_finished) if since <= last_finished else None
        if backward is not None and one_window:
            backward = _newest_window(backward)
        return Gaps(backward=backward, forward=None, reaches=backward[0] if backward else since)

    backward = (since, covered - timedelta(days=1)) if since < covered else None
    reaches: date | None = since
    if backward is not None and one_window:
        if earliest is None:
            backward, reaches = None, None
        else:
            backward = _newest_window(backward)
    if backward is not None:
        reaches = backward[0]
    if latest is None:
        # Loaded before but the provider had no bars: ask again from where
        # the last load started.
        start = covered
    elif latest < finished_bars.last_weekday_before(today):
        start = latest + timedelta(days=1)
    else:
        start = None
    forward = (start, last_finished) if start is not None and start <= last_finished else None
    return Gaps(backward=backward, forward=forward, reaches=reaches)


def _newest_window(gap: tuple[date, date]) -> tuple[date, date]:
    return (max(gap[0], gap[1] - timedelta(days=WINDOW_DAYS - 1)), gap[1])


def windows(start: date, end: date, newest_first: bool, size_days: int | None = None) -> list[tuple[date, date]]:
    """Split `start`..`end` (inclusive) into consecutive windows, ordered to
    grow outward from what is stored: newest first for a backward gap."""
    size = timedelta(days=size_days or WINDOW_DAYS)
    out = []
    if newest_first:
        hi = end
        while hi >= start:
            lo = max(start, hi - size + timedelta(days=1))
            out.append((lo, hi))
            hi = lo - timedelta(days=1)
    else:
        lo = start
        while lo <= end:
            hi = min(end, lo + size - timedelta(days=1))
            out.append((lo, hi))
            lo = hi + timedelta(days=1)
    return out


def _bar_rows(symbol: str, bars: list[DailyBar]) -> list[dict]:
    return [
        {
            "symbol": symbol,
            "date": b.date,
            "open": b.open,
            "high": b.high,
            "low": b.low,
            "close": b.close,
            "adj_close": b.adj_close,
            "volume": b.volume,
        }
        for b in bars
    ]


def _chunks(rows: list[dict]) -> Iterator[list[dict]]:
    for i in range(0, len(rows), INSERT_CHUNK_ROWS):
        yield rows[i : i + INSERT_CHUNK_ROWS]


def upsert_bars(conn: Connection, symbol: str, bars: list[DailyBar]) -> int:
    """Insert or overwrite bars by (Symbol, date). Not committed."""
    rows = _bar_rows(symbol, bars)
    for chunk in _chunks(rows):
        stmt = pg_insert(daily_bars).values(chunk)
        conn.execute(
            stmt.on_conflict_do_update(
                index_elements=[daily_bars.c.symbol, daily_bars.c.date],
                set_={c: stmt.excluded[c] for c in ("open", "high", "low", "close", "adj_close", "volume")},
            )
        )
    return len(rows)


def upsert_splits(conn: Connection, symbol: str, found: list[Split]) -> int:
    """Insert or overwrite Splits by (Symbol, date). Not committed."""
    if not found:
        return 0
    stmt = pg_insert(splits).values([{"symbol": symbol, "date": s.date, "ratio": s.ratio} for s in found])
    conn.execute(
        stmt.on_conflict_do_update(
            index_elements=[splits.c.symbol, splits.c.date], set_={"ratio": stmt.excluded.ratio}
        )
    )
    return len(found)


def store_history(conn: Connection, symbol: str, history: History) -> int:
    """Upsert a fetch's bars and Splits. Not committed."""
    upsert_splits(conn, symbol, history.splits)
    return upsert_bars(conn, symbol, history.bars)


def stored_bounds(conn: Connection, symbol: str) -> tuple[date | None, date | None]:
    row = conn.execute(
        sa.select(sa.func.min(daily_bars.c.date), sa.func.max(daily_bars.c.date)).where(
            daily_bars.c.symbol == symbol
        )
    ).one()
    return row[0], row[1]


@contextmanager
def advisory_lock(conn: Connection, namespace: int, key: str, timeout_seconds: float) -> Iterator[None]:
    """Hold the advisory lock (`namespace`, `key`) on `conn`, waiting up to
    the timeout; raises `SymbolBusy` past it.

    A session-level lock, so it survives the commits made while loading. If
    it can't be released cleanly the connection is discarded, which releases
    it (a lock must never go back to the pool).
    """
    lock_args = {"ns": namespace, "key": key}
    try:
        conn.execute(
            sa.text("SELECT set_config('lock_timeout', :ms, true)"),
            {"ms": str(max(1, int(timeout_seconds * 1000)))},
        )
        conn.execute(sa.text("SELECT pg_advisory_lock(:ns, hashtext(:key))"), lock_args)
        conn.commit()
    except OperationalError as exc:
        conn.rollback()
        if getattr(exc.orig, "sqlstate", None) == "55P03":  # lock_not_available
            raise SymbolBusy(key) from exc
        raise
    try:
        yield
    finally:
        try:
            conn.rollback()
            conn.execute(sa.text("SELECT pg_advisory_unlock(:ns, hashtext(:key))"), lock_args)
            conn.commit()
        except Exception:
            logger.exception("Could not release the lock for %s; discarding the connection", key)
            conn.invalidate()


def symbol_lock(conn: Connection, symbol: str, timeout_seconds: float):
    """The Symbol's advisory lock (see `advisory_lock`)."""
    return advisory_lock(conn, SYMBOL_LOCK_NAMESPACE, symbol, timeout_seconds)


def currency_lock(conn: Connection, currency: str, timeout_seconds: float):
    """The tracked currency's advisory lock (see `advisory_lock`)."""
    return advisory_lock(conn, CURRENCY_LOCK_NAMESPACE, currency, timeout_seconds)


def _fill_backward(conn: Connection, symbol: str, gap: tuple[date, date]) -> int:
    stored = 0
    for start, end in windows(gap[0], gap[1], newest_first=True):
        # No transaction is open during the provider call.
        history = yahoo.fetch_history(symbol, start, end)
        stored += store_history(conn, symbol, history)
        conn.commit()
    return stored


def needs_restatement(conn: Connection, symbol: str, history: History) -> bool:
    """Whether newly fetched bars restate the stored ones: they bring a
    dividend, or a Split not stored yet (or stored with another ratio)."""
    if history.dividends:
        return True
    if not history.splits:
        return False
    stored = dict(
        conn.execute(
            sa.select(splits.c.date, splits.c.ratio).where(
                splits.c.symbol == symbol, splits.c.date.in_([s.date for s in history.splits])
            )
        ).all()
    )
    return any(stored.get(s.date) != s.ratio for s in history.splits)


def _insert_bars(conn: Connection, rows: list[dict]) -> None:
    conn.execute(sa.insert(daily_bars), rows)


def restate(conn: Connection, symbol: str, end: date) -> int:
    """Re-fetch the Symbol's whole stored range up to `end` and replace the
    stored bars and Splits with it, in one transaction (ADR 0001, 0002).

    The fetch happens before the transaction opens. It must cover the stored
    range (from its earliest to its latest bar), or the replacement would
    lose history: if it doesn't, nothing is written and `ProviderError` is
    raised, as for any failed fetch. Any failure leaves the stored series as
    it was. Returns the number of bars stored.
    """
    earliest, latest = stored_bounds(conn, symbol)
    conn.commit()
    if earliest is None:
        return 0
    history = yahoo.fetch_history(symbol, earliest, end)
    if not history.bars or history.bars[0].date > earliest or history.bars[-1].date < latest:
        raise ProviderError(
            f"restatement fetch for {symbol} doesn't cover the stored range {earliest}..{latest}"
        )
    try:
        conn.execute(sa.delete(daily_bars).where(daily_bars.c.symbol == symbol, daily_bars.c.date >= earliest))
        conn.execute(
            sa.delete(splits).where(splits.c.symbol == symbol, splits.c.date >= earliest, splits.c.date <= end)
        )
        upsert_splits(conn, symbol, history.splits)
        for chunk in _chunks(_bar_rows(symbol, history.bars)):
            _insert_bars(conn, chunk)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return len(history.bars)


def _fill_forward(conn: Connection, symbol: str, gap: tuple[date, date]) -> int:
    # Nothing stored yet (the provider had no bars so far): nothing to restate.
    has_bars = stored_bounds(conn, symbol)[0] is not None
    conn.commit()
    stored = 0
    for start, end in windows(gap[0], gap[1], newest_first=False):
        # No transaction is open during the provider call.
        history = yahoo.fetch_history(symbol, start, end)
        if (has_bars or stored) and needs_restatement(conn, symbol, history):
            conn.commit()
            logger.info("%s: new Split or dividend; restating the stored series", symbol)
            # Covers this window and the rest of the gap.
            return stored + restate(conn, symbol, gap[1])
        stored += store_history(conn, symbol, history)
        conn.commit()
    return stored


def sync_instrument(
    symbol: str, lock_timeout_seconds: float, untrack_unknown: bool = True, asked_since: date | None = None
) -> Outcome:
    """Bring a Tracked Instrument's stored history in line with its tracking.

    Loads its facts if they aren't stored and tracks its currency from its
    `since` (`fx.track`; the caller queues that currency's load), fills the
    forward gap up to the last finished session (restating the whole stored
    series instead when it brings a new Split or a dividend), then the
    backward gap. With `asked_since` (a load `track` asked for), the backward
    gap is the App's range, down to `asked_since`, in full; without (the
    Nightly Run), it is at most one window deeper towards `since` (the
    History Floor; see the module docstring). Returns `untracked` if nothing
    tracks it. Raises `SymbolBusy` if another loader
    holds it past the timeout, and `yahoo.ProviderError` if a fetch fails;
    whatever was committed before stays, and a rerun resumes from it. While
    Yahoo is throttling Tickbase it raises `throttle.Throttled` (a
    `ProviderError`): before any call during a pause, or when a call meets a
    throttle (recorded, see `tickbase.throttle`). A run that fetched cleanly
    resets the backoff.

    The provider not knowing the Symbol is only ever asked about while its
    facts aren't stored (a Symbol with facts is never untracked here). Then,
    with `untrack_unknown`, it stops tracking it and returns `not_found`;
    without, it raises `SymbolUnknown` and changes nothing. Yahoo sometimes
    answers a real Symbol with empty facts, so a job passes False until its
    last attempt: one empty answer never untracks a Symbol.
    """
    with throttle.guard(), db.engine().connect() as conn, symbol_lock(conn, symbol, lock_timeout_seconds):
        tracked = conn.execute(
            sa.select(tracked_instruments.c.since, tracked_instruments.c.loaded_since).where(
                tracked_instruments.c.symbol == symbol
            )
        ).first()
        known = instruments.has_facts(conn, symbol)
        conn.commit()
        if tracked is None:
            return "untracked"

        if not known:
            facts = yahoo.fetch_facts(symbol)
            if facts is None:
                if not untrack_unknown:
                    raise SymbolUnknown(symbol)
                logger.info("Provider doesn't know %s; no longer tracking it", symbol)
                conn.execute(sa.delete(tracked_instruments).where(tracked_instruments.c.symbol == symbol))
                conn.commit()
                return "not_found"
            instruments.store_facts(conn, facts)
            conn.commit()

        # Its currency's FX Rates are kept from the same `since`.
        fx.track(conn, fx.instrument_currencies(conn, [symbol]), tracked.since)
        conn.commit()

        earliest, latest = stored_bounds(conn, symbol)
        conn.commit()
        deepening = asked_since is None
        gaps = plan_gaps(
            tracked.since if deepening else asked_since,
            tracked.loaded_since,
            earliest,
            latest,
            finished_bars.today(),
            one_window=deepening,
        )

        # Forward first: tonight's bars never wait on a backward fetch.
        if gaps.forward is not None:
            stored = _fill_forward(conn, symbol, gaps.forward)
            logger.info("%s: %d bars stored up to %s", symbol, stored, gaps.forward[1])

        reaches = gaps.reaches
        if gaps.backward is not None:
            stored = _fill_backward(conn, symbol, gaps.backward)
            logger.info("%s: %d bars stored back to %s", symbol, stored, gaps.backward[0])
            if deepening and stored == 0 and earliest is not None:
                # A whole window just older than the stored series is empty:
                # the provider's history starts after it (the listing date).
                # Nothing older to ask for, now or on later nights.
                logger.info("%s: no bars before %s; history starts there", symbol, earliest)
                reaches = tracked.since
        # Every bar the provider has from `reaches` up is now stored. Only
        # ever moves earlier: a track that lowered `since` meanwhile leaves a
        # new backward gap for its own job.
        if reaches is not None:
            conn.execute(
                sa.update(tracked_instruments)
                .where(
                    tracked_instruments.c.symbol == symbol,
                    sa.or_(
                        tracked_instruments.c.loaded_since.is_(None),
                        tracked_instruments.c.loaded_since > reaches,
                    ),
                )
                .values(loaded_since=reaches)
            )
            conn.commit()

        if not known or gaps.backward is not None or gaps.forward is not None:
            throttle.clear()  # it fetched from Yahoo cleanly
        return "ready"


def sync_currency(currency: str, lock_timeout_seconds: float, untrack_unknown: bool = True) -> Outcome:
    """Bring a tracked currency's stored FX Rates in line with its tracking:
    the same gaps as an Instrument (`plan_gaps`, finished sessions only, in
    windows committed one by one), from its `<CCY>USD=X` pair's daily closes.

    Returns `untracked` if nothing tracks it. Before its first load, a pair
    the provider doesn't know is handled like an unknown Symbol: with
    `untrack_unknown` it stops being tracked (`not_found`), without it
    `SymbolUnknown` is raised. Raises `SymbolBusy`, `yahoo.ProviderError`
    and `throttle.Throttled` like `sync_instrument`; whatever was committed
    stays.
    """
    pair = fx.pair_symbol(currency)
    with throttle.guard(), db.engine().connect() as conn, currency_lock(conn, currency, lock_timeout_seconds):
        tracked = conn.execute(
            sa.select(tracked_currencies.c.since, tracked_currencies.c.loaded_since).where(
                tracked_currencies.c.currency == currency
            )
        ).first()
        earliest, latest = fx.stored_bounds(conn, currency)
        conn.commit()
        if tracked is None:
            return "untracked"

        if tracked.loaded_since is None and earliest is None and yahoo.fetch_facts(pair) is None:
            if not untrack_unknown:
                raise SymbolUnknown(pair)
            logger.info("Provider doesn't know %s; no longer tracking %s", pair, currency)
            conn.execute(sa.delete(tracked_currencies).where(tracked_currencies.c.currency == currency))
            conn.commit()
            return "not_found"

        gaps = plan_gaps(tracked.since, tracked.loaded_since, earliest, latest, finished_bars.today())
        if gaps.backward is not None:
            for start, end in windows(gaps.backward[0], gaps.backward[1], newest_first=True):
                fx.upsert_rates(conn, currency, yahoo.fetch_history(pair, start, end).bars)
                conn.commit()
        conn.execute(
            sa.update(tracked_currencies)
            .where(
                tracked_currencies.c.currency == currency,
                sa.or_(
                    tracked_currencies.c.loaded_since.is_(None),
                    tracked_currencies.c.loaded_since > tracked.since,
                ),
            )
            .values(loaded_since=tracked.since)
        )
        conn.commit()
        if gaps.forward is not None:
            for start, end in windows(gaps.forward[0], gaps.forward[1], newest_first=False):
                fx.upsert_rates(conn, currency, yahoo.fetch_history(pair, start, end).bars)
                conn.commit()
        if gaps.backward is not None or gaps.forward is not None:
            throttle.clear()  # it fetched from Yahoo cleanly
        return "ready"
