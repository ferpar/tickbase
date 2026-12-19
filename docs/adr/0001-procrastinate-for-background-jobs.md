---
status: accepted
---

# Background jobs run on procrastinate, and the database is the checkpoint

Tickbase loads and refreshes market data in the background (first loads of Tracked Instruments, the nightly sync, restatements), on a 2 GB host it shares with other apps. We run those jobs on procrastinate, a task queue that lives in Tickbase's own Postgres: no extra service to run, jobs are deferred in the same database the data is written to, and the worker is the api's image with a different command. procrastinate offers no durable execution and no result backend, so the jobs themselves are written to be safe to repeat or lose, by the rules below.

## Job-safety rules

- **The database is the checkpoint**, not the job, so no durable-execution engine is needed.
- **Jobs work out their own gaps.** A job recomputes what's missing from the stored data on every run and upserts by (Symbol, date), so re-running it is always safe.
- **First loads commit in contiguous chunks**, growing outward from what's stored. Gap detection only looks before the earliest and after the latest bar, so a hole in the middle would go unnoticed.
- **Restatement is all or nothing.** It fetches the whole range, then replaces it in one transaction. A half-restated series would mix price bases.
- **Failed jobs retry with exponential backoff** (around 5 attempts).
- **A throttle is not a failure.** When Yahoo throttles Tickbase, a sync job doesn't retry: it re-queues itself (a new job, same arguments and queueing lock) for the end of a shared pause, and every sync job checks that pause before calling Yahoo (tickbase#27). A retry would spend an attempt, and the last attempt decides whether an unknown Symbol is untracked.
- **Stalled jobs get re-queued.** A periodic task re-queues jobs left `doing` by a dead worker.
- **The nightly re-queue is the final safety net.**
- **`track` fetches inline for the first few Symbols.** procrastinate has no result backend, so `track` fetches those itself and queues the rest. A per-Symbol Postgres advisory lock is taken by both the inline fetch and the job.

## Considered Options

- **Celery + Redis**: the default choice in Python, but adds Redis (another service and its memory) for a handful of jobs a night, and its retries and visibility timeouts still need idempotent jobs.
- **Temporal**: real durable execution, but its server and database are far too heavy for a 2 GB host, and idempotent upserts already give us what it would.
- **Coolify scheduled tasks** (cron running a command in the container): enough for the nightly sync, but no queue for the per-Symbol jobs `track` defers, and no retries.

## Consequences

- The queue's tables are created by Alembic alongside Tickbase's own, through procrastinate's bundled revision branch (`alembic upgrade heads`). Upgrading procrastinate means bumping the pin and redeploying; its migrations run on api start.
- The worker runs one job at a time (`concurrency=1`) to stay within memory; throughput comes from fewer, bigger jobs, not parallelism.
- A job's result can't be awaited by an api request. Anything a request needs right away is done inline, under the same lock the job takes.
