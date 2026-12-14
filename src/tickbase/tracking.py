"""Tracking: Apps tell Tickbase which Instruments (and currencies) to keep
fresh, and from when. Tracking never expires.

`record` notes the request and says which Symbols need a load: those never
loaded, and those whose `since` moved earlier than what was loaded. The api
loads the first few of them inline (`load_inline`) and queues the rest as
`sync_instrument` jobs; both take the same per-Symbol lock (see `sync`).
Currencies (asked for, or a Tracked Instrument's own, see `fx`) are loaded
by `sync_currency` jobs.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Literal

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert

from tickbase import db, finished_bars, fx, sync
from tickbase.schema import tracked_instruments
from tickbase.yahoo import ProviderError

logger = logging.getLogger(__name__)

# `track` loads this many Symbols inline, so the call returns with their
# history stored; the rest are queued. procrastinate has no result backend,
# so anything the caller needs at once is done inline (ADR 0001).
TRACK_INLINE_LIMIT = 3
# How long the inline path waits for a Symbol another loader holds (a job,
# or a concurrent `track`) before giving up and leaving it to the queue.
INLINE_LOCK_TIMEOUT_SECONDS = 30

# A Tracked Instrument is Stale after about 10 trading days with no new bars.
STALE_AFTER_TRADING_DAYS = 10

InlineOutcome = Literal["ready", "queued", "not_found"]


def _upsert_since(table: sa.Table, key: str, values: list[str], since: date):
    # Sorted, so concurrent calls lock rows in the same order (no deadlocks).
    stmt = pg_insert(table).values([{key: v, "since": since} for v in sorted(values)])
    return stmt.on_conflict_do_update(
        index_elements=[table.c[key]],
        # `since` only ever moves earlier.
        set_={"since": sa.func.least(table.c.since, stmt.excluded.since)},
    )


def record(symbols: list[str], currencies: list[str], since: date) -> list[str]:
    """Track `symbols` and `currencies` from `since`. Returns the Symbols
    (in request order) whose history isn't loaded from their `since` yet."""
    needs_load: set[str] = set()
    with db.engine().begin() as conn:
        if symbols:
            rows = conn.execute(
                _upsert_since(tracked_instruments, "symbol", symbols, since).returning(
                    tracked_instruments.c.symbol,
                    tracked_instruments.c.since,
                    tracked_instruments.c.loaded_since,
                )
            )
            needs_load = {
                row.symbol for row in rows if row.loaded_since is None or row.since < row.loaded_since
            }
        # Sub-units are tracked as their parent; USD needs no tracking.
        fx.track(conn, currencies, since)
    return [s for s in symbols if s in needs_load]


def load_inline(symbol: str) -> InlineOutcome:
    """Load a Symbol now, for a `track` call. `queued` means it couldn't be
    loaded now (the provider failed, or another loader held it too long) and
    the caller must queue it."""
    try:
        outcome = sync.sync_instrument(symbol, lock_timeout_seconds=INLINE_LOCK_TIMEOUT_SECONDS)
    except (ProviderError, sync.SymbolBusy):
        logger.warning("Inline load of %s failed; queueing it", symbol, exc_info=True)
        return "queued"
    # `untracked`: a concurrent load found the provider doesn't know it.
    return "ready" if outcome == "ready" else "not_found"


def is_stale(latest: date | None, since: date, today: date) -> bool:
    """No new Daily Bars for `STALE_AFTER_TRADING_DAYS` finished trading days
    (weekdays; holidays ignored, hence "about"), counting after the latest
    stored bar, or after `since` if there is none."""
    reference = latest if latest is not None else since
    last_finished = today - timedelta(days=1)
    return finished_bars.weekdays_between(reference, last_finished) >= STALE_AFTER_TRADING_DAYS
