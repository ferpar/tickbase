"""Background tasks run by the worker: queue maintenance and
`sync_instrument`, the per-Symbol history load that `track` queues.
"""

import logging

from procrastinate.exceptions import AlreadyEnqueued

from tickbase import sync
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


@app.task(retry=DEFAULT_RETRY)
def sync_instrument(symbol: str) -> str:
    """Load a Tracked Instrument's missing history (first load, backward
    extension, forward gap). Queued by `track` with a per-Symbol queueing
    lock (`queueing_lock_for`), so a Symbol is queued at most once at a time.

    Safe to repeat or to kill midway: it recomputes its gaps from what is
    stored and commits in contiguous windows (see `tickbase.sync`).
    """
    return sync.sync_instrument(symbol, lock_timeout_seconds=SYNC_LOCK_TIMEOUT_SECONDS)


def queueing_lock_for(symbol: str) -> str:
    return f"sync_instrument:{symbol}"


async def queue_sync(symbol: str) -> None:
    """Queue `sync_instrument` for a Symbol, unless one is already waiting."""
    try:
        await sync_instrument.configure(queueing_lock=queueing_lock_for(symbol)).defer_async(symbol=symbol)
    except AlreadyEnqueued:
        pass
