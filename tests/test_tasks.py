from tickbase.queue import DEFAULT_RETRY, app as queue_app


def test_worker_knows_the_periodic_tasks():
    queue_app.perform_import_paths()
    assert "tickbase.tasks.retry_stalled_jobs" in queue_app.tasks
    assert "tickbase.tasks.prune_finished_jobs" in queue_app.tasks
    periodic = {t.task.name: t.cron for t in queue_app.periodic_registry.periodic_tasks.values()}
    assert periodic == {
        "tickbase.tasks.retry_stalled_jobs": "*/10 * * * *",
        "tickbase.tasks.prune_finished_jobs": "30 3 * * *",
        # 05:00 UTC, Tuesday to Saturday.
        "tickbase.tasks.nightly_sync": "0 5 * * 2-6",
        # 05:30 UTC, Tuesday to Saturday: a half-hour after the bar/FX run.
        "tickbase.tasks.nightly_identifiers": "30 5 * * 2-6",
        # Minute 50 of every hour, Monday to Friday, all day.
        "tickbase.tasks.refresh_quotes": "50 * * * 1-5",
    }
    refresh_quotes = queue_app.tasks["tickbase.tasks.refresh_quotes"]
    assert (refresh_quotes.queueing_lock, refresh_quotes.lock) == ("refresh_quotes", "refresh_quotes")
    # Ahead of waiting sync jobs (priority 0), e.g. the Nightly Run's.
    assert refresh_quotes.priority > 0
    assert queue_app.tasks["tickbase.tasks.refresh_quote"].priority == refresh_quotes.priority
    assert queue_app.tasks["tickbase.tasks.refresh_quote"].retry_strategy is DEFAULT_RETRY
    assert queue_app.tasks["tickbase.tasks.nightly_sync"].queueing_lock == "nightly_sync"
    assert queue_app.tasks["tickbase.tasks.nightly_identifiers"].queueing_lock == "nightly_identifiers"
    assert queue_app.tasks["tickbase.tasks.sync_identifiers"].retry_strategy is DEFAULT_RETRY


def test_sync_instrument_retries_with_backoff():
    from tickbase import tasks
    from tickbase.queue import DEFAULT_RETRY

    queue_app.perform_import_paths()
    assert queue_app.tasks["tickbase.tasks.sync_instrument"].retry_strategy is DEFAULT_RETRY

async def test_retry_stalled_jobs_requeues_jobs_of_dead_workers(queue_connector):
    from tickbase import tasks

    async with queue_app.open_async():
        job_id = await tasks.prune_finished_jobs.defer_async(timestamp=0)
        queue_connector.jobs[job_id]["status"] = "doing"
        queue_connector.jobs[job_id]["worker_id"] = 999  # a worker with no heartbeat
        requeued = await tasks.retry_stalled_jobs(timestamp=0)
    assert requeued == 1
    assert queue_connector.jobs[job_id]["status"] == "todo"
