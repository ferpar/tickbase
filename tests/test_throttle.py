"""Backing off when Yahoo throttles: the backoff schedule and state rules
(no database), then the shared state and the loaders' guard (Postgres,
`database` fixture)."""

from datetime import date, datetime, timedelta, timezone

import pytest

from tickbase import sync, throttle, tracking
from tickbase.throttle import Throttle, after_success, after_throttle, backoff

T0 = datetime(2026, 12, 15, 5, 0, tzinfo=timezone.utc)
MIN = timedelta(minutes=1)


def test_backoff_starts_at_5_minutes_doubles_and_caps_at_2_hours():
    assert [backoff(n) for n in range(1, 9)] == [
        5 * MIN, 10 * MIN, 20 * MIN, 40 * MIN, 80 * MIN, 120 * MIN, 120 * MIN, 120 * MIN,
    ]
    assert backoff(1000) == timedelta(hours=2)


def test_a_first_throttle_pauses_for_5_minutes():
    state = after_throttle(Throttle(), T0, "429")
    assert state == Throttle(
        throttles=1, paused_until=T0 + 5 * MIN, first_throttled_at=T0, last_throttled_at=T0, last_error="429"
    )
    assert state.paused(T0 + 4 * MIN)
    assert not state.paused(T0 + 5 * MIN)


def test_a_throttle_after_the_pause_doubles_it():
    state = after_throttle(Throttle(), T0, "429")
    later = T0 + 5 * MIN
    state = after_throttle(state, later, "429 again")
    assert (state.throttles, state.paused_until) == (2, later + 10 * MIN)
    assert state.first_throttled_at == T0  # the streak's start
    assert (state.last_throttled_at, state.last_error) == (later, "429 again")


def test_a_throttle_during_the_pause_does_not_escalate_it():
    state = after_throttle(Throttle(), T0, "429")
    again = after_throttle(state, T0 + MIN, "a call that raced the pause")
    assert (again.throttles, again.paused_until) == (1, T0 + 5 * MIN)
    assert again.last_throttled_at == T0 + MIN


def test_a_clean_fetch_resets_the_backoff_but_keeps_the_record():
    state = Throttle()
    at = T0
    for _ in range(4):
        state = after_throttle(state, at, "429")
        at = state.paused_until
    assert state.throttles == 4
    state = after_success(state)
    assert (state.throttles, state.paused_until, state.first_throttled_at) == (0, None, None)
    assert state.last_throttled_at is not None and state.last_error == "429"
    assert not state.paused(at)
    # The next throttle starts over at 5 minutes.
    assert after_throttle(state, at, "429").paused_until == at + 5 * MIN


# --- shared state and the loaders (Postgres) ----------------------------------

SINCE = date(2026, 11, 2)


@pytest.mark.usefixtures("database")
def test_the_state_is_stored_and_shared(throttle_clock):
    assert throttle.current() == Throttle()
    first = throttle.record_throttle("429")
    assert first.paused_until == throttle_clock.now + 5 * MIN
    assert throttle.current() == first

    # Met again during the pause: no escalation.
    throttle_clock.advance(MIN)
    assert throttle.record_throttle("429").throttles == 1

    throttle_clock.advance(5 * MIN)
    assert throttle.record_throttle("429").paused_until == throttle_clock.now + 10 * MIN

    throttle.clear()
    state = throttle.current()
    assert (state.throttles, state.paused_until) == (0, None)
    assert state.last_error == "429"


@pytest.mark.usefixtures("database")
def test_a_sync_that_meets_a_throttle_records_it_and_keeps_the_symbol(yahoo, throttle_clock):
    tracking.record(["AAPL"], [], SINCE)
    yahoo.rate_limited = True
    with pytest.raises(throttle.Throttled) as raised:
        sync.sync_instrument("AAPL", 5)
    assert raised.value.until == throttle_clock.now + 5 * MIN
    assert isinstance(raised.value, sync.ProviderError)  # inline `track` queues it
    assert throttle.current().throttles == 1
    # Yahoo said nothing about the Symbol: it is still tracked.
    assert tracking.record(["AAPL"], [], SINCE) == ["AAPL"]


@pytest.mark.usefixtures("database")
def test_while_paused_syncs_do_not_call_yahoo(yahoo, throttle_clock):
    tracking.record(["AAPL"], ["EUR"], SINCE)
    throttle.record_throttle("429")
    calls = yahoo.provider_calls
    with pytest.raises(throttle.Throttled):
        sync.sync_instrument("AAPL", 5)
    with pytest.raises(throttle.Throttled):
        sync.sync_currency("EUR", 5)
    assert yahoo.provider_calls == calls

    # Once the pause is over they run, and the clean fetch resets the backoff.
    throttle_clock.advance(5 * MIN)
    assert sync.sync_instrument("AAPL", 5) == "ready"
    assert throttle.current().throttles == 0


@pytest.mark.usefixtures("database")
def test_a_sync_with_nothing_to_fetch_does_not_reset_the_backoff(yahoo, throttle_clock):
    tracking.record(["AAPL"], [], SINCE)
    assert sync.sync_instrument("AAPL", 5) == "ready"
    throttle.record_throttle("429")
    throttle_clock.advance(5 * MIN)
    calls = yahoo.provider_calls
    # Already up to date: no call to Yahoo, so nothing says it let up.
    assert sync.sync_instrument("AAPL", 5) == "ready"
    assert yahoo.provider_calls == calls
    assert throttle.current().throttles == 1


@pytest.mark.usefixtures("database")
def test_a_throttled_inline_load_is_queued(yahoo, throttle_clock):
    tracking.record(["AAPL"], [], SINCE)
    yahoo.rate_limited = True
    assert tracking.load_inline("AAPL", SINCE) == "queued"
    assert throttle.current().throttles == 1
