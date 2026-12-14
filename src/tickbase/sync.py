"""Loading a Tracked Instrument's Daily Bars: first loads, extending history
backwards, and filling the forward gap.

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

The Nightly Run (`tickbase.nightly`) queues the same `sync_instrument` job for
every Tracked Instrument, so the forward gap is filled every night.

Not here yet: restatement when new bars bring a Split or a dividend (ADR 0002,
tickbase#4) belongs in `_fill` for the forward gap.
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

from tickbase import db, finished_bars, instruments, yahoo
from tickbase.schema import daily_bars, splits, tracked_instruments
from tickbase.yahoo import DailyBar, History, Split

logger = logging.getLogger(__name__)

# Each window is one Yahoo request and one commit. Five years is ~1250 bars:
# a typical first load is one or a few requests, and a crash loses at most
# one window's work.
WINDOW_DAYS = 5 * 365

# Rows per INSERT statement, well under Postgres' 65535 bind parameters.
INSERT_CHUNK_ROWS = 1000

# First key of the two-key advisory lock, so Tickbase's per-Symbol locks
# can't collide with other advisory locks in the database.
SYMBOL_LOCK_NAMESPACE = 7301

Outcome = Literal["ready", "not_found", "untracked"]


class SymbolBusy(Exception):
    """Another loader held the Symbol's lock for longer than we would wait."""


class SymbolUnknown(Exception):
    """The provider said it doesn't know the Symbol, but the caller asked not
    to untrack it on that one answer (see `sync_instrument`)."""


@dataclass(frozen=True)
class Gaps:
    """Inclusive date ranges still to fetch; None when there is nothing."""

    backward: tuple[date, date] | None
    forward: tuple[date, date] | None


def plan_gaps(
    since: date,
    loaded_since: date | None,
    earliest: date | None,
    latest: date | None,
    today: date,
) -> Gaps:
    """What a Tracked Instrument is missing, from its stored bounds.

    Backward: from `since` up to just before what is covered, where covered
    starts at the earliest stored bar, or at `loaded_since` if the provider
    was already asked further back and had nothing. Forward: after the latest
    stored bar, once the latest finished weekday is past it.
    """
    last_finished = today - timedelta(days=1)
    known = [d for d in (earliest, loaded_since) if d is not None]
    covered = min(known) if known else None

    if covered is None:
        # Nothing stored and never loaded: the whole range is one backward gap.
        backward = (since, last_finished) if since <= last_finished else None
        return Gaps(backward=backward, forward=None)

    backward = (since, covered - timedelta(days=1)) if since < covered else None
    if latest is None:
        # Loaded before but the provider had no bars: ask again from where
        # the last load started.
        start = covered
    elif latest < finished_bars.last_weekday_before(today):
        start = latest + timedelta(days=1)
    else:
        start = None
    forward = (start, last_finished) if start is not None and start <= last_finished else None
    return Gaps(backward=backward, forward=forward)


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
def symbol_lock(conn: Connection, symbol: str, timeout_seconds: float) -> Iterator[None]:
    """Hold the Symbol's advisory lock on `conn`, waiting up to the timeout.

    A session-level lock, so it survives the commits made while loading. If
    it can't be released cleanly the connection is discarded, which releases
    it (a lock must never go back to the pool).
    """
    lock_args = {"ns": SYMBOL_LOCK_NAMESPACE, "symbol": symbol}
    try:
        conn.execute(
            sa.text("SELECT set_config('lock_timeout', :ms, true)"),
            {"ms": str(max(1, int(timeout_seconds * 1000)))},
        )
        conn.execute(sa.text("SELECT pg_advisory_lock(:ns, hashtext(:symbol))"), lock_args)
        conn.commit()
    except OperationalError as exc:
        conn.rollback()
        if getattr(exc.orig, "sqlstate", None) == "55P03":  # lock_not_available
            raise SymbolBusy(symbol) from exc
        raise
    try:
        yield
    finally:
        try:
            conn.rollback()
            conn.execute(sa.text("SELECT pg_advisory_unlock(:ns, hashtext(:symbol))"), lock_args)
            conn.commit()
        except Exception:
            logger.exception("Could not release the lock for %s; discarding the connection", symbol)
            conn.invalidate()


def _fill(conn: Connection, symbol: str, gap: tuple[date, date], newest_first: bool) -> int:
    stored = 0
    for start, end in windows(gap[0], gap[1], newest_first):
        # No transaction is open during the provider call.
        history = yahoo.fetch_history(symbol, start, end)
        stored += store_history(conn, symbol, history)
        conn.commit()
    return stored


def sync_instrument(symbol: str, lock_timeout_seconds: float, untrack_unknown: bool = True) -> Outcome:
    """Bring a Tracked Instrument's stored history in line with its tracking.

    Loads its facts if they aren't stored, fills the backward gap down to its
    `since`, then the forward gap up to the last finished session. Returns
    `untracked` if nothing tracks it. Raises `SymbolBusy` if another loader
    holds it past the timeout, and `yahoo.ProviderError` if a fetch fails;
    whatever was committed before stays, and a rerun resumes from it.

    The provider not knowing the Symbol is only ever asked about while its
    facts aren't stored (a Symbol with facts is never untracked here). Then,
    with `untrack_unknown`, it stops tracking it and returns `not_found`;
    without, it raises `SymbolUnknown` and changes nothing. Yahoo sometimes
    answers a real Symbol with empty facts, so a job passes False until its
    last attempt: one empty answer never untracks a Symbol.
    """
    with db.engine().connect() as conn, symbol_lock(conn, symbol, lock_timeout_seconds):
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

        earliest, latest = stored_bounds(conn, symbol)
        conn.commit()
        gaps = plan_gaps(tracked.since, tracked.loaded_since, earliest, latest, finished_bars.today())

        if gaps.backward is not None:
            stored = _fill(conn, symbol, gaps.backward, newest_first=True)
            logger.info("%s: %d bars stored back to %s", symbol, stored, gaps.backward[0])
        # Every bar the provider has from `since` up is now stored. Only ever
        # moves earlier: a track that lowered `since` meanwhile leaves a new
        # backward gap for its own job.
        conn.execute(
            sa.update(tracked_instruments)
            .where(
                tracked_instruments.c.symbol == symbol,
                sa.or_(
                    tracked_instruments.c.loaded_since.is_(None),
                    tracked_instruments.c.loaded_since > tracked.since,
                ),
            )
            .values(loaded_since=tracked.since)
        )
        conn.commit()

        if gaps.forward is not None:
            stored = _fill(conn, symbol, gaps.forward, newest_first=False)
            logger.info("%s: %d bars stored up to %s", symbol, stored, gaps.forward[1])
        return "ready"
