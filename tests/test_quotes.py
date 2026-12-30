"""Stored Quotes (ADR 0003): the refresh rule and Yahoo's answers (no
database), then refreshing and storing (Postgres, `database` fixture), the
hourly and one-off refresh tasks, and `/v1/quotes` served from storage."""

from datetime import date, datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

from tickbase import quotes, tasks, throttle, tracking, yahoo as yahoo_module
from tickbase.queue import app as queue_app
from tickbase.quotes import StoredQuote, needs_refresh
from tickbase.schema import daily_bars, instruments
from tickbase.schema import quotes as quotes_table
from tickbase.symbols import normalize_symbols

T0 = datetime(2026, 12, 14, 9, 50, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
SINCE = date(2026, 11, 2)
REFRESH_TASK = "tickbase.tasks.refresh_quote"
HOURLY_TASK = "tickbase.tasks.refresh_quotes"
SYNC_TASK = "tickbase.tasks.sync_instrument"


def stored(checked_at=T0, price=1.0):
    return StoredQuote(price=price, currency="USD", as_of=checked_at if price else None, checked_at=checked_at)


# --- the refresh rule ---------------------------------------------------------


def test_a_symbol_with_no_stored_row_needs_a_refresh_tracked_or_not():
    assert needs_refresh(None, tracked=True, at=T0)
    assert needs_refresh(None, tracked=False, at=T0)


def test_a_tracked_symbol_is_left_to_the_hourly_refresh_however_old():
    assert not needs_refresh(stored(), tracked=True, at=T0 + 3 * 24 * HOUR)
    assert not needs_refresh(stored(price=None), tracked=True, at=T0 + 3 * 24 * HOUR)


def test_an_untracked_symbol_is_refreshed_at_most_once_an_hour():
    for price in (1.0, None):  # priced, or mistyped (Yahoo had no price)
        assert not needs_refresh(stored(price=price), tracked=False, at=T0 + HOUR - timedelta(seconds=1))
        assert needs_refresh(stored(price=price), tracked=False, at=T0 + HOUR)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ([" aapl ", "AAPL", "san.mc", ""], ["AAPL", "SAN.MC"]),
        ([], []),
    ],
)
def test_normalize_symbols(raw, expected):
    assert normalize_symbols(raw) == expected


# --- Yahoo's answers ----------------------------------------------------------


def test_last_price_is_the_latest_close(yahoo):
    assert yahoo_module.fetch_last_price("SAN.MC") == 4.512
    assert yahoo.quote_calls == ["SAN.MC"]


def test_no_price_for_unknown_or_unpriced_symbols(yahoo):
    assert yahoo_module.fetch_last_price("NOPE") is None
    assert yahoo_module.fetch_last_price("HALTED") is None  # listed, NaN close


def test_a_throttled_quote_fetch_raises_rate_limited(yahoo):
    yahoo.rate_limited = True
    with pytest.raises(yahoo_module.RateLimited):
        yahoo_module.fetch_last_price("AAPL")


def test_a_failed_quote_fetch_raises(yahoo):
    yahoo.quote_errors["AAPL"] = ConnectionError("yahoo down")
    with pytest.raises(yahoo_module.ProviderError) as info:
        yahoo_module.fetch_last_price("AAPL")
    assert not isinstance(info.value, yahoo_module.RateLimited)


def test_an_empty_request_reads_nothing():
    # No database fixture: an empty request never touches storage.
    assert quotes.lookup([]) == quotes.Lookup(results={}, to_refresh=[])


# --- refreshing and storing (Postgres) ----------------------------------------


def rows(engine):
    with engine.connect() as conn:
        return {r.symbol: r for r in conn.execute(sa.select(quotes_table))}


def store_facts(engine, symbol, currency):
    with engine.begin() as conn:
        conn.execute(sa.insert(instruments).values(symbol=symbol, currency=currency))


@pytest.mark.usefixtures("database")
def test_a_refresh_stores_each_quote_with_its_time(database, yahoo, quote_clock):
    report = quotes.refresh(["SAN.MC", "^GSPC", "NOPE"])
    assert (report.priced, report.unpriced, report.failed) == (2, 1, {})
    stored_rows = rows(database)
    assert (stored_rows["SAN.MC"].price, stored_rows["SAN.MC"].currency) == (4.512, "EUR")
    assert stored_rows["SAN.MC"].as_of == stored_rows["SAN.MC"].checked_at == quote_clock.now
    # Yahoo had no price: checked, nothing to serve.
    assert (stored_rows["NOPE"].price, stored_rows["NOPE"].as_of) == (None, None)
    assert stored_rows["NOPE"].checked_at == quote_clock.now


@pytest.mark.usefixtures("database")
def test_currency_comes_from_stored_facts_then_the_stored_quote_then_yahoo(database, yahoo, quote_clock):
    store_facts(database, "SAN.MC", "EUR")
    quotes.refresh(["SAN.MC", "AAPL"])
    assert yahoo.currency_calls == ["AAPL"]  # SAN.MC's facts are stored
    quotes.refresh(["SAN.MC", "AAPL"])
    assert yahoo.currency_calls == ["AAPL"]  # AAPL's is stored with its Quote
    assert rows(database)["AAPL"].currency == "USD"


@pytest.mark.usefixtures("database")
def test_a_refresh_without_a_price_keeps_the_stored_quote(database, yahoo, quote_clock):
    quotes.refresh(["AAPL"])
    taken = quote_clock.now
    quote_clock.advance(HOUR)
    del yahoo.prices["AAPL"]  # delisted
    quotes.refresh(["AAPL"])
    row = rows(database)["AAPL"]
    assert (row.price, row.as_of, row.checked_at) == (231.5, taken, quote_clock.now)


@pytest.mark.usefixtures("database")
def test_a_failed_fetch_keeps_the_stored_quote_and_is_reported(database, yahoo, quote_clock):
    quotes.refresh(["AAPL", "SAN.MC"])
    taken = quote_clock.now
    quote_clock.advance(HOUR)
    yahoo.quote_errors["AAPL"] = ConnectionError("yahoo down")
    report = quotes.refresh(["AAPL", "SAN.MC"])
    assert list(report.failed) == ["AAPL"] and report.priced == 1
    stored_rows = rows(database)
    assert (stored_rows["AAPL"].as_of, stored_rows["AAPL"].checked_at) == (taken, taken)
    assert stored_rows["SAN.MC"].as_of == quote_clock.now


@pytest.mark.usefixtures("database")
def test_a_refresh_goes_in_chunks(database, yahoo, quote_clock, monkeypatch):
    monkeypatch.setattr(quotes, "QUOTE_CHUNK_SIZE", 2)
    fetched_per_chunk = []
    store = quotes._store

    def counting_store(prices, unpriced, currencies, at):
        fetched_per_chunk.append(len(prices) + len(unpriced))
        store(prices, unpriced, currencies, at)

    monkeypatch.setattr(quotes, "_store", counting_store)
    report = quotes.refresh(["AAPL", "SAN.MC", "^GSPC", "NOPE", "HALTED"])
    assert fetched_per_chunk == [2, 2, 1]
    assert (report.priced, report.unpriced) == (3, 2)


@pytest.mark.usefixtures("database")
def test_a_throttle_midway_backs_off_and_keeps_the_quotes_not_refreshed(
    database, yahoo, quote_clock, throttle_clock, monkeypatch
):
    monkeypatch.setattr(quotes, "QUOTE_CHUNK_SIZE", 2)
    symbols = ["AAPL", "SAN.MC", "^GSPC", "HALTED", "NOPE"]
    quotes.refresh(symbols)
    before = rows(database)
    quote_clock.advance(HOUR)
    yahoo.quote_rate_limited = {"^GSPC"}  # Yahoo throttles in the second chunk
    calls = len(yahoo.quote_calls)
    with pytest.raises(throttle.Throttled) as info:
        quotes.refresh(symbols)
    state = throttle.current()
    assert (state.throttles, info.value.until) == (1, throttle_clock.now + timedelta(minutes=5))
    after = rows(database)
    # The first chunk is refreshed; the throttled Symbol keeps its Quote; the
    # third chunk wasn't fetched.
    assert after["AAPL"].as_of == after["SAN.MC"].as_of == quote_clock.now
    assert after["^GSPC"] == before["^GSPC"]
    assert after["NOPE"] == before["NOPE"]
    assert len(yahoo.quote_calls) == calls + 4

    # While paused nothing reaches Yahoo.
    calls = yahoo.provider_calls
    with pytest.raises(throttle.Throttled):
        quotes.refresh(symbols)
    assert yahoo.provider_calls == calls

    # After the pause a clean refresh resets the backoff.
    yahoo.quote_rate_limited = set()
    throttle_clock.advance(timedelta(minutes=5))
    quotes.refresh(symbols)
    assert throttle.current().throttles == 0
    assert rows(database)["^GSPC"].as_of == quote_clock.now


@pytest.mark.usefixtures("database")
def test_the_hourly_refresh_covers_every_tracked_instrument_only(database, yahoo, quote_clock):
    tracking.record(["SAN.MC", "AAPL"], [], SINCE)
    report = quotes.refresh_tracked()
    assert report.priced == 2
    assert sorted(yahoo.quote_calls) == ["AAPL", "SAN.MC"]
    assert set(rows(database)) == {"AAPL", "SAN.MC"}


# --- the tasks ----------------------------------------------------------------


def jobs(connector, task, status=None):
    return [
        j for j in connector.jobs.values()
        if j["task_name"] == task and (status is None or j["status"] == status)
    ]


@pytest.mark.usefixtures("database")
async def test_the_hourly_task_refreshes_and_stores(database, yahoo, quote_clock, queue_connector):
    tracking.record(["SAN.MC", "AAPL"], [], SINCE)
    async with queue_app.open_async():
        assert await tasks.refresh_quotes(timestamp=0) == "refreshed"
    assert set(rows(database)) == {"AAPL", "SAN.MC"}


@pytest.mark.usefixtures("database")
async def test_a_throttled_hourly_refresh_requeues_itself_for_the_end_of_the_pause(
    database, yahoo, quote_clock, throttle_clock, queue_connector
):
    tracking.record(["SAN.MC", "AAPL"], [], SINCE)
    yahoo.rate_limited = True
    async with queue_app.open_async():
        assert await tasks.refresh_quotes(timestamp=0) == tasks.THROTTLED
        (waiting,) = jobs(queue_connector, HOURLY_TASK, "todo")
        assert waiting["scheduled_at"] == throttle.current().paused_until
        # The hourly run due meanwhile finds it waiting and adds nothing.
        assert not await tasks.queue_quotes_refresh()
    assert rows(database) == {}


@pytest.mark.usefixtures("database")
async def test_a_refresh_too_big_for_one_burst_finishes_and_never_starves_the_syncs(
    database, yahoo, quote_clock, throttle_clock, queue_connector, worker, monkeypatch
):
    """Yahoo throttles every burst of Quotes partway. The refresh used to go
    first after each pause and start over, so it never ended, and the sync
    jobs found every pause already on again: no Daily Bars for days."""
    symbols = ["AAPL", "NEWCO", "SAN.MC", "^GSPC"]
    yahoo.prices["NEWCO"] = 7.0
    tracking.record(symbols, [], SINCE)
    monkeypatch.setattr(quotes, "QUOTE_CHUNK_SIZE", 1)
    fetch, burst = yahoo_module.fetch_last_price, []

    def fetch_in_bursts(symbol):
        if len(burst) == 2:  # Yahoo allows two Quotes between pauses
            raise yahoo_module.RateLimited("429")
        burst.append(symbol)
        return fetch(symbol)

    monkeypatch.setattr(yahoo_module, "fetch_last_price", fetch_in_bursts)
    async with queue_app.open_async():
        await tasks.queue_quotes_refresh()
        await tasks.queue_sync("AAPL")
        await worker()
        assert burst == ["AAPL", "NEWCO"]
        (waiting,) = jobs(queue_connector, HOURLY_TASK, "todo")
        assert waiting["priority"] < 0  # behind the sync jobs from here on
        assert jobs(queue_connector, SYNC_TASK, "todo")

        # The pause ends: the sync runs, then the refresh takes up where it stopped.
        burst.clear()
        quote_clock.advance(timedelta(minutes=5))
        throttle_clock.advance(timedelta(minutes=5))
        await worker()
    assert burst == ["SAN.MC", "^GSPC"]
    assert not jobs(queue_connector, HOURLY_TASK, "todo")
    assert not jobs(queue_connector, SYNC_TASK, "todo")
    with database.connect() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(daily_bars)).scalar_one() > 0
    assert throttle.current().throttles == 0


@pytest.mark.usefixtures("database")
def test_a_refresh_throttled_again_after_some_quotes_doubles_the_pause(
    database, yahoo, quote_clock, throttle_clock, monkeypatch
):
    monkeypatch.setattr(quotes, "QUOTE_CHUNK_SIZE", 1)
    yahoo.quote_rate_limited = {"SAN.MC"}
    for throttles, minutes in ((1, 5), (2, 10)):
        with pytest.raises(throttle.Throttled):
            quotes.refresh(["AAPL", "SAN.MC"])  # AAPL is priced each time
        state = throttle.current()
        assert (state.throttles, state.paused_until) == (throttles, throttle_clock.now + timedelta(minutes=minutes))
        throttle_clock.advance(timedelta(minutes=minutes))


@pytest.mark.usefixtures("database")
def test_a_refresh_starts_with_the_quotes_checked_longest_ago(database, yahoo, quote_clock):
    tracking.record(["AAPL", "SAN.MC", "^GSPC"], [], SINCE)
    quotes.refresh(["AAPL"])
    quote_clock.advance(HOUR)
    quotes.refresh(["SAN.MC"])
    assert quotes.tracked_symbols() == ["^GSPC", "AAPL", "SAN.MC"]
    assert quotes.tracked_symbols(not_since=quote_clock.now) == ["^GSPC", "AAPL"]


@pytest.mark.usefixtures("database")
async def test_a_throttled_one_off_refresh_requeues_itself(
    database, yahoo, quote_clock, throttle_clock, queue_connector, worker
):
    yahoo.rate_limited = True
    async with queue_app.open_async():
        assert await tasks.queue_quote_refresh("AAPL")
        await worker()
    (done,) = jobs(queue_connector, REFRESH_TASK, "succeeded")
    (waiting,) = jobs(queue_connector, REFRESH_TASK, "todo")
    assert (waiting["args"], waiting["scheduled_at"]) == ({"symbol": "AAPL"}, throttle.current().paused_until)
    assert (waiting["queueing_lock"], waiting["attempts"]) == ("refresh_quote:AAPL", 0)
    assert rows(database) == {}


@pytest.mark.usefixtures("database")
def test_a_one_off_refresh_fetches_only_what_still_needs_it(database, yahoo, quote_clock):
    tracking.record(["AAPL"], [], SINCE)
    quotes.refresh(["AAPL"])  # the hourly refresh got there first
    calls = yahoo.provider_calls
    assert quotes.refresh_if_needed("AAPL") == "not_needed"
    assert yahoo.provider_calls == calls
    assert quotes.refresh_if_needed("SAN.MC", last_attempt=False) == "priced"


@pytest.mark.usefixtures("database")
def test_a_new_symbols_first_answer_without_a_price_is_retried_until_the_last_attempt(database, yahoo, quote_clock):
    # yfinance reports some failed lookups as an unknown Symbol, so one
    # empty answer isn't taken for "no price".
    with pytest.raises(yahoo_module.ProviderError):
        quotes.refresh_if_needed("NOPE", last_attempt=False)
    assert rows(database) == {}
    assert quotes.refresh_if_needed("NOPE", last_attempt=True) == "no_price"
    assert rows(database)["NOPE"].checked_at == quote_clock.now


@pytest.mark.usefixtures("database")
async def test_a_symbol_yahoo_keeps_failing_on_is_recorded_once_its_retries_are_spent(
    database, yahoo, quote_clock, queue_connector, worker
):
    yahoo.quote_errors["AAPL"] = ConnectionError("yahoo down")
    async with queue_app.open_async():
        assert await tasks.queue_quote_refresh("AAPL")
        for _ in range(tasks.DEFAULT_RETRY.max_attempts + 1):
            await worker()
    (job,) = jobs(queue_connector, REFRESH_TASK)
    assert job["status"] == "succeeded"
    assert len(yahoo.quote_calls) == tasks.DEFAULT_RETRY.max_attempts + 1
    row = rows(database)["AAPL"]
    assert (row.price, row.checked_at) == (None, quote_clock.now)
    # Asked for again within the hour, it isn't queued again.
    assert quotes.lookup(["AAPL"]).to_refresh == []


def test_api_startup_queues_one_full_refresh(queue_connector):
    from fastapi.testclient import TestClient

    from tickbase.main import app

    for _ in range(2):  # a restart while it still waits adds nothing
        with TestClient(app):
            pass
    (job,) = jobs(queue_connector, HOURLY_TASK)
    assert job["status"] == "todo" and job["priority"] == tasks.QUOTES_PRIORITY


# --- /v1/quotes, served from storage --------------------------------------------


def ask(client, auth_headers, *symbols):
    response = client.post("/v1/quotes", json={"symbols": list(symbols)}, headers=auth_headers)
    assert response.status_code == 200
    return response.json()


@pytest.mark.usefixtures("database")
def test_stored_quotes_are_served_with_their_time_without_calling_yahoo(
    client, auth_headers, yahoo, quote_clock, monkeypatch
):
    tracking.record(["SAN.MC", "^GSPC", "HALTED"], [], SINCE)
    quotes.refresh_tracked()
    monkeypatch.setattr(yahoo_module, "yf", None)  # Yahoo unreachable from here on
    taken = quote_clock.now.isoformat().replace("+00:00", "Z")
    quote_clock.advance(3 * HOUR)
    assert ask(client, auth_headers, "san.mc", "^GSPC", "HALTED", "SAN.MC") == {
        "quotes": {
            "SAN.MC": {"price": 4.512, "currency": "EUR", "as_of": taken},
            "^GSPC": {"price": 6050.25, "currency": "USD", "as_of": taken},
        },
        "errors": {"HALTED": {"error": "no_price"}},
    }


@pytest.mark.usefixtures("database", "yahoo_unreachable")
def test_quotes_never_call_yahoo_while_the_request_waits(client, auth_headers, queue_connector):
    assert ask(client, auth_headers, "AAPL", "NOPE") == {
        "quotes": {},
        "errors": {"AAPL": {"error": "pending"}, "NOPE": {"error": "pending"}},
    }


@pytest.mark.usefixtures("database")
async def test_a_new_symbol_is_pending_once_queued_once_and_priced_once_refreshed(
    auth_headers, yahoo, quote_clock, queue_connector, worker
):
    from httpx import ASGITransport, AsyncClient

    from tickbase.main import app

    async with queue_app.open_async(), AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:

        async def ask_async(*symbols):
            response = await client.post("/v1/quotes", json={"symbols": list(symbols)}, headers=auth_headers)
            assert response.status_code == 200
            return response.json()

        assert (await ask_async("AAPL"))["errors"] == {"AAPL": {"error": "pending"}}
        assert (await ask_async("aapl", "AAPL"))["errors"] == {"AAPL": {"error": "pending"}}
        (job,) = jobs(queue_connector, REFRESH_TASK)
        assert (job["args"], job["queueing_lock"]) == ({"symbol": "AAPL"}, "refresh_quote:AAPL")
        assert yahoo.provider_calls == 0

        await worker()
        assert (await ask_async("AAPL"))["quotes"]["AAPL"]["price"] == 231.5
        assert len(jobs(queue_connector, REFRESH_TASK)) == 1


@pytest.mark.usefixtures("database")
async def test_mistyped_symbols_are_checked_at_most_once_an_hour_while_asked(
    auth_headers, yahoo, quote_clock, queue_connector, worker
):
    from httpx import ASGITransport, AsyncClient

    from tickbase.main import app

    tracking.record(["AAPL"], [], SINCE)
    quotes.refresh_tracked()
    async with queue_app.open_async(), AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:

        async def ask_async(*symbols):
            response = await client.post("/v1/quotes", json={"symbols": list(symbols)}, headers=auth_headers)
            return response.json()

        await ask_async("AAPL", "NOPE")
        while jobs(queue_connector, REFRESH_TASK, "todo"):  # its retries
            await worker()
        assert (await ask_async("NOPE"))["errors"] == {"NOPE": {"error": "no_price"}}
        assert len(jobs(queue_connector, REFRESH_TASK)) == 1  # not again within the hour
        nope_calls = yahoo.quote_calls.count("NOPE")
        assert nope_calls == tasks.DEFAULT_RETRY.max_attempts + 1

        quote_clock.advance(HOUR)
        await ask_async("AAPL", "NOPE")
        # The tracked Symbol is the hourly refresh's; the untracked one is
        # checked again.
        assert [j["args"]["symbol"] for j in jobs(queue_connector, REFRESH_TASK)] == ["NOPE", "NOPE"]
        # Now that it has a row, one answer without a price is enough.
        await worker()
        assert yahoo.quote_calls.count("NOPE") == nope_calls + 1


@pytest.mark.usefixtures("database")
def test_a_symbol_longer_than_any_yahoo_symbol_is_never_stored_or_queued(client, auth_headers, queue_connector):
    too_long = "X" * 33
    assert ask(client, auth_headers, too_long)["errors"] == {too_long: {"error": "no_price"}}
    assert jobs(queue_connector, REFRESH_TASK) == []
