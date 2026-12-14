"""Gap planning, windows, staleness and which Instruments a Nightly Run
queues: pure functions, no database."""

from datetime import date, timedelta

import pytest

from tests.conftest import TODAY
from tickbase import finished_bars
from tickbase.nightly import STALE_CHECK_INTERVAL_DAYS, TrackedState, is_due
from tickbase.sync import Gaps, plan_gaps, windows
from tickbase.tracking import is_stale

YESTERDAY = TODAY - timedelta(days=1)  # Sunday 2026-12-13
FRIDAY = date(2026, 12, 11)


def test_never_loaded_symbol_is_one_backward_gap():
    assert plan_gaps(date(2020, 1, 1), None, None, None, TODAY) == Gaps(
        backward=(date(2020, 1, 1), YESTERDAY), forward=None
    )


def test_since_in_the_future_has_nothing_to_load():
    assert plan_gaps(TODAY, None, None, None, TODAY) == Gaps(None, None)


def test_up_to_date_series_has_no_gaps():
    # Friday is the newest bar that can exist on a Monday.
    assert plan_gaps(date(2020, 1, 1), date(2020, 1, 1), date(2020, 1, 2), FRIDAY, TODAY) == Gaps(None, None)


def test_earlier_since_is_a_backward_gap_before_what_was_loaded():
    gaps = plan_gaps(date(2015, 1, 1), date(2020, 1, 1), date(2020, 1, 2), FRIDAY, TODAY)
    assert gaps.backward == (date(2015, 1, 1), date(2019, 12, 31))


def test_range_the_provider_had_nothing_for_is_not_asked_again():
    # Tracked from 2000, listed in 2020: loaded_since remembers the provider
    # was asked back to 2000.
    assert plan_gaps(date(2000, 1, 1), date(2000, 1, 1), date(2020, 3, 2), FRIDAY, TODAY).backward is None


def test_first_load_interrupted_resumes_before_the_earliest_bar():
    # Newest windows committed, loaded_since not set yet.
    gaps = plan_gaps(date(2000, 1, 1), None, date(2021, 6, 1), FRIDAY, TODAY)
    assert gaps == Gaps(backward=(date(2000, 1, 1), date(2021, 5, 31)), forward=None)


def test_extension_interrupted_resumes_before_the_earliest_bar():
    gaps = plan_gaps(date(2000, 1, 1), date(2010, 1, 1), date(2008, 1, 2), FRIDAY, TODAY)
    assert gaps.backward == (date(2000, 1, 1), date(2008, 1, 1))


def test_forward_gap_after_the_latest_bar():
    gaps = plan_gaps(date(2020, 1, 1), date(2020, 1, 1), date(2020, 1, 2), date(2026, 12, 1), TODAY)
    assert gaps.forward == (date(2026, 12, 2), YESTERDAY)


def test_loaded_but_empty_series_asks_again_forward():
    gaps = plan_gaps(date(2026, 1, 1), date(2026, 1, 1), None, None, TODAY)
    assert gaps == Gaps(backward=None, forward=(date(2026, 1, 1), YESTERDAY))


@pytest.mark.parametrize("newest_first", [True, False])
def test_windows_cover_the_range_exactly_and_contiguously(newest_first):
    start, end = date(2020, 1, 1), date(2020, 3, 15)
    parts = windows(start, end, newest_first, size_days=30)
    ordered = sorted(parts)
    assert ordered[0][0] == start and ordered[-1][1] == end
    for (_, hi), (lo, _) in zip(ordered, ordered[1:]):
        assert lo == hi + timedelta(days=1)
    assert all((hi - lo).days < 30 for lo, hi in parts)
    # Backward gaps grow outward from stored data: newest window first.
    assert parts == (sorted(parts, reverse=True) if newest_first else ordered)


def test_single_day_window():
    assert windows(date(2020, 1, 1), date(2020, 1, 1), True) == [(date(2020, 1, 1), date(2020, 1, 1))]


@pytest.mark.parametrize(
    "start, end, expected",
    [
        (date(2026, 12, 11), date(2026, 12, 14), 1),  # Fri → Mon
        (date(2026, 12, 7), date(2026, 12, 13), 4),  # Mon → Sun
        (date(2026, 11, 30), date(2026, 12, 14), 10),
        (date(2026, 12, 14), date(2026, 12, 14), 0),
        (date(2026, 12, 14), date(2026, 12, 1), 0),
    ],
)
def test_weekdays_between(start, end, expected):
    assert finished_bars.weekdays_between(start, end) == expected


def test_last_weekday_before():
    assert finished_bars.last_weekday_before(TODAY) == FRIDAY
    assert finished_bars.last_weekday_before(date(2026, 12, 16)) == date(2026, 12, 15)


def test_stale_after_about_ten_trading_days():
    # Last finished session is Friday 12-11. Latest bar 11-30: nine sessions
    # missed (12-01..12-11). Latest bar 11-27: ten missed (11-30..12-11).
    assert not is_stale(date(2026, 11, 30), date(2020, 1, 1), TODAY)
    assert is_stale(date(2026, 11, 27), date(2020, 1, 1), TODAY)


def test_stale_without_bars_counts_from_since():
    assert not is_stale(None, date(2026, 12, 7), TODAY)
    assert is_stale(None, date(2026, 1, 1), TODAY)


# --- the Nightly Run: which Tracked Instruments are due ----------------------

LONG_AGO = date(2026, 11, 2)  # well over 10 sessions before TODAY


def state(loaded_since=date(2020, 1, 1), latest=FRIDAY, last_queued_on=None):
    return TrackedState("AAPL", date(2020, 1, 1), loaded_since, latest, last_queued_on)


def test_a_fresh_instrument_is_due_every_night():
    assert is_due(state(last_queued_on=YESTERDAY), TODAY)


def test_an_instrument_whose_first_load_never_finished_is_always_due():
    assert is_due(state(loaded_since=None, latest=None, last_queued_on=YESTERDAY), TODAY)


@pytest.mark.parametrize(
    "days_since_queued, due",
    [(None, True), (1, False), (STALE_CHECK_INTERVAL_DAYS - 1, False), (STALE_CHECK_INTERVAL_DAYS, True)],
)
def test_a_stale_instrument_is_due_about_weekly(days_since_queued, due):
    queued = None if days_since_queued is None else TODAY - timedelta(days=days_since_queued)
    assert is_due(state(latest=LONG_AGO, last_queued_on=queued), TODAY) is due
