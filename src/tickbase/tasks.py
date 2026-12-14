"""Background tasks run by the worker: `sync_instrument`, the per-Symbol
history load that `track` and the Nightly Run queue; `nightly_sync`, the
Nightly Run's fan-out; and queue maintenance.
"""

import asyncio
import logging

from procrastinate import JobContext
from procrastinate.exceptions import AlreadyEnqueued
from procrastinate.jobs import Job

from tickbase import finished_bars, nightly, sync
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


@app.task(retry=DEFAULT_RETRY, pass_context=True)
def sync_instrument(context: JobContext, symbol: str, run_id: int | None = None) -> str:
    """Load a Tracked Instrument's missing history (first load, backward
    extension, forward gap). Queued by `track` and by the Nightly Run
    (`run_id`) with a per-Symbol queueing lock (`queueing_lock_for`), so a
    Symbol is queued at most once at a time.

    Safe to repeat or to kill midway: it recomputes its gaps from what is
    stored and commits in contiguous windows (see `tickbase.sync`).

    A Symbol the provider says it doesn't know is untracked only on the last
    attempt; before that the job fails and retries, so one empty answer from
    Yahoo never untracks a real Symbol. A Nightly Run job records its outcome,
    including `failed` once its retries are spent.
    """
    last_attempt = is_last_attempt(context.job)
    try:
        outcome = sync.sync_instrument(
            symbol, lock_timeout_seconds=SYNC_LOCK_TIMEOUT_SECONDS, untrack_unknown=last_attempt
        )
    except Exception as exc:
        if run_id is not None and last_attempt:
            nightly.record_outcome(run_id, symbol, nightly.FAILED, error=f"{type(exc).__name__}: {exc}")
        raise
    if run_id is not None:
        nightly.record_outcome(run_id, symbol, outcome)
    return outcome


def queueing_lock_for(symbol: str) -> str:
    return f"sync_instrument:{symbol}"


async def queue_sync(symbol: str, run_id: int | None = None) -> bool:
    """Queue `sync_instrument` for a Symbol, unless one is already waiting.
    Returns whether it was queued."""
    args = {"symbol": symbol} if run_id is None else {"symbol": symbol, "run_id": run_id}
    try:
        await sync_instrument.configure(queueing_lock=queueing_lock_for(symbol)).defer_async(**args)
    except AlreadyEnqueued:
        return False
    return True


@app.periodic(cron=nightly.NIGHTLY_CRON)
@app.task(queueing_lock="nightly_sync")
async def nightly_sync(timestamp: int | None = None) -> int:
    """The Nightly Run: queue one `sync_instrument` job per due Tracked
    Instrument (see `tickbase.nightly`). Returns the number queued.

    Periodic at 01:00 UTC, Tuesday to Saturday; also deferrable by hand
    (README, Operations). Running it again queues no duplicates: the
    per-Symbol queueing lock turns away Symbols still waiting in the queue.
    """
    plan = await asyncio.to_thread(nightly.start_run, finished_bars.today())
    queued: list[str] = []
    for symbol in plan.due:
        if await queue_sync(symbol, run_id=plan.run_id):
            queued.append(symbol)
    already_queued = len(plan.due) - len(queued)
    await asyncio.to_thread(nightly.record_queued, plan.run_id, queued, already_queued)
    logger.info(
        "Nightly run %d: queued %d, already queued %d, Stale not due %d",
        plan.run_id, len(queued), already_queued, plan.stale_skipped,
    )
    return len(queued)
