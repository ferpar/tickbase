"""The History Floor (tickbase#28): Tracked Instruments are kept from
2000-01-01 (or an App's earlier date); `track` loads only the App's range and
the Nightly Run deepens each series one window a night, forward gap first.
Needs Postgres (`database` fixture)."""

from datetime import date, timedelta

import pytest
import sqlalchemy as sa

from tests.conftest import LAST_SESSION, fake_close, weekdays
from tickbase import history_floor as history_floor_cli
from tickbase import sync, tasks, tracking
from tickbase.queue import app as queue_app
from tickbase.schema import daily_bars, splits, tracked_instruments

pytestmark = pytest.mark.usefixtures("database")

FLOOR = date(2000, 1, 1)
ASKED = date(2021, 6, 1)
SYNC_TASK = "tickbase.tasks.sync_instrument"


@pytest.fixture
def floor(history_floor):
    history_floor(FLOOR)


def tracking_row(engine, symbol):
    with engine.connect() as conn:
        return conn.execute(
            sa.select(tracked_instruments.c.since, tracked_instruments.c.loaded_since).where(
                tracked_instruments.c.symbol == symbol
            )
        ).one()


def stored_dates(engine, symbol):
    with engine.connect() as conn:
        return list(
            conn.execute(
                sa.select(daily_bars.c.date).where(daily_bars.c.symbol == symbol).order_by(daily_bars.c.date)
            ).scalars()
        )


def load(symbol, since):
    """What `track` does for one Symbol: record it, load the App's range."""
    tracking.record([symbol], [], since)
    assert sync.sync_instrument(symbol, 5, asked_since=since) == "ready"


def window_below(day: date) -> tuple[date, date]:
    end = day - timedelta(days=1)
    return (end - timedelta(days=sync.WINDOW_DAYS - 1), end)


# --- track: the floor is recorded, only the App's range is loaded ------------


@pytest.mark.usefixtures("floor")
def test_track_keeps_a_new_symbol_from_the_floor_but_loads_only_the_apps_range(
    database, client, yahoo, auth_headers, queue_connector
):
    response = client.post(
        "/v1/instruments/track", json={"symbols": ["AAPL"], "since": "2026-11-02"}, headers=auth_headers
    )
    assert response.json()["symbols"] == {"AAPL": {"status": "ready"}}
    assert all(start >= date(2026, 11, 2) for _, start, _ in yahoo.history_calls)
    assert stored_dates(database, "AAPL") == weekdays(date(2026, 11, 2), LAST_SESSION)
    assert tracking_row(database, "AAPL") == (FLOOR, date(2026, 11, 2))
    bounds = client.get("/v1/bars/bounds", params={"symbols": "AAPL"}, headers=auth_headers).json()
    assert bounds["bounds"]["AAPL"] == {"status": "ok", "first": "2026-11-02", "last": LAST_SESSION.isoformat()}


@pytest.mark.usefixtures("floor")
def test_an_apps_date_matters_only_when_earlier_than_the_floor(database, yahoo):
    tracking.record(["AAPL"], [], date(1995, 1, 1))
    tracking.record(["SAN.MC"], [], date(2026, 1, 1))
    assert tracking_row(database, "AAPL").since == date(1995, 1, 1)
    assert tracking_row(database, "SAN.MC").since == FLOOR


@pytest.mark.usefixtures("floor")
def test_tracking_again_within_the_loaded_range_loads_nothing(database, yahoo):
    load("AAPL", ASKED)
    # `since` (the floor) is older than what is loaded, but the App's date isn't.
    assert tracking.record(["AAPL"], [], date(2022, 1, 1)) == []
    assert tracking.record(["AAPL"], [], date(2020, 1, 1)) == ["AAPL"]


@pytest.mark.usefixtures("floor")
async def test_a_queued_track_job_loads_the_apps_range_in_full(database, yahoo, queue_connector, worker, monkeypatch):
    monkeypatch.setattr(sync, "WINDOW_DAYS", 30)  # the App's range takes several windows
    asked = date(2026, 6, 1)
    async with queue_app.open_async():
        result = await tasks.track_and_load(["AAPL"], [], asked, inline_limit=0)
        assert result.symbols == {"AAPL": "queued"}
        (job,) = [j for j in queue_connector.jobs.values() if j["task_name"] == SYNC_TASK]
        assert job["args"] == {"symbol": "AAPL", "asked_since": "2026-06-01"}
        await worker()
    assert stored_dates(database, "AAPL") == weekdays(asked, LAST_SESSION)
    assert tracking_row(database, "AAPL") == (FLOOR, asked)


@pytest.mark.usefixtures("floor")
async def test_a_throttled_track_job_keeps_the_apps_date(
    database, yahoo, queue_connector, worker, throttle_clock, monkeypatch
):
    monkeypatch.setattr(sync, "WINDOW_DAYS", 30)
    asked = date(2026, 6, 1)
    yahoo.rate_limited = True
    async with queue_app.open_async():
        await tasks.track_and_load(["AAPL"], [], asked, inline_limit=0)
        await worker()
        waiting = [j for j in queue_connector.jobs.values() if j["task_name"] == SYNC_TASK and j["status"] == "todo"]
        assert [j["args"] for j in waiting] == [{"symbol": "AAPL", "asked_since": "2026-06-01"}]

        yahoo.rate_limited = False
        throttle_clock.advance(timedelta(minutes=5))
        await worker()
    assert stored_dates(database, "AAPL") == weekdays(asked, LAST_SESSION)


# --- the Nightly Run: forward first, then one window back --------------------


@pytest.mark.usefixtures("floor")
async def test_each_night_fills_forward_first_then_fetches_one_window_back(
    database, yahoo, queue_connector, night, worker
):
    load("AAPL", ASKED)
    nights = [date(2026, 12, 15) + timedelta(days=i) for i in range(5)]  # Tuesday to Saturday
    async with queue_app.open_async():
        for day in nights:
            night(day)
            latest, earliest = stored_dates(database, "AAPL")[-1], stored_dates(database, "AAPL")[0]
            calls = len(yahoo.history_calls)
            await tasks.nightly_sync(timestamp=0)
            await worker()
            forward, backward = yahoo.history_calls[calls:]
            assert forward[1] > latest  # the forward gap first
            assert backward[2] < earliest and (backward[2] - backward[1]).days < sync.WINDOW_DAYS

        # Five nights reach the floor from mid-2021.
        assert tracking_row(database, "AAPL") == (FLOOR, FLOOR)
        assert stored_dates(database, "AAPL")[0] == date(2000, 1, 3)  # the first session of 2000

        # From then on, only the forward gap.
        night(date(2026, 12, 22))
        calls = len(yahoo.history_calls)
        await tasks.nightly_sync(timestamp=0)
        await worker()
        assert yahoo.history_calls[calls:] == [("AAPL", date(2026, 12, 19), date(2026, 12, 21))]
    assert stored_dates(database, "AAPL") == weekdays(date(2000, 1, 3), date(2026, 12, 21))


@pytest.mark.usefixtures("floor")
def test_a_symbol_listed_after_the_floor_asks_for_the_empty_range_once(database, yahoo):
    asked = date(2026, 11, 16)  # NEWCO listed 2026-11-02
    load("NEWCO", asked)

    calls = len(yahoo.history_calls)
    assert sync.sync_instrument("NEWCO", 5) == "ready"  # tonight's run
    assert yahoo.history_calls[calls:] == [("NEWCO", *window_below(asked))]
    assert stored_dates(database, "NEWCO")[0] == date(2026, 11, 2)

    # The next window is all before the listing: nothing older exists, and
    # it is never asked for again.
    sync.sync_instrument("NEWCO", 5)
    assert tracking_row(database, "NEWCO") == (FLOOR, FLOOR)
    calls = len(yahoo.history_calls)
    sync.sync_instrument("NEWCO", 5)
    assert yahoo.history_calls[calls:] == []
    assert stored_dates(database, "NEWCO") == weekdays(date(2026, 11, 2), LAST_SESSION)


@pytest.mark.usefixtures("floor")
def test_a_backward_window_never_restates(database, yahoo):
    yahoo.splits["AAPL"] = [(date(2020, 8, 31), 4.0)]
    yahoo.dividends["AAPL"] = [(date(2019, 5, 10), 0.77)]
    load("AAPL", ASKED)
    before = stored_dates(database, "AAPL")

    calls = len(yahoo.history_calls)
    sync.sync_instrument("AAPL", 5)
    # One fetch, the window: no re-fetch of the stored range.
    assert yahoo.history_calls[calls:] == [("AAPL", *window_below(ASKED))]
    with database.connect() as conn:
        assert conn.execute(sa.select(splits.c.date, splits.c.ratio)).all() == [(date(2020, 8, 31), 4.0)]
        # Older bars come in the provider's current basis.
        close = conn.execute(
            sa.select(daily_bars.c.close).where(daily_bars.c.date == date(2020, 8, 28))
        ).scalar_one()
    assert close == pytest.approx(fake_close(date(2020, 8, 28)) / 4)
    assert stored_dates(database, "AAPL")[-len(before):] == before


# --- the one-off move --------------------------------------------------------


def test_the_one_off_move_lowers_every_since_to_the_floor_without_fetching(
    database, yahoo, history_floor, capsys
):
    # Tracked before the floor existed: each from its App's date.
    load("AAPL", date(2026, 6, 1))
    tracking.record(["SAN.MC"], [], date(2026, 1, 1))  # first load still queued
    tracking.record(["^GSPC"], [], date(1995, 1, 1))  # already earlier than the floor
    history_floor(FLOOR)
    calls = yahoo.provider_calls

    assert tracking.lower_to_floor(dry_run=True) == (2, 1)
    assert tracking_row(database, "AAPL").since == date(2026, 6, 1)

    assert tracking.lower_to_floor() == (2, 1)
    assert tracking_row(database, "AAPL") == (FLOOR, date(2026, 6, 1))
    assert tracking_row(database, "SAN.MC") == (FLOOR, None)
    assert tracking_row(database, "^GSPC") == (date(1995, 1, 1), None)

    # Idempotent.
    assert tracking.lower_to_floor() == (0, 3)
    assert history_floor_cli.main([]) == 0
    out = capsys.readouterr().out
    assert "moved 0 Tracked Instruments" in out and "3 already from it or earlier" in out
    assert "Still to backfill (the Nightly Run fetches one 5-year window of each a night): 3." in out
    assert yahoo.provider_calls == calls
