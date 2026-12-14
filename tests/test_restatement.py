"""Restatement: a new Split or any dividend in newly fetched bars re-fetches
the whole stored range and replaces it in one transaction (ADR 0001, 0002).
Needs Postgres (`database` fixture); the Nightly Run case runs jobs through a
worker on the in-memory queue."""

from datetime import date

import pytest
import sqlalchemy as sa

from tests.conftest import LAST_SESSION, fake_close, weekdays
from tickbase import nightly, sync, tasks, tracking
from tickbase.queue import app as queue_app
from tickbase.schema import daily_bars, splits
from tickbase.yahoo import ProviderError

pytestmark = pytest.mark.usefixtures("database")

SINCE = date(2026, 11, 2)
MONDAY = date(2026, 12, 14)
TUESDAY = date(2026, 12, 15)  # the night after Monday's session


def load(symbol, since=SINCE):
    tracking.record([symbol], [], since)
    assert sync.sync_instrument(symbol, 5) == "ready"


def series(engine, symbol):
    with engine.connect() as conn:
        return conn.execute(
            sa.select(daily_bars.c.date, daily_bars.c.open, daily_bars.c.close, daily_bars.c.adj_close)
            .where(daily_bars.c.symbol == symbol)
            .order_by(daily_bars.c.date)
        ).all()


def stored_splits(engine, symbol):
    with engine.connect() as conn:
        return conn.execute(
            sa.select(splits.c.date, splits.c.ratio).where(splits.c.symbol == symbol).order_by(splits.c.date)
        ).all()


@pytest.fixture
def night(clock, yahoo):
    def at(day: date) -> None:
        clock(day)
        yahoo.today = day

    return at


@pytest.fixture
def worker(queue_connector, monkeypatch):
    monkeypatch.setattr(queue_app.periodic_registry, "periodic_tasks", {})

    async def run() -> None:
        for job in queue_connector.jobs.values():
            if job["status"] == "todo":
                job["scheduled_at"] = None
        await queue_app.run_worker_async(wait=False, install_signal_handlers=False)

    return run


async def test_a_split_arriving_through_the_nightly_run_restates_the_whole_series(
    database, client, auth_headers, yahoo, queue_connector, night, worker
):
    load("AAPL")
    before = series(database, "AAPL")
    assert before[0].close == fake_close(SINCE)

    yahoo.splits["AAPL"] = [(MONDAY, 2.0)]  # 2-for-1, effective Monday
    night(TUESDAY)
    async with queue_app.open_async():
        await tasks.nightly_sync(timestamp=0)
        await worker()
    assert nightly.report(TUESDAY).last_run.succeeded == 1

    after = series(database, "AAPL")
    assert [r.date for r in after] == weekdays(SINCE, MONDAY)
    # Every bar before the Split is in the new basis, Monday's is as traded.
    for row in after[:-1]:
        assert row.close == pytest.approx(fake_close(row.date) / 2)
        assert row.adj_close == pytest.approx(fake_close(row.date) / 2 * 0.9, abs=1e-4)
    assert after[-1].close == fake_close(MONDAY)
    # The forward window, then the whole stored range in one fetch.
    assert yahoo.history_calls[-2:] == [("AAPL", date(2026, 12, 12), MONDAY), ("AAPL", SINCE, MONDAY)]

    body = client.get("/v1/splits", params={"symbols": "AAPL"}, headers=auth_headers).json()
    assert body["splits"]["AAPL"] == {"status": "ok", "splits": [{"date": "2026-12-14", "ratio": 2.0}]}


def test_a_dividend_restates_the_adjusted_closes(database, yahoo, night):
    load("AAPL")
    yahoo.dividends["AAPL"] = [(MONDAY, 0.25)]
    night(TUESDAY)
    assert sync.sync_instrument("AAPL", 5) == "ready"

    after = series(database, "AAPL")
    assert [r.date for r in after] == weekdays(SINCE, MONDAY)
    for row in after[:-1]:
        assert row.close == fake_close(row.date)  # raw closes don't move on a dividend
        assert row.adj_close == pytest.approx(fake_close(row.date) * 0.9 * 0.98, abs=1e-4)
    assert after[-1].adj_close == pytest.approx(fake_close(MONDAY) * 0.9, abs=1e-4)
    assert stored_splits(database, "AAPL") == []


def test_without_a_new_split_or_dividend_only_the_gap_is_fetched(database, yahoo, night):
    yahoo.splits["AAPL"] = [(date(2026, 11, 16), 3.0)]  # already stored by the first load
    load("AAPL")
    calls = len(yahoo.history_calls)
    night(TUESDAY)
    sync.sync_instrument("AAPL", 5)
    assert yahoo.history_calls[calls:] == [("AAPL", date(2026, 12, 12), MONDAY)]


def test_a_split_seen_again_with_the_same_ratio_is_not_new(database, yahoo):
    load("AAPL")
    found = sync.yahoo.History(bars=[], splits=[sync.Split(date(2026, 11, 16), 3.0)], dividends=[])
    with database.connect() as conn:
        assert sync.needs_restatement(conn, "AAPL", found)
        sync.upsert_splits(conn, "AAPL", found.splits)
        conn.commit()
        assert not sync.needs_restatement(conn, "AAPL", found)
        changed = sync.yahoo.History(bars=[], splits=[sync.Split(date(2026, 11, 16), 4.0)], dividends=[])
        assert sync.needs_restatement(conn, "AAPL", changed)


def test_a_failed_restatement_fetch_leaves_the_previous_series_intact(database, yahoo, night):
    load("AAPL")
    before = series(database, "AAPL")
    yahoo.splits["AAPL"] = [(MONDAY, 2.0)]
    night(TUESDAY)

    # The forward window is fetched; the re-fetch of the whole range fails.
    yahoo.fail_history_after = len(yahoo.history_calls) + 1
    with pytest.raises(ProviderError):
        sync.sync_instrument("AAPL", 5)
    # Not even the forward bars or the Split are stored: the next run sees
    # the same gap, finds the same Split and restates.
    assert series(database, "AAPL") == before
    assert stored_splits(database, "AAPL") == []

    yahoo.fail_history_after = None
    assert sync.sync_instrument("AAPL", 5) == "ready"
    after = series(database, "AAPL")
    assert after[-1].date == MONDAY
    assert after[0].close == pytest.approx(fake_close(SINCE) / 2)
    assert stored_splits(database, "AAPL") == [(MONDAY, 2.0)]


def test_a_write_failing_partway_leaves_the_previous_series_intact(database, yahoo, night, monkeypatch):
    load("AAPL", since=date(2026, 1, 1))
    before = series(database, "AAPL")
    yahoo.splits["AAPL"] = [(MONDAY, 2.0)]
    night(TUESDAY)

    monkeypatch.setattr(sync, "INSERT_CHUNK_ROWS", 50)
    real_insert = sync._insert_bars
    inserted = []

    def insert_then_fail(conn, rows):
        if len(inserted) == 2:
            raise ConnectionError("database connection lost")
        real_insert(conn, rows)
        inserted.append(len(rows))

    monkeypatch.setattr(sync, "_insert_bars", insert_then_fail)
    with pytest.raises(ConnectionError):
        sync.sync_instrument("AAPL", 5)
    assert inserted == [50, 50]  # two chunks were written before the failure...
    assert series(database, "AAPL") == before  # ...and rolled back with the rest
    assert stored_splits(database, "AAPL") == []

    monkeypatch.setattr(sync, "_insert_bars", real_insert)
    assert sync.sync_instrument("AAPL", 5) == "ready"
    assert [r.date for r in series(database, "AAPL")] == weekdays(date(2026, 1, 1), MONDAY)


def test_a_restatement_fetch_missing_stored_history_writes_nothing(database, yahoo, night):
    load("AAPL")
    before = series(database, "AAPL")
    yahoo.splits["AAPL"] = [(MONDAY, 2.0)]
    night(TUESDAY)
    # Yahoo now starts the series later than what is stored.
    yahoo.listed["AAPL"] = date(2026, 11, 16)
    with pytest.raises(ProviderError, match="doesn't cover"):
        sync.sync_instrument("AAPL", 5)
    assert series(database, "AAPL") == before


def test_a_split_in_a_backward_extension_is_stored_without_restating(database, yahoo):
    yahoo.splits["AAPL"] = [(date(2026, 6, 9), 4.0)]
    load("AAPL")
    calls = len(yahoo.history_calls)
    load("AAPL", since=date(2026, 1, 1))
    assert yahoo.history_calls[calls:] == [("AAPL", date(2026, 1, 1), date(2026, 11, 1))]
    assert stored_splits(database, "AAPL") == [(date(2026, 6, 9), 4.0)]
    assert [r.date for r in series(database, "AAPL")] == weekdays(date(2026, 1, 1), LAST_SESSION)
