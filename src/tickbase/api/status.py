"""GET /v1/status: health, open to all; plus the Nightly Run's state for Apps.

Without a valid App key it reveals nothing beyond the version and whether the
queue is reachable, so Docker and Coolify health checks need no key. With
one, it adds `nightly` (the last run, failed Symbols, Stale Instruments),
which reveals what Apps track and so stays behind the key (see README), and
`yahoo`, whether Tickbase is backing off because Yahoo throttles it (its
last error names a Symbol, so it stays behind the key too).
"""

import asyncio
import logging
from datetime import datetime
from typing import Literal

from fastapi import APIRouter
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from tickbase import __version__, finished_bars, nightly, throttle
from tickbase.auth import OptionalApp
from tickbase.queue import app as queue_app

logger = logging.getLogger(__name__)
router = APIRouter()

QUEUE_CHECK_TIMEOUT_SECONDS = 3


class LastRunOut(BaseModel):
    started_at: datetime
    # When its last job ended; null while any is still queued or retrying.
    finished_at: datetime | None
    # Jobs this run queued, and how they ended so far.
    queued: int
    succeeded: int
    failed: int
    pending: int
    # Tracked Instruments whose job was already waiting in the queue.
    already_queued: int
    # Stale Instruments not due for their weekly check.
    stale_skipped: int


class FailedSymbolOut(BaseModel):
    error: str | None
    failed_at: datetime | None


class NightlyOut(BaseModel):
    last_run: LastRunOut | None
    # Tracked Symbols whose latest nightly sync ended failed (retries spent).
    failed: dict[str, FailedSymbolOut]
    # Stale Instruments: no new Daily Bars for about 10 trading days.
    stale: list[str]
    # Tracked currencies whose latest nightly sync ended failed.
    failed_currencies: dict[str, FailedSymbolOut]


class YahooOut(BaseModel):
    # True while Yahoo fetches are paused because Yahoo throttled Tickbase.
    backing_off: bool
    paused_until: datetime | None
    # Throttles in a row (each doubles the pause, up to 2 h); 0 once a clean
    # fetch reset the backoff.
    throttles: int
    first_throttled_at: datetime | None
    # The latest throttle ever seen, kept after a reset.
    last_throttled_at: datetime | None
    last_error: str | None


class StatusResponse(BaseModel):
    status: Literal["ok", "degraded"]
    version: str
    # ok: the database answers and the queue's tables exist.
    queue: Literal["ok", "unavailable"]
    # Only with a valid App key (and null if it couldn't be read).
    nightly: NightlyOut | None = None
    yahoo: YahooOut | None = None


async def _queue_ok() -> bool:
    try:
        return await asyncio.wait_for(
            queue_app.check_connection_async(), QUEUE_CHECK_TIMEOUT_SECONDS
        )
    except Exception:
        logger.warning("Queue check failed", exc_info=True)
        return False


def _nightly() -> NightlyOut:
    report = nightly.report(finished_bars.today())
    run = report.last_run
    return NightlyOut(
        last_run=LastRunOut(**vars(run)) if run is not None else None,
        failed={f.symbol: FailedSymbolOut(error=f.error, failed_at=f.failed_at) for f in report.failed},
        stale=report.stale,
        failed_currencies={
            f.symbol: FailedSymbolOut(error=f.error, failed_at=f.failed_at) for f in report.failed_currencies
        },
    )


def _yahoo() -> YahooOut:
    state = throttle.current()
    return YahooOut(backing_off=state.paused(throttle.now()), **vars(state))


@router.get("/status", response_model=StatusResponse, response_model_exclude_unset=True)
async def get_status(caller: OptionalApp) -> StatusResponse:
    queue_ok = await _queue_ok()
    response = StatusResponse(
        status="ok" if queue_ok else "degraded",
        version=__version__,
        queue="ok" if queue_ok else "unavailable",
    )
    if caller is not None:
        try:
            response.nightly = await run_in_threadpool(_nightly)
        except Exception:
            logger.warning("Reading the Nightly Run's state failed", exc_info=True)
            response.nightly = None
        try:
            response.yahoo = await run_in_threadpool(_yahoo)
        except Exception:
            logger.warning("Reading Yahoo's throttle state failed", exc_info=True)
            response.yahoo = None
    return response
