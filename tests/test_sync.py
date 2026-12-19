"""Loading history into Postgres: chunked first loads, resuming after a crash,
extending backwards, the forward gap and the per-Symbol lock.
Needs Postgres (`database` fixture)."""

import threading
from datetime import date

import pytest
import sqlalchemy as sa

from tests.conftest import LAST_SESSION, fake_close, weekdays
from tickbase import sync, tracking
from tickbase.schema import daily_bars, instruments, tracked_instruments
from tickbase.yahoo import ProviderError

pytestmark = pytest.mark.usefixtures("database")


def stored(engine, symbol):
    with engine.connect() as conn:
        return conn.execute(
            sa.select(daily_bars.c.date, daily_bars.c.close, daily_bars.c.adj_close)
            .where(daily_bars.c.symbol == symbol)
            .order_by(daily_bars.c.date)
        ).all()


def stored_dates(engine, symbol):
    return [row.date for row in stored(engine, symbol)]


def loaded_since(engine, symbol):
    with engine.connect() as conn:
        return conn.execute(
            sa.select(tracked_instruments.c.loaded_since).where(tracked_instruments.c.symbol == symbol)
        ).scalar_one_or_none()


def test_first_load_stores_every_finished_session_from_since(database, yahoo):
    tracking.record(["SAN.MC"], [], date(2026, 1, 1))
    assert sync.sync_instrument("SAN.MC", 5) == "ready"
    rows = stored(database, "SAN.MC")
    assert [r.date for r in rows] == weekdays(date(2026, 1, 1), LAST_SESSION)
    assert rows[-1].close == fake_close(LAST_SESSION)
    assert rows[-1].adj_close == round(fake_close(LAST_SESSION) * 0.9, 4)
    assert loaded_since(database, "SAN.MC") == date(2026, 1, 1)
    with database.connect() as conn:
        assert conn.execute(sa.select(instruments.c.currency).where(instruments.c.symbol == "SAN.MC")).scalar() == "EUR"


def test_first_load_commits_newest_window_first(database, yahoo, monkeypatch):
    monkeypatch.setattr(sync, "WINDOW_DAYS", 30)
    tracking.record(["AAPL"], [], date(2026, 6, 1))
    sync.sync_instrument("AAPL", 5, asked_since=date(2026, 6, 1))
    starts = [start for _, start, _ in yahoo.history_calls]
    assert starts == sorted(starts, reverse=True)
    assert len(starts) > 5


def test_killed_mid_load_leaves_a_contiguous_series_that_finishes_on_rerun(database, yahoo, monkeypatch):
    monkeypatch.setattr(sync, "WINDOW_DAYS", 30)
    since = date(2026, 1, 1)
    tracking.record(["AAPL"], [], since)

    yahoo.fail_history_after = 3  # the worker dies during the fourth window
    with pytest.raises(ProviderError):
        sync.sync_instrument("AAPL", 5, asked_since=since)

    partial = stored_dates(database, "AAPL")
    assert partial, "the first windows were committed"
    # Contiguous: exactly the provider's sessions between the stored bounds,
    # ending at the last finished session (it grew outward from there).
    assert partial == weekdays(partial[0], LAST_SESSION)
    assert partial[0] > since
    assert loaded_since(database, "AAPL") is None

    # The restarted worker recomputes the gap from what is stored.
    yahoo.fail_history_after = None
    calls_before = len(yahoo.history_calls)
    assert sync.sync_instrument("AAPL", 5, asked_since=since) == "ready"
    resumed = yahoo.history_calls[calls_before:]
    assert all(end < partial[0] for _, _, end in resumed), "nothing stored is fetched again"

    complete = stored_dates(database, "AAPL")
    assert complete == weekdays(since, LAST_SESSION)  # no gaps, no duplicates
    assert loaded_since(database, "AAPL") == since


def test_rerun_of_a_loaded_series_fetches_nothing(database, yahoo):
    tracking.record(["AAPL"], [], date(2026, 1, 1))
    sync.sync_instrument("AAPL", 5)
    calls = len(yahoo.history_calls)
    sync.sync_instrument("AAPL", 5)
    assert len(yahoo.history_calls) == calls


def test_history_before_listing_is_asked_for_once(database, yahoo):
    tracking.record(["NEWCO"], [], date(2020, 1, 1))
    sync.sync_instrument("NEWCO", 5, asked_since=date(2020, 1, 1))
    assert stored_dates(database, "NEWCO") == weekdays(date(2026, 11, 2), LAST_SESSION)
    calls = len(yahoo.history_calls)
    sync.sync_instrument("NEWCO", 5, asked_since=date(2020, 1, 1))
    assert len(yahoo.history_calls) == calls


def test_earlier_since_extends_backwards_fetching_only_the_gap(database, yahoo):
    tracking.record(["AAPL"], [], date(2026, 6, 1))
    sync.sync_instrument("AAPL", 5)
    calls = len(yahoo.history_calls)

    assert tracking.record(["AAPL"], [], date(2026, 1, 1)) == ["AAPL"]
    sync.sync_instrument("AAPL", 5)
    assert yahoo.history_calls[calls:] == [("AAPL", date(2026, 1, 1), date(2026, 5, 31))]
    assert stored_dates(database, "AAPL") == weekdays(date(2026, 1, 1), LAST_SESSION)


def test_later_since_never_shrinks_tracking(database, yahoo):
    tracking.record(["AAPL"], [], date(2026, 1, 1))
    sync.sync_instrument("AAPL", 5)
    assert tracking.record(["AAPL"], [], date(2026, 6, 1)) == []
    with database.connect() as conn:
        assert conn.execute(sa.select(tracked_instruments.c.since)).scalar() == date(2026, 1, 1)


def test_forward_gap_is_filled_with_finished_sessions(database, yahoo, clock):
    tracking.record(["AAPL"], [], date(2026, 11, 1))
    sync.sync_instrument("AAPL", 5)
    later = date(2026, 12, 18)  # Friday: Thursday's session is finished
    clock(later)
    yahoo.today = later
    sync.sync_instrument("AAPL", 5)
    assert stored_dates(database, "AAPL") == weekdays(date(2026, 11, 1), date(2026, 12, 17))
    assert yahoo.history_calls[-1] == ("AAPL", date(2026, 12, 12), date(2026, 12, 17))


def test_index_instruments_are_stored_like_any_other(database, yahoo):
    tracking.record(["^GSPC"], [], date(2026, 12, 1))
    assert sync.sync_instrument("^GSPC", 5) == "ready"
    assert stored_dates(database, "^GSPC") == weekdays(date(2026, 12, 1), LAST_SESSION)
    with database.connect() as conn:
        assert conn.execute(sa.select(instruments.c.instrument_type)).scalar() == "index"


def test_unknown_symbol_is_dropped_from_tracking(database, yahoo):
    tracking.record(["NOPE"], [], date(2026, 1, 1))
    assert sync.sync_instrument("NOPE", 5) == "not_found"
    assert loaded_since(database, "NOPE") is None
    with database.connect() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(tracked_instruments)).scalar() == 0
    assert yahoo.history_calls == []


def test_unknown_symbol_can_be_kept_tracked_for_another_answer(database, yahoo):
    # Yahoo sometimes answers a real Symbol with empty facts: a job asks
    # again (retries) before untracking it.
    tracking.record(["NOPE"], [], date(2026, 1, 1))
    with pytest.raises(sync.SymbolUnknown):
        sync.sync_instrument("NOPE", 5, untrack_unknown=False)
    assert loaded_since(database, "NOPE") is None
    with database.connect() as conn:
        assert conn.execute(sa.select(tracked_instruments.c.symbol)).scalar() == "NOPE"


def test_untracked_symbol_is_not_loaded(database, yahoo):
    assert sync.sync_instrument("AAPL", 5) == "untracked"
    assert yahoo.provider_calls == 0


def test_a_symbol_held_by_another_loader_times_out(database, yahoo):
    tracking.record(["AAPL"], [], date(2026, 1, 1))
    with database.connect() as holder, sync.symbol_lock(holder, "AAPL", 5):
        with pytest.raises(sync.SymbolBusy):
            sync.sync_instrument("AAPL", 0.2)
    assert yahoo.provider_calls == 0
    # Released: the next loader gets it.
    assert sync.sync_instrument("AAPL", 5) == "ready"


def test_concurrent_loaders_fetch_a_symbol_once(database, yahoo):
    tracking.record(["AAPL"], [], date(2026, 1, 1))
    yahoo.history_delay = 0.3
    outcomes = []
    threads = [
        threading.Thread(target=lambda: outcomes.append(sync.sync_instrument("AAPL", 10)))
        for _ in range(3)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outcomes == ["ready"] * 3
    assert yahoo.info_calls == ["AAPL"]
    assert [c[0] for c in yahoo.history_calls] == ["AAPL"]
    assert stored_dates(database, "AAPL") == weekdays(date(2026, 1, 1), LAST_SESSION)
