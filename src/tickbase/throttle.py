"""Backing off when Yahoo throttles Tickbase (tickbase#27).

Yahoo answers "Too Many Requests" when it rate-limits (`yahoo.RateLimited`).
That says nothing about the Symbol: every call fails alike until Yahoo lets
up, so retrying at once (a job's 4 s, 16 s, ... retries) only spends the
retries and ends real Symbols `failed`. Instead Tickbase pauses all its Yahoo
syncs for a while:

- **The backoff** (`backoff`): 5 minutes after the first throttle, doubling
  with each throttle in a row, capped at 2 hours; the shape of AsisTrader's
  own Yahoo catch-up. A throttle met while the pause is still on (the api's
  inline load racing the worker) doesn't escalate it.
- **The pause is shared.** The state is one row in `provider_throttle`, so
  the worker, the api's inline loads of `track` and `/v1/status` all see it.
  A sync checks it before touching Yahoo (`guard`) and, while paused, raises
  `Throttled` without calling Yahoo.
- **A sync that meets a throttle** records it (escalating the backoff) and
  raises `Throttled`. Its job re-queues itself for the end of the pause
  instead of failing (`tickbase.tasks`), so it keeps all its retries; the
  inline path just queues the Symbol.
- **The backoff resets** once a sync has fetched from Yahoo cleanly
  (`clear`).

The pure rules (`Throttle`, `backoff`, `after_throttle`, `after_success`) are
kept apart from storage so they're tested without a database. `now()` is
the clock; tests stub it.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from tickbase import db
from tickbase.schema import provider_throttle
from tickbase.yahoo import ProviderError, RateLimited

logger = logging.getLogger(__name__)

YAHOO = "yahoo"
FIRST_BACKOFF = timedelta(minutes=5)
MAX_BACKOFF = timedelta(hours=2)


def now() -> datetime:
    """The current time in UTC."""
    return datetime.now(timezone.utc)


def backoff(throttles: int) -> timedelta:
    """How long to pause after `throttles` throttles in a row (1 or more):
    5 min, 10, 20, 40, 80, then 2 h from the 6th on."""
    if throttles < 1:
        return timedelta(0)
    # Past the cap the doubling no longer matters; bound the exponent.
    return min(FIRST_BACKOFF * 2 ** min(throttles - 1, 16), MAX_BACKOFF)


@dataclass(frozen=True)
class Throttle:
    """The provider's throttle state. `throttles` counts throttles in a row
    (0: not backing off); `paused_until` ends the current pause."""

    throttles: int = 0
    paused_until: datetime | None = None
    # When the current streak of throttles began.
    first_throttled_at: datetime | None = None
    # The latest throttle and its error; kept after a reset, for the record.
    last_throttled_at: datetime | None = None
    last_error: str | None = None

    def paused(self, at: datetime) -> bool:
        return self.paused_until is not None and self.paused_until > at


def after_throttle(state: Throttle, at: datetime, error: str) -> Throttle:
    """The state after a throttle at `at`. One met during the pause (a call
    that started before it, or another process's) doesn't escalate it."""
    if state.paused(at):
        return replace(state, last_throttled_at=at, last_error=error)
    throttles = state.throttles + 1
    return Throttle(
        throttles=throttles,
        paused_until=at + backoff(throttles),
        first_throttled_at=state.first_throttled_at if state.throttles else at,
        last_throttled_at=at,
        last_error=error,
    )


def after_success(state: Throttle) -> Throttle:
    """The state after a clean fetch: the backoff starts over."""
    return replace(state, throttles=0, paused_until=None, first_throttled_at=None)


class Throttled(ProviderError):
    """Yahoo syncs are paused until `until` because Yahoo is throttling
    Tickbase. Nothing was wrong with the Symbol: try it again after `until`."""

    def __init__(self, until: datetime):
        super().__init__(f"Yahoo is throttling Tickbase; Yahoo fetches paused until {until.isoformat()}")
        self.until = until


# --- storage ----------------------------------------------------------------


def _from_row(row) -> Throttle:
    if row is None:
        return Throttle()
    return Throttle(
        throttles=row.throttles,
        paused_until=row.paused_until,
        first_throttled_at=row.first_throttled_at,
        last_throttled_at=row.last_throttled_at,
        last_error=row.last_error,
    )


def current(provider: str = YAHOO) -> Throttle:
    """The stored state; a provider never throttled has the empty one."""
    with db.engine().connect() as conn:
        row = conn.execute(sa.select(provider_throttle).where(provider_throttle.c.provider == provider)).first()
    return _from_row(row)


def record_throttle(error: str, provider: str = YAHOO) -> Throttle:
    """Record a throttle now and return the new state. Serialized across
    processes by the row's lock, so two throttles met at once escalate once."""
    at = now()
    with db.engine().begin() as conn:
        conn.execute(insert(provider_throttle).values(provider=provider).on_conflict_do_nothing())
        row = conn.execute(
            sa.select(provider_throttle).where(provider_throttle.c.provider == provider).with_for_update()
        ).first()
        before = _from_row(row)
        state = after_throttle(before, at, error)
        conn.execute(
            sa.update(provider_throttle).where(provider_throttle.c.provider == provider).values(**vars(state))
        )
    if state.throttles != before.throttles:
        logger.warning(
            "Yahoo is throttling Tickbase (%d in a row since %s); pausing Yahoo fetches for %s, until %s: %s",
            state.throttles, state.first_throttled_at.isoformat(), backoff(state.throttles),
            state.paused_until.isoformat(), error,
        )
    return state


def clear(provider: str = YAHOO) -> None:
    """Reset the backoff after a clean fetch. Writes only when there is a
    streak to end, so the usual case is one statement that changes nothing."""
    with db.engine().begin() as conn:
        ended = conn.execute(
            sa.update(provider_throttle)
            .where(provider_throttle.c.provider == provider, provider_throttle.c.throttles > 0)
            .values(throttles=0, paused_until=None, first_throttled_at=None)
            .returning(provider_throttle.c.provider)
        ).first()
    if ended is not None:
        logger.info("Yahoo answered again; backoff reset")


@contextmanager
def guard() -> Iterator[None]:
    """Around a sync's (or a Quote refresh's) Yahoo calls: raises `Throttled` without entering while
    Yahoo fetches are paused, and turns a throttle met inside
    (`yahoo.RateLimited`) into a recorded one and `Throttled`. Resetting is
    the caller's (`clear`), since only it knows whether it fetched."""
    state = current()
    if state.paused(now()):
        raise Throttled(state.paused_until)
    try:
        yield
    except RateLimited as exc:
        state = record_throttle(str(exc))
        raise Throttled(state.paused_until) from exc
