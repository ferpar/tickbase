"""POST /v1/instruments/track and GET /v1/instruments, end to end through the
api, the queue (in memory) and Postgres (`database` fixture)."""

import threading
from datetime import date

import httpx
import pytest
import sqlalchemy as sa

from tests.conftest import LAST_SESSION, weekdays
from tickbase import tasks, tracking
from tickbase.main import app
from tickbase.queue import app as queue_app
from tickbase.schema import tracked_currencies, tracked_instruments

pytestmark = pytest.mark.usefixtures("database")

SINCE = "2026-11-02"


def track(client, headers, symbols, since=SINCE, currencies=()):
    response = client.post(
        "/v1/instruments/track",
        json={"symbols": symbols, "currencies": list(currencies), "since": since},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()


def read_bars(client, headers, symbols, since=SINCE, fields=("close",)):
    response = client.post(
        "/v1/bars/query", json={"symbols": symbols, "since": since, "fields": list(fields)}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


def queued_symbols(queue_connector):
    return sorted(
        job["args"]["symbol"]
        for job in queue_connector.jobs.values()
        if job["task_name"] == "tickbase.tasks.sync_instrument" and job["status"] == "todo"
    )


def test_tracking_a_new_symbol_returns_with_its_bars_readable(client, yahoo, auth_headers, queue_connector):
    assert track(client, auth_headers, ["san.mc"]) == {
        "symbols": {"SAN.MC": {"status": "ready"}},
        "currencies": {},
    }
    assert queued_symbols(queue_connector) == []
    yahoo_calls = yahoo.provider_calls

    body = read_bars(client, auth_headers, ["SAN.MC"])
    series = body["bars"]["SAN.MC"]
    assert series["status"] == "ok"
    assert series["date"] == [d.isoformat() for d in weekdays(date(2026, 11, 2), LAST_SESSION)]
    assert body["as_of"] == LAST_SESSION.isoformat()
    assert yahoo.provider_calls == yahoo_calls  # reading never fetches


async def test_tracking_many_returns_quickly_and_the_rest_load_in_jobs(yahoo, auth_headers, queue_connector):
    symbols = ["SAN.MC", "AAPL", "^GSPC", "NEWCO"]
    async with queue_app.open_async():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            response = await client.post(
                "/v1/instruments/track", json={"symbols": symbols, "since": SINCE}, headers=auth_headers
            )
            statuses = {s: v["status"] for s, v in response.json()["symbols"].items()}
            assert statuses == {"SAN.MC": "ready", "AAPL": "ready", "^GSPC": "ready", "NEWCO": "queued"}
            # Only the inline Symbols were fetched during the call.
            assert {c[0] for c in yahoo.history_calls} == {"SAN.MC", "AAPL", "^GSPC"}
            assert queued_symbols(queue_connector) == ["NEWCO"]

            before = (await client.post(
                "/v1/bars/query", json={"symbols": ["NEWCO"], "since": SINCE, "fields": ["close"]},
                headers=auth_headers,
            )).json()
            assert before["bars"]["NEWCO"] == {"status": "pending", "date": [], "close": []}

            # The worker runs the queued job.
            await queue_app.run_worker_async(wait=False, install_signal_handlers=False)
            assert queued_symbols(queue_connector) == []

            after = (await client.post(
                "/v1/bars/query", json={"symbols": ["NEWCO"], "since": SINCE, "fields": ["close"]},
                headers=auth_headers,
            )).json()
    assert after["bars"]["NEWCO"]["status"] == "ok"
    assert after["bars"]["NEWCO"]["date"] == [d.isoformat() for d in weekdays(date(2026, 11, 2), LAST_SESSION)]


def test_inline_limit(client, yahoo, auth_headers, queue_connector, monkeypatch):
    monkeypatch.setattr(tracking, "TRACK_INLINE_LIMIT", 1)
    body = track(client, auth_headers, ["AAPL", "SAN.MC", "^GSPC"])
    assert [v["status"] for v in body["symbols"].values()] == ["ready", "queued", "queued"]
    assert queued_symbols(queue_connector) == ["SAN.MC", "^GSPC"]


def test_queued_symbol_is_queued_once(client, yahoo, auth_headers, queue_connector, monkeypatch):
    monkeypatch.setattr(tracking, "TRACK_INLINE_LIMIT", 0)
    track(client, auth_headers, ["AAPL"])
    track(client, auth_headers, ["AAPL"])
    assert queued_symbols(queue_connector) == ["AAPL"]
    jobs = [j for j in queue_connector.jobs.values() if j["task_name"] == "tickbase.tasks.sync_instrument"]
    assert jobs[0]["queueing_lock"] == tasks.queueing_lock_for("AAPL")


def test_tracking_a_known_symbol_again_fetches_nothing(client, yahoo, auth_headers, queue_connector):
    track(client, auth_headers, ["AAPL"])
    calls = yahoo.provider_calls
    assert track(client, auth_headers, ["AAPL"])["symbols"] == {"AAPL": {"status": "ready"}}
    assert yahoo.provider_calls == calls
    assert queued_symbols(queue_connector) == []


def test_tracking_with_an_earlier_since_extends_history_backwards(client, yahoo, auth_headers):
    track(client, auth_headers, ["AAPL"], since="2026-12-01")
    assert track(client, auth_headers, ["AAPL"], since="2026-11-02")["symbols"]["AAPL"]["status"] == "ready"
    series = read_bars(client, auth_headers, ["AAPL"], since="2026-01-01")["bars"]["AAPL"]
    assert series["date"][0] == "2026-11-02"
    assert len(series["date"]) == len(weekdays(date(2026, 11, 2), LAST_SESSION))


def test_concurrent_track_calls_fetch_a_symbol_once(client, yahoo, auth_headers):
    yahoo.history_delay = 0.3
    results = []

    def call():
        results.append(track(client, auth_headers, ["AAPL"]))

    threads = [threading.Thread(target=call) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [r["symbols"]["AAPL"]["status"] for r in results] == ["ready"] * 3
    assert yahoo.info_calls == ["AAPL"]
    assert len(yahoo.history_calls) == 1


def test_inline_load_waiting_too_long_is_queued(client, yahoo, auth_headers, queue_connector, database, monkeypatch):
    from tickbase import sync

    monkeypatch.setattr(tracking, "INLINE_LOCK_TIMEOUT_SECONDS", 0.2)
    with database.connect() as holder, sync.symbol_lock(holder, "AAPL", 5):
        body = track(client, auth_headers, ["AAPL"])
    assert body["symbols"]["AAPL"] == {"status": "queued"}
    assert queued_symbols(queue_connector) == ["AAPL"]


def test_provider_failure_inline_falls_back_to_the_queue(client, yahoo, auth_headers, queue_connector):
    yahoo.history_error = ConnectionError("down")
    assert track(client, auth_headers, ["AAPL"])["symbols"]["AAPL"] == {"status": "queued"}
    assert queued_symbols(queue_connector) == ["AAPL"]


def test_unknown_symbol_is_not_found_and_not_tracked(client, yahoo, auth_headers, queue_connector, database):
    assert track(client, auth_headers, ["NOPE"])["symbols"] == {"NOPE": {"status": "not_found"}}
    assert read_bars(client, auth_headers, ["NOPE"])["bars"]["NOPE"]["status"] == "untracked"
    with database.connect() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(tracked_instruments)).scalar() == 0


def tracked_currency_rows(database):
    with database.connect() as conn:
        return dict(conn.execute(sa.select(tracked_currencies.c.currency, tracked_currencies.c.since)).all())


def queued_currencies(queue_connector):
    return sorted(
        job["args"]["currency"]
        for job in queue_connector.jobs.values()
        if job["task_name"] == "tickbase.tasks.sync_currency" and job["status"] == "todo"
    )


def test_currencies_are_tracked_and_queued(client, yahoo, auth_headers, database, queue_connector):
    body = track(client, auth_headers, [], currencies=["EUR", "GBp", "USD"], since="2026-06-01")
    assert body == {
        "symbols": {},
        "currencies": {"EUR": {"status": "queued"}, "GBp": {"status": "queued"}, "USD": {"status": "ready"}},
    }
    track(client, auth_headers, [], currencies=["EUR"], since="2026-01-01")
    track(client, auth_headers, [], currencies=["EUR"], since="2026-09-01")
    # GBp is tracked as GBP; USD, the anchor, isn't tracked.
    assert tracked_currency_rows(database) == {"EUR": date(2026, 1, 1), "GBP": date(2026, 6, 1)}
    assert queued_currencies(queue_connector) == ["EUR", "GBP"]  # each once
    assert jobs_have_currency_locks(queue_connector)
    assert yahoo.provider_calls == 0


def jobs_have_currency_locks(queue_connector):
    return all(
        job["queueing_lock"] == tasks.currency_queueing_lock_for(job["args"]["currency"])
        for job in queue_connector.jobs.values()
        if job["task_name"] == "tickbase.tasks.sync_currency"
    )


def test_a_symbols_currency_is_tracked_from_its_since(client, yahoo, auth_headers, database, queue_connector):
    track(client, auth_headers, ["SAN.MC", "AAPL", "NEWCO"], since="2026-06-01")
    # EUR from SAN.MC, GBP for NEWCO's GBp; AAPL is in USD.
    assert tracked_currency_rows(database) == {"EUR": date(2026, 6, 1), "GBP": date(2026, 6, 1)}
    assert queued_currencies(queue_connector) == ["EUR", "GBP"]

    # An earlier `since` for the Symbol moves its currency's too.
    track(client, auth_headers, ["SAN.MC"], since="2026-03-02")
    assert tracked_currency_rows(database)["EUR"] == date(2026, 3, 2)


def test_unknown_currency_codes_are_rejected(client, auth_headers):
    response = client.post(
        "/v1/instruments/track", json={"symbols": [], "currencies": ["EURO"], "since": SINCE}, headers=auth_headers
    )
    assert response.status_code == 422


def test_facts_from_storage_or_live(client, yahoo, auth_headers):
    response = client.get("/v1/instruments", params={"symbols": "san.mc,^GSPC,NOPE"}, headers=auth_headers)
    assert response.status_code == 200
    assert response.json() == {
        "instruments": {
            "SAN.MC": {"name": "Banco Santander", "currency": "EUR", "type": "stock",
                       "listing_country": "ES", "price_hint": 3, "exchange": "MCE",
                       "tradingview_code": "BME:SAN", "description": "Banco Santander, S.A. is a bank.",
                       "isin": None},
            "^GSPC": {"name": "S&P 500", "currency": "USD", "type": "index",
                      "listing_country": "US", "price_hint": 2, "exchange": "SNP",
                      "tradingview_code": "SP:SPX", "description": None, "isin": None},
        },
        "errors": {"NOPE": {"error": "not_found"}},
    }
    # Found facts are stored; only the unknown Symbol is asked again.
    client.get("/v1/instruments", params={"symbols": "SAN.MC,^GSPC,NOPE"}, headers=auth_headers)
    assert sorted(yahoo.info_calls) == ["NOPE", "NOPE", "SAN.MC", "^GSPC"]


def test_facts_lookup_failure_is_reported(client, yahoo, auth_headers, monkeypatch):
    def boom(symbol):
        raise ConnectionError("down")

    monkeypatch.setattr(yahoo, "Ticker", boom)
    body = client.get("/v1/instruments", params={"symbols": "AAPL"}, headers=auth_headers).json()
    assert body == {"instruments": {}, "errors": {"AAPL": {"error": "fetch_failed"}}}
