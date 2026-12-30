"""Background tasks run by the worker: `sync_instrument`, the per-Symbol
history load that `track` and the Nightly Run queue; `sync_currency`, the
same for a tracked currency's FX Rates; `nightly_sync`, the Nightly Run's
fan-out; `refresh_quotes` and `refresh_quote`, the hourly and one-off Quote
refreshes; and queue maintenance. Also `track_and_load`, what `track` does
(record, load the first few inline, queue the rest), shared by the api and
the seed command.
"""

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from procrastinate import JobContext
from procrastinate.exceptions import AlreadyEnqueued
from procrastinate.jobs import Job

from tickbase import finished_bars, fx, identifiers, nightly, quotes, sync, throttle, tracking
from tickbase.queue import DEFAULT_RETRY, app

logger = logging.getLogger(__name__)

# Finished jobs are kept this long for inspection, then deleted. Failed jobs are
# kept until someone looks at them.
FINISHED_JOB_RETENTION_HOURS = 7 * 24


@app.periodic(cron="*/10 * * * *")
@app.task(queueing_lock="retry_stalled_jobs")
async def retry_stalled_jobs(timestamp: int) -> int:
    """Re-queue jobs left `doing` by a worker that stopped sending heartbeats.

    A worker killed mid-job (OOM, redeploy) leaves its job `doing` forever;
    procrastinate does not reclaim it on its own. Re-running is safe because
    every job works out its own gaps (ADR 0001).
    """
    stalled = await app.job_manager.get_stalled_jobs()
    for job in stalled:
        logger.warning("Re-queueing stalled job %s (%s)", job.id, job.task_name)
        await app.job_manager.retry_job(job)
    return len(stalled)


@app.periodic(cron="30 3 * * *")
@app.task(queueing_lock="prune_finished_jobs")
async def prune_finished_jobs(timestamp: int) -> None:
    """Delete succeeded jobs older than the retention window."""
    await app.job_manager.delete_old_jobs(nb_hours=FINISHED_JOB_RETENTION_HOURS)


# How long a job waits for a Symbol another loader holds (usually the inline
# path of `track`) before failing; the retry tries again later.
SYNC_LOCK_TIMEOUT_SECONDS = 5 * 60


def is_last_attempt(job: Job) -> bool:
    """Whether a failure of this run of a `DEFAULT_RETRY` job ends it `failed`
    (procrastinate counts `attempts` from 0 and stops at `max_attempts`)."""
    return DEFAULT_RETRY.max_attempts is not None and job.attempts >= DEFAULT_RETRY.max_attempts


# What a sync job returns when Yahoo is throttling Tickbase and it re-queued
# itself for the end of the pause (never recorded as a Nightly Run outcome:
# the re-queued job records its own).
THROTTLED = "throttled"

Requeue = Callable[[str, int | None, datetime], Awaitable[bool]]


async def _run_sync(
    context: JobContext, load, key: str, run_id: int | None, kind: str, requeue: Requeue
) -> str:
    """Run a blocking loader (`sync.sync_instrument` or `sync.sync_currency`)
    off the event loop, recording a Nightly Run job's outcome, `failed` once
    its retries are spent. The provider not knowing it is acted on only on
    the last attempt.

    While Yahoo is throttling Tickbase (`throttle.Throttled`), the job
    doesn't fail or spend a retry: it re-queues itself (`requeue`, same
    arguments and queueing lock) for the end of the pause and ends. A retry
    would count an attempt, and the last attempt untracks a Symbol Yahoo
    doesn't know, so a throttle must not use them up; the new job starts
    with all its attempts and, like any job, recomputes its gaps (ADR 0001).
    """
    last_attempt = is_last_attempt(context.job)
    try:
        outcome = await asyncio.to_thread(
            load, key, lock_timeout_seconds=SYNC_LOCK_TIMEOUT_SECONDS, untrack_unknown=last_attempt
        )
    except throttle.Throttled as exc:
        requeued = await requeue(key, run_id, exc.until)
        logger.info(
            "%s: Yahoo fetches paused until %s; %s", key, exc.until.isoformat(),
            "re-queued for then" if requeued else "a job for it is already waiting",
        )
        return THROTTLED
    except Exception as exc:
        if run_id is not None and last_attempt:
            await asyncio.to_thread(
                nightly.record_outcome, run_id, key, nightly.FAILED, f"{type(exc).__name__}: {exc}", kind
            )
        raise
    if run_id is not None:
        await asyncio.to_thread(nightly.record_outcome, run_id, key, outcome, None, kind)
    return outcome


@app.task(retry=DEFAULT_RETRY, pass_context=True)
async def sync_instrument(
    context: JobContext, symbol: str, run_id: int | None = None, asked_since: str | None = None
) -> str:
    """Load a Tracked Instrument's missing history (first load, backward
    extension, forward gap, restatement). Queued by `track` and by the Nightly
    Run (`run_id`) with a per-Symbol queueing lock (`queueing_lock_for`), so a
    Symbol is queued at most once at a time.

    A job `track` queued carries the App's date (`asked_since`, ISO) and loads
    that range in full; a Nightly Run job fills the forward gap and deepens
    the series at most one window towards the History Floor (`tickbase.sync`).

    Safe to repeat or to kill midway: it recomputes its gaps from what is
    stored and commits in contiguous windows (see `tickbase.sync`).

    A Symbol the provider says it doesn't know is untracked only on the last
    attempt; before that the job fails and retries, so one empty answer from
    Yahoo never untracks a real Symbol. A Nightly Run job records its outcome,
    including `failed` once its retries are spent. Once loaded, its currency
    (tracked from the same `since`) is queued for a load if it needs one.
    While Yahoo is throttling Tickbase it re-queues itself for the end of the
    pause instead of failing (`_run_sync`), with the same arguments.
    """
    asked = date.fromisoformat(asked_since) if asked_since is not None else None
    outcome = await _run_sync(
        context,
        functools.partial(sync.sync_instrument, asked_since=asked),
        symbol,
        run_id,
        nightly.INSTRUMENT,
        functools.partial(queue_sync, asked_since=asked),
    )
    if outcome == "ready":
        await queue_currency_loads(symbols=[symbol])
    return outcome


@app.task(retry=DEFAULT_RETRY, pass_context=True)
async def sync_currency(context: JobContext, currency: str, run_id: int | None = None) -> str:
    """Load a tracked currency's missing FX Rates, like `sync_instrument`
    (same gaps, retries and outcomes). Queued by `track`, by a
    `sync_instrument` job for its Instrument's currency, and by the Nightly
    Run, with a per-currency queueing lock."""
    return await _run_sync(context, sync.sync_currency, currency, run_id, nightly.CURRENCY, queue_currency_sync)


def queueing_lock_for(symbol: str) -> str:
    return f"sync_instrument:{symbol}"


def currency_queueing_lock_for(currency: str) -> str:
    return f"sync_currency:{currency}"


async def queue_sync(
    symbol: str, run_id: int | None = None, at: datetime | None = None, asked_since: date | None = None
) -> bool:
    """Queue `sync_instrument` for a Symbol (to run from `at`, if given; to
    load an App's range from `asked_since`, if given), unless one is already
    waiting. Returns whether it was queued.

    A job already waiting keeps its own arguments: a Nightly Run job waiting
    when `track` asks for an earlier range deepens one window a night instead
    of loading that range at once (a rare overlap; the next `track` of the
    Symbol loads it inline)."""
    args: dict = {"symbol": symbol}
    if run_id is not None:
        args["run_id"] = run_id
    if asked_since is not None:
        args["asked_since"] = asked_since.isoformat()
    try:
        await sync_instrument.configure(queueing_lock=queueing_lock_for(symbol), schedule_at=at).defer_async(**args)
    except AlreadyEnqueued:
        return False
    return True


async def queue_currency_sync(currency: str, run_id: int | None = None, at: datetime | None = None) -> bool:
    """Queue `sync_currency` for a tracked currency (to run from `at`, if
    given), unless one is already waiting. Returns whether it was queued."""
    args = {"currency": currency} if run_id is None else {"currency": currency, "run_id": run_id}
    try:
        await sync_currency.configure(
            queueing_lock=currency_queueing_lock_for(currency), schedule_at=at
        ).defer_async(**args)
    except AlreadyEnqueued:
        return False
    return True


async def queue_currency_loads(currencies: Sequence[str] = (), symbols: Sequence[str] = ()) -> list[str]:
    """Queue a load for each tracked currency answering for `currencies` and
    for the stored currencies of `symbols` whose FX Rates aren't loaded from
    their `since` yet. Returns those currencies."""
    pending = await asyncio.to_thread(fx.needs_load, list(currencies), list(symbols))
    for currency in pending:
        await queue_currency_sync(currency)
    return pending


@app.periodic(cron=nightly.NIGHTLY_CRON)
@app.task(queueing_lock="nightly_sync")
async def nightly_sync(timestamp: int | None = None) -> int:
    """The Nightly Run: queue one `sync_instrument` job per due Tracked
    Instrument and one `sync_currency` job per tracked currency (see
    `tickbase.nightly`). Returns the number queued.

    Periodic at 05:00 UTC, Tuesday to Saturday; also deferrable by hand
    (README, Operations). Running it again queues no duplicates: the
    per-Symbol (and per-currency) queueing lock turns away those still
    waiting in the queue.
    """
    plan = await asyncio.to_thread(nightly.start_run, finished_bars.today())
    queued: list[str] = []
    for symbol in plan.due:
        if await queue_sync(symbol, run_id=plan.run_id):
            queued.append(symbol)
    queued_currencies: list[str] = []
    for currency in plan.currencies:
        if await queue_currency_sync(currency, run_id=plan.run_id):
            queued_currencies.append(currency)
    already_queued = len(plan.due) + len(plan.currencies) - len(queued) - len(queued_currencies)
    await asyncio.to_thread(nightly.record_queued, plan.run_id, queued, already_queued, queued_currencies)
    logger.info(
        "Nightly run %d: queued %d Instruments and %d currencies, already queued %d, Stale not due %d",
        plan.run_id, len(queued), len(queued_currencies), already_queued, plan.stale_skipped,
    )
    return len(queued) + len(queued_currencies)


# --- quotes -----------------------------------------------------------------


# Minute 50 of every hour, Monday to Friday (UTC): all day, with no exchange
# calendar (outside its session a Symbol's latest price is its close; ADR
# 0003). Away from the Nightly Run's fan-out at 05:00 and the identifier run
# at 05:30, and the 04:50 run is done before the Nightly Run starts.
QUOTES_CRON = "50 * * * 1-5"
# Quote refreshes run before waiting sync jobs (default priority 0), so the
# Nightly Run's hundreds of jobs don't hold back the hourly refresh or a new
# Symbol's first Quote. The worker runs one job at a time, so they never run
# alongside a sync.
QUOTES_PRIORITY = 10
# Except the rest of a full refresh a throttle stopped: it waits behind the
# sync jobs. They all wait for the same pause to end, so going first again it
# could use up what Yahoo allows and leave them paused, every time.
QUOTES_RESUME_PRIORITY = -10


@app.periodic(cron=QUOTES_CRON)
@app.task(queueing_lock="refresh_quotes", lock="refresh_quotes", priority=QUOTES_PRIORITY)
async def refresh_quotes(timestamp: int | None = None, started_at: str | None = None) -> str:
    """The hourly Quote refresh: every Tracked Instrument's Quote, stored
    with the time it was taken (`quotes.refresh_tracked`). Also deferrable by
    hand (README). The queueing lock keeps one waiting at most and the lock
    keeps two from running at once.

    While Yahoo is throttling Tickbase it stops (the Quotes not refreshed
    keep their stored ones) and re-queues itself for the end of the pause,
    behind the waiting sync jobs (`QUOTES_RESUME_PRIORITY`), to go on with
    the Quotes not checked since the refresh began (`started_at`, ISO);
    the hourly runs due meanwhile find it waiting and add nothing. No
    retries: a Symbol whose fetch fails keeps its stored Quote and the next
    hourly run tries again."""
    began = started_at or quotes.now().isoformat()
    not_since = datetime.fromisoformat(started_at) if started_at is not None else None
    try:
        report = await asyncio.to_thread(quotes.refresh_tracked, not_since)
    except throttle.Throttled as exc:
        requeued = await resume_quotes_refresh(began, at=exc.until)
        logger.info(
            "Quote refresh: Yahoo fetches paused until %s; %s", exc.until.isoformat(),
            "re-queued for then" if requeued else "a refresh is already waiting",
        )
        return THROTTLED
    logger.info(
        "Quote refresh: %d priced, %d without a price, %d failed",
        report.priced, report.unpriced, len(report.failed),
    )
    return "refreshed"


async def queue_quotes_refresh() -> bool:
    """Queue the full Quote refresh, unless one is already waiting. Returns
    whether it was queued."""
    try:
        await refresh_quotes.defer_async()
    except AlreadyEnqueued:
        return False
    return True


async def resume_quotes_refresh(started_at: str, at: datetime) -> bool:
    """Queue the rest of the full refresh that began at `started_at`, to run
    from `at` once no sync job is waiting to run, unless a refresh is already
    waiting. Returns whether it was queued."""
    try:
        await refresh_quotes.configure(schedule_at=at, priority=QUOTES_RESUME_PRIORITY).defer_async(
            started_at=started_at
        )
    except AlreadyEnqueued:
        return False
    return True


def quote_queueing_lock_for(symbol: str) -> str:
    return f"refresh_quote:{symbol}"


@app.task(retry=DEFAULT_RETRY, priority=QUOTES_PRIORITY, pass_context=True)
async def refresh_quote(context: JobContext, symbol: str) -> str:
    """A one-off refresh of one requested Symbol's Quote, queued by
    `/v1/quotes` for a Symbol that `quotes.needs_refresh`, with a per-Symbol
    queueing lock. Fetches only if the Symbol still needs it when the job
    runs. A failed fetch (or a new Symbol's first answer without a price)
    retries (`DEFAULT_RETRY`); the last attempt records the check, so a
    Symbol Yahoo keeps failing on isn't queued again on every request. While
    Yahoo is throttling Tickbase it re-queues itself for the end of the pause
    instead, with all its attempts."""
    try:
        return await asyncio.to_thread(quotes.refresh_if_needed, symbol, is_last_attempt(context.job))
    except throttle.Throttled as exc:
        requeued = await queue_quote_refresh(symbol, at=exc.until)
        logger.info(
            "Quote of %s: Yahoo fetches paused until %s; %s", symbol, exc.until.isoformat(),
            "re-queued for then" if requeued else "a refresh of it is already waiting",
        )
        return THROTTLED


async def queue_quote_refresh(symbol: str, at: datetime | None = None) -> bool:
    """Queue `refresh_quote` for a Symbol (to run from `at`, if given),
    unless one is already waiting. Returns whether it was queued."""
    try:
        await refresh_quote.configure(queueing_lock=quote_queueing_lock_for(symbol), schedule_at=at).defer_async(
            symbol=symbol
        )
    except AlreadyEnqueued:
        return False
    return True


# --- identifiers (TradingView Code + ISIN) ----------------------------------


# 05:30 UTC, Tuesday to Saturday: a half-hour after the Nightly Run, so a
# Symbol first loaded by tonight's bar sync has its facts stored before its
# identifier job runs.
IDENTIFIERS_CRON = "30 5 * * 2-6"


def identifier_queueing_lock_for(symbol: str) -> str:
    return f"identifiers:{symbol}"


async def queue_identifier_sync(symbol: str) -> bool:
    """Queue `sync_identifiers` for a Symbol, unless one is already waiting.
    Returns whether it was queued."""
    try:
        await sync_identifiers.configure(queueing_lock=identifier_queueing_lock_for(symbol)).defer_async(symbol=symbol)
    except AlreadyEnqueued:
        return False
    return True


@app.task(retry=DEFAULT_RETRY, pass_context=True)
async def sync_identifiers(context: JobContext, symbol: str) -> str:
    """Resolve a Tracked security's TradingView Code and ISIN from TradingView's
    symbol search and store them (overriding the derived Code and the official
    ISIN when served; a manual Override still wins). Queued by the nightly
    identifier run and `python -m tickbase.facts tv`.

    Safe to repeat: it overwrites with what TradingView says now, so a wrong
    value self-corrects on the next run. A failed call raises `ProviderError`,
    so the job retries (the stalled-job task and the next nightly run are the
    final safety nets)."""
    result = await asyncio.to_thread(identifiers.resolve_and_store, symbol)
    return result.outcome


@app.periodic(cron=IDENTIFIERS_CRON)
@app.task(queueing_lock="nightly_identifiers")
async def nightly_identifiers(timestamp: int | None = None) -> int:
    """The nightly identifier run: queue one `sync_identifiers` job per Tracked
    security the Nightly Run would sync (Stale ones only about weekly), so each
    gets its TradingView Code and ISIN refreshed from TradingView's search.

    The per-Symbol queueing lock turns away a Symbol already waiting (queued by
    `tv` or an earlier run). Symbols whose Code and ISIN are both overridden,
    and non-securities (indices, currencies), are skipped."""
    due = await asyncio.to_thread(identifiers.due_symbols, finished_bars.today())
    queued: list[str] = []
    for symbol in due:
        if await queue_identifier_sync(symbol):
            queued.append(symbol)
    logger.info("Identifier run: queued %d securities", len(queued))
    return len(queued)


# --- track ------------------------------------------------------------------


@dataclass(frozen=True)
class TrackResult:
    # Each Symbol's outcome, in request order: `ready` (its history from
    # `since` is stored), `queued` (a job loads it) or `not_found`.
    symbols: dict[str, Literal["ready", "queued", "not_found"]]
    # The tracked currencies (parents, never USD) whose FX Rates a job loads.
    loading_currencies: list[str]
    # Jobs this call queued (Symbols, then currencies), leaving out those
    # already waiting in the queue.
    new_jobs: list[str]


async def track_and_load(
    symbols: Sequence[str], currencies: Sequence[str], since: date, inline_limit: int | None = None
) -> TrackResult:
    """`track`: keep these Symbols (already normalized) fresh from the
    History Floor (or `since`, if earlier) and currencies from `since`, load
    the first `inline_limit` Symbols that need a load inline (default
    `tracking.TRACK_INLINE_LIMIT`) and queue the rest, then queue the FX
    Rates loads that are needed. Loads bring in the range from `since`; the
    Nightly Run deepens it to the floor. Blocking work runs in threads.

    Shared by `POST /v1/instruments/track` and the seed command (which loads
    nothing inline). Tracking what is already loaded queues nothing.
    """
    limit = tracking.TRACK_INLINE_LIMIT if inline_limit is None else inline_limit
    needs_load = await asyncio.to_thread(tracking.record, list(symbols), list(currencies), since)
    inline = needs_load[:limit]
    queued = needs_load[limit:]

    statuses: dict[str, Literal["ready", "queued", "not_found"]] = {s: "ready" for s in symbols}
    new_jobs: list[str] = []
    # Queue first, so the worker starts on them while the inline loads run.
    for symbol in queued:
        if await queue_sync(symbol, asked_since=since):
            new_jobs.append(symbol)
        statuses[symbol] = "queued"
    for symbol in inline:
        outcome = await asyncio.to_thread(tracking.load_inline, symbol, since)
        if outcome == "queued" and await queue_sync(symbol, asked_since=since):
            new_jobs.append(symbol)
        statuses[symbol] = outcome

    # FX Rates are loaded by jobs: the currencies asked for, and those of the
    # Symbols whose facts are stored by now (a queued Symbol's job queues
    # its own currency once its facts are known).
    loading = await asyncio.to_thread(fx.needs_load, list(currencies), list(symbols))
    for currency in loading:
        if await queue_currency_sync(currency):
            new_jobs.append(currency)
    return TrackResult(symbols=statuses, loading_currencies=loading, new_jobs=new_jobs)
