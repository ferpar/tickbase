"""The procrastinate app: Tickbase's Postgres-backed job queue.

The api and the worker both import `app`. The api opens it to defer jobs (and
to report queue health in /v1/status); the worker runs it:

    procrastinate --app=tickbase.queue.app worker

The queue's tables live in Tickbase's own database and are created by Alembic
(`alembic upgrade heads`), through procrastinate's bundled Alembic revisions.
See docs/adr/0001-procrastinate-for-background-jobs.md for the job-safety rules.
"""

from procrastinate import App, PsycopgConnector, RetryStrategy

from tickbase.config import get_settings

# Failed jobs retry with exponential backoff: waits of 4, 16, 64, 256, 1024 s
# (about 23 minutes in all) before the job is marked failed. Sync tasks pass
# this as `retry=`; maintenance tasks don't need it.
DEFAULT_RETRY = RetryStrategy(max_attempts=5, exponential_wait=4)

app = App(
    connector=PsycopgConnector(
        conninfo=get_settings().database_url,
        # Small pool: one worker with concurrency 1, or an api process that only
        # defers jobs. The worker's LISTEN connection is separate from the pool.
        min_size=1,
        max_size=4,
    ),
    import_paths=["tickbase.tasks"],
    worker_defaults={
        # One job at a time: the host has 2 GB and each sync holds pandas frames.
        "concurrency": 1,
    },
)
