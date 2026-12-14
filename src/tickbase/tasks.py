"""Background tasks run by the worker.

For now only queue maintenance. Market-data sync tasks arrive with tickbase#2.
"""

import logging

from tickbase.queue import app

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
