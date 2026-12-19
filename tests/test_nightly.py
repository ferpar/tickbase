"""The Nightly Run end to end: the fan-out task, the jobs it queues (run by a
worker on the in-memory queue) and Postgres (`database` fixture)."""

from datetime import date, timedelta

import pytest
import sqlalchemy as sa

from tests.conftest import LAST_SESSION, weekdays
from tickbase import nightly, sync, tasks, throttle, tracking
from tickbase.queue import app as queue_app
from tickbase.schema import daily_bars, tracked_instruments

pytestmark = pytest.mark.usefixtures("database")

SINCE = date(2026, 11, 2)
TUESDAY = date(2026, 12, 15)  # the night after Monday's session
WEDNESDAY = date(2026, 12, 16)
SYNC_TASK = "tickbase.tasks.sync_instrument"


def load(*symbols, since=SINCE):
    """Track and load Symbols, as `track` would, up to LAST_SESSION."""
    tracking.record(list(symbols), [], since)
    for symbol in symbols:
        assert sync.sync_instrument(symbol, 5) == "ready"


def stored_dates(engine, symbol):
    with engine.connect() as conn:
        return list(
            conn.execute(
                sa.select(daily_bars.c.date).where(daily_bars.c.symbol == symbol).order_by(daily_bars.c.date)
            ).scalars()
        )


def is_tracked(engine, symbol):
    with engine.connect() as conn:
        return conn.execute(
            sa.select(tracked_instruments.c.symbol).where(tracked_instruments.c.symbol == symbol)
        ).first() is not None


def sync_jobs(connector, status=None):
    return [
        job for job in connector.jobs.values()
        if job["task_name"] == SYNC_TASK and (status is None or job["status"] == status)
    ]


@pytest.fixture
def night(clock, yahoo):
    """Move Tickbase's clock and the fake provider to a night's date."""

    def at(day: date) -> None:
        clock(day)
        yahoo.today = day

    return at


@pytest.fixture
def worker(queue_connector, monkeypatch):
    """Run the queued jobs until none is left to run now. Retries are due at
    once (as if their backoff had passed). Periodic tasks are left out so the
    worker never defers a real run by itself."""
    monkeypatch.setattr(queue_app.periodic_registry, "periodic_tasks", {})

    async def run() -> None:
        for job in queue_connector.jobs.values():
            if job["status"] == "todo":
                job["scheduled_at"] = None
        await queue_app.run_worker_async(wait=False, install_signal_handlers=False)

    return run


async def test_the_run_queues_one_job_per_tracked_instrument_and_no_duplicates(yahoo, queue_connector):
    load("AAPL", "SAN.MC")
    tracking.record(["NEWCO"], [], SINCE)  # tracked, first load still queued
    async with queue_app.open_async():
        # Three Instruments, and EUR (SAN.MC's currency, tracked with it).
        assert await tasks.nightly_sync(timestamp=0) == 4
        jobs = sync_jobs(queue_connector)
        assert sorted(job["args"]["symbol"] for job in jobs) == ["AAPL", "NEWCO", "SAN.MC"]
        assert {job["queueing_lock"] for job in jobs} == {
            tasks.queueing_lock_for(s) for s in ("AAPL", "NEWCO", "SAN.MC")
        }

        # Triggered again before the worker got to them: nothing new.
        assert await tasks.nightly_sync(timestamp=0) == 0
    assert len(sync_jobs(queue_connector)) == 3
    run = nightly.report(TUESDAY).last_run
    assert (run.queued, run.already_queued) == (0, 4)


async def test_a_job_fills_the_forward_gap_up_to_the_last_finished_session(
    database, yahoo, queue_connector, night, worker
):
    load("AAPL", "SAN.MC")
    night(TUESDAY)
    async with queue_app.open_async():
        await tasks.nightly_sync(timestamp=0)
        await worker()

    monday = date(2026, 12, 14)
    for symbol in ("AAPL", "SAN.MC"):
        dates = stored_dates(database, symbol)
        # Monday's session is in; Tuesday's (today, unfinished) is not.
        assert dates == weekdays(SINCE, monday)
        assert TUESDAY not in dates
    assert ("AAPL", date(2026, 12, 12), monday) in yahoo.history_calls
    assert [job["status"] for job in sync_jobs(queue_connector)] == ["succeeded"] * 2

    run = nightly.report(TUESDAY).last_run
    # Two Instruments and EUR.
    assert (run.queued, run.succeeded, run.failed, run.pending) == (3, 3, 0, 0)
    assert run.finished_at is not None


async def test_running_again_the_same_night_fetches_nothing(yahoo, queue_connector, night, worker):
    load("AAPL")
    night(TUESDAY)
    async with queue_app.open_async():
        await tasks.nightly_sync(timestamp=0)
        await worker()
        calls = yahoo.provider_calls
        assert await tasks.nightly_sync(timestamp=0) == 1
        await worker()
    assert yahoo.provider_calls == calls


async def test_a_failing_symbol_does_not_block_the_others_and_ends_failed(
    database, yahoo, queue_connector, night, worker
):
    load("AAPL", "SAN.MC")
    night(TUESDAY)
    yahoo.history_errors["AAPL"] = ConnectionError("Yahoo is down for AAPL")
    async with queue_app.open_async():
        await tasks.nightly_sync(timestamp=0)
        await worker()
        # SAN.MC is done; AAPL waits for its retry.
        assert stored_dates(database, "SAN.MC")[-1] == date(2026, 12, 14)
        assert stored_dates(database, "AAPL")[-1] == LAST_SESSION
        assert nightly.report(TUESDAY).last_run.pending == 1

        while sync_jobs(queue_connector, "todo"):
            await worker()
    (aapl_job,) = [j for j in sync_jobs(queue_connector) if j["args"]["symbol"] == "AAPL"]
    assert aapl_job["status"] == "failed"
    assert aapl_job["attempts"] == tasks.DEFAULT_RETRY.max_attempts + 1
    assert is_tracked(database, "AAPL")

    report = nightly.report(TUESDAY)
    run = report.last_run
    assert (run.queued, run.succeeded, run.failed, run.pending) == (3, 2, 1, 0)  # with EUR
    assert run.finished_at is not None
    assert [f.symbol for f in report.failed] == ["AAPL"]
    assert "Yahoo is down for AAPL" in report.failed[0].error

    # The next night picks it up again.
    night(WEDNESDAY)
    del yahoo.history_errors["AAPL"]
    async with queue_app.open_async():
        assert await tasks.nightly_sync(timestamp=0) == 3
        await worker()
    assert stored_dates(database, "AAPL")[-1] == date(2026, 12, 15)
    assert nightly.report(WEDNESDAY).failed == []


async def test_a_stalled_job_is_requeued_and_completes(database, yahoo, queue_connector, night, worker):
    load("AAPL")
    night(TUESDAY)
    async with queue_app.open_async():
        await tasks.nightly_sync(timestamp=0)
        (job,) = sync_jobs(queue_connector)
        job["status"] = "doing"  # its worker died mid-job
        job["worker_id"] = 999
        assert await tasks.retry_stalled_jobs(timestamp=0) == 1
        await worker()
    assert job["status"] == "succeeded"
    assert stored_dates(database, "AAPL")[-1] == date(2026, 12, 14)
    assert nightly.report(TUESDAY).last_run.succeeded == 1


async def test_stale_instrument_is_checked_weekly_and_never_deleted(database, yahoo, queue_connector, night, worker):
    yahoo.listed["OLDCO"] = date(2020, 1, 2)
    yahoo.infos["OLDCO"] = {"quoteType": "EQUITY", "shortName": "OldCo", "currency": "USD"}
    yahoo.last_traded["OLDCO"] = date(2026, 11, 20)  # 15 sessions before LAST_SESSION
    load("AAPL", "OLDCO")
    history = stored_dates(database, "OLDCO")
    assert nightly.report(TUESDAY).stale == ["OLDCO"]

    queued_per_night = {}
    async with queue_app.open_async():
        for day in weekdays(TUESDAY, date(2026, 12, 21)):
            night(day)
            await tasks.nightly_sync(timestamp=0)
            await worker()
            queued_per_night[day] = sorted(_queued(database))
    assert queued_per_night == {
        date(2026, 12, 15): ["AAPL", "OLDCO"],  # never checked yet
        date(2026, 12, 16): ["AAPL"],
        date(2026, 12, 17): ["AAPL"],
        date(2026, 12, 18): ["AAPL"],
        date(2026, 12, 21): ["AAPL"],
    }
    assert nightly.report(date(2026, 12, 21)).last_run.stale_skipped == 1
    assert stored_dates(database, "OLDCO") == history
    assert is_tracked(database, "OLDCO")

    # It trades again: its next weekly check brings the new bars, and from
    # then on it is no longer Stale and is checked every night.
    del yahoo.last_traded["OLDCO"]
    async with queue_app.open_async():
        for day in (date(2026, 12, 22), date(2026, 12, 23)):
            night(day)
            await tasks.nightly_sync(timestamp=0)
            await worker()
            assert sorted(_queued(database)) == ["AAPL", "OLDCO"]
    assert stored_dates(database, "OLDCO")[-1] == date(2026, 12, 22)
    assert nightly.report(date(2026, 12, 23)).stale == []


def _queued(engine):
    """The Symbols the latest run queued."""
    with engine.connect() as conn:
        return list(
            conn.execute(
                sa.text(
                    "SELECT symbol FROM nightly_run_symbols"
                    " WHERE run_id = (SELECT max(id) FROM nightly_runs)"
                )
            ).scalars()
        )


async def test_one_empty_facts_answer_never_untracks_a_symbol(database, yahoo, queue_connector, night, worker):
    tracking.record(["NEWCO"], [], SINCE)  # first load queued, facts not stored yet
    real = yahoo.infos.pop("NEWCO")  # Yahoo answers with empty facts
    night(TUESDAY)
    async with queue_app.open_async():
        await tasks.nightly_sync(timestamp=0)
        await worker()
        assert is_tracked(database, "NEWCO")
        (job,) = sync_jobs(queue_connector)
        assert job["status"] == "todo"  # retrying

        yahoo.infos["NEWCO"] = real
        await worker()
    assert job["status"] == "succeeded"
    assert stored_dates(database, "NEWCO") == weekdays(SINCE, date(2026, 12, 14))


async def test_a_symbol_unknown_on_every_attempt_is_untracked(database, yahoo, queue_connector, night, worker):
    tracking.record(["NOPE"], [], SINCE)
    night(TUESDAY)
    async with queue_app.open_async():
        await tasks.nightly_sync(timestamp=0)
        while sync_jobs(queue_connector, "todo"):
            assert is_tracked(database, "NOPE")
            await worker()
    assert yahoo.info_calls.count("NOPE") == tasks.DEFAULT_RETRY.max_attempts + 1
    assert not is_tracked(database, "NOPE")
    run = nightly.report(TUESDAY).last_run
    assert (run.succeeded, run.failed) == (1, 0)  # ended `not_found`


def all_sync_jobs(connector):
    """Instrument and currency sync jobs."""
    return [
        job for job in connector.jobs.values()
        if job["task_name"] in (SYNC_TASK, "tickbase.tasks.sync_currency")
    ]


async def test_a_throttled_night_backs_off_and_resumes_without_failing(
    database, yahoo, queue_connector, night, worker, throttle_clock
):
    load("AAPL", "SAN.MC")
    night(TUESDAY)
    yahoo.rate_limited = True
    calls = yahoo.provider_calls
    async with queue_app.open_async():
        await tasks.nightly_sync(timestamp=0)
        await worker()
        # The first job met the throttle; the others didn't call Yahoo. Each
        # re-queued itself for the end of the pause, with all its attempts.
        assert yahoo.provider_calls == calls + 1
        state = throttle.current()
        assert (state.throttles, state.paused_until) == (1, throttle_clock.now + timedelta(minutes=5))
        waiting = [j for j in all_sync_jobs(queue_connector) if j["status"] == "todo"]
        assert len(waiting) == 3  # AAPL, SAN.MC and EUR
        assert {j["scheduled_at"] for j in waiting} == {state.paused_until}
        assert {j["attempts"] for j in waiting} == {0}
        assert all(j["args"]["run_id"] for j in waiting)
        assert not [j for j in all_sync_jobs(queue_connector) if j["status"] == "failed"]
        run = nightly.report(TUESDAY).last_run
        assert (run.succeeded, run.failed, run.pending) == (0, 0, 3)

        # Still throttled after the pause: the next one is twice as long.
        throttle_clock.advance(timedelta(minutes=5))
        await worker()
        assert yahoo.provider_calls == calls + 2
        state = throttle.current()
        assert (state.throttles, state.paused_until) == (2, throttle_clock.now + timedelta(minutes=10))

        # Yahoo lets up: the jobs resume, and the clean fetches reset the backoff.
        yahoo.rate_limited = False
        throttle_clock.advance(timedelta(minutes=10))
        await worker()
    assert throttle.current().throttles == 0
    assert not [j for j in all_sync_jobs(queue_connector) if j["status"] in ("todo", "failed")]
    for symbol in ("AAPL", "SAN.MC"):
        assert stored_dates(database, symbol)[-1] == date(2026, 12, 14)
    run = nightly.report(TUESDAY).last_run
    assert (run.succeeded, run.failed, run.pending) == (3, 0, 0)
    assert run.finished_at is not None
