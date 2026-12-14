from tickbase.queue import app as queue_app


def test_worker_knows_the_maintenance_tasks():
    queue_app.perform_import_paths()
    assert "tickbase.tasks.retry_stalled_jobs" in queue_app.tasks
    assert "tickbase.tasks.prune_finished_jobs" in queue_app.tasks
    periodic = {t.task.name for t in queue_app.periodic_registry.periodic_tasks.values()}
    assert periodic == {"tickbase.tasks.retry_stalled_jobs", "tickbase.tasks.prune_finished_jobs"}


async def test_retry_stalled_jobs_requeues_jobs_of_dead_workers(queue_connector):
    from tickbase import tasks

    async with queue_app.open_async():
        job_id = await tasks.prune_finished_jobs.defer_async(timestamp=0)
        queue_connector.jobs[job_id]["status"] = "doing"
        queue_connector.jobs[job_id]["worker_id"] = 999  # a worker with no heartbeat
        requeued = await tasks.retry_stalled_jobs(timestamp=0)
    assert requeued == 1
    assert queue_connector.jobs[job_id]["status"] == "todo"
