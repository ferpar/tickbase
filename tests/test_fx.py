"""FX Rates: tracking currencies, loading them (`sync_currency`, the job, the
Nightly Run) and GET /v1/fx/rates. Needs Postgres (`database` fixture)."""

from datetime import date

import httpx
import pytest
import sqlalchemy as sa

from tests.conftest import LAST_SESSION, fake_close, weekdays
from tickbase import fx, nightly, sync, tasks, tracking
from tickbase.main import app
from tickbase.queue import app as queue_app
from tickbase.schema import fx_rates, tracked_currencies

pytestmark = pytest.mark.usefixtures("database")

SINCE = date(2026, 11, 2)
TUESDAY = date(2026, 12, 15)


def stored_rates(engine, currency):
    with engine.connect() as conn:
        return conn.execute(
            sa.select(fx_rates.c.date, fx_rates.c.rate).where(fx_rates.c.currency == currency).order_by(fx_rates.c.date)
        ).all()


def is_tracked(engine, currency):
    with engine.connect() as conn:
        return conn.execute(
            sa.select(tracked_currencies.c.currency).where(tracked_currencies.c.currency == currency)
        ).first() is not None


def rates(client, headers, **params):
    response = client.get("/v1/fx/rates", params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def currency_jobs(connector, status=None):
    return [
        job for job in connector.jobs.values()
        if job["task_name"] == "tickbase.tasks.sync_currency" and (status is None or job["status"] == status)
    ]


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


# --- the currency rules (no database) -----------------------------------------


def test_sub_units_are_answered_by_their_parent_and_usd_by_nothing():
    assert fx.normalize("GBp") == ("GBP", 100.0)
    assert fx.normalize("EUR") == ("EUR", 1.0)
    assert fx.pairs_for(["GBp", "USD", "GBP", "EUR", "GBX"]) == ["GBP", "EUR"]
    assert fx.pair_symbol("EUR") == "EURUSD=X"


# --- loading ----------------------------------------------------------------


def test_a_currency_load_stores_its_pairs_closes_from_since(database, yahoo):
    tracking.record([], ["EUR"], SINCE)
    assert sync.sync_currency("EUR", 5) == "ready"
    stored = stored_rates(database, "EUR")
    assert [r.date for r in stored] == weekdays(SINCE, LAST_SESSION)
    assert stored[-1].rate == fake_close(LAST_SESSION)
    assert {c[0] for c in yahoo.history_calls} == {"EURUSD=X"}

    calls = yahoo.provider_calls
    assert sync.sync_currency("EUR", 5) == "ready"
    assert yahoo.provider_calls == calls  # nothing missing, nothing fetched


def test_a_currency_extends_backwards_and_fills_its_forward_gap(database, yahoo, night):
    tracking.record([], ["EUR"], SINCE)
    sync.sync_currency("EUR", 5)
    tracking.record([], ["EUR"], date(2026, 10, 1))
    night(TUESDAY)
    calls = len(yahoo.history_calls)
    sync.sync_currency("EUR", 5)
    assert yahoo.history_calls[calls:] == [
        ("EURUSD=X", date(2026, 10, 1), date(2026, 11, 1)),
        ("EURUSD=X", date(2026, 12, 12), date(2026, 12, 14)),
    ]
    assert [r.date for r in stored_rates(database, "EUR")] == weekdays(date(2026, 10, 1), date(2026, 12, 14))


def test_an_untracked_currency_is_not_loaded(database, yahoo):
    assert sync.sync_currency("EUR", 5) == "untracked"
    assert yahoo.provider_calls == 0


def test_a_currency_without_a_pair_is_untracked_only_when_allowed(database, yahoo):
    tracking.record([], ["XYZ"], SINCE)
    with pytest.raises(sync.SymbolUnknown):
        sync.sync_currency("XYZ", 5, untrack_unknown=False)
    assert is_tracked(database, "XYZ")
    assert sync.sync_currency("XYZ", 5) == "not_found"
    assert not is_tracked(database, "XYZ")
    assert yahoo.history_calls == []


def test_a_currency_held_by_another_loader_times_out(database, yahoo):
    tracking.record([], ["EUR"], SINCE)
    with database.connect() as holder, sync.currency_lock(holder, "EUR", 5):
        with pytest.raises(sync.SymbolBusy):
            sync.sync_currency("EUR", 0.2)
        # A Symbol's lock is a different lock.
        tracking.record(["AAPL"], [], SINCE)
        assert sync.sync_instrument("AAPL", 0.2) == "ready"
    assert sync.sync_currency("EUR", 5) == "ready"


async def test_tracking_a_symbol_quoted_in_eur_makes_eur_rates_available_from_its_since(
    database, yahoo, auth_headers, queue_connector, worker, monkeypatch
):
    monkeypatch.setattr(tracking, "TRACK_INLINE_LIMIT", 1)  # SAN.MC inline, NEWCO queued
    async with queue_app.open_async():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            response = await client.post(
                "/v1/instruments/track",
                json={"symbols": ["SAN.MC", "NEWCO"], "since": SINCE.isoformat()},
                headers=auth_headers,
            )
            assert response.json()["symbols"] == {"SAN.MC": {"status": "ready"}, "NEWCO": {"status": "queued"}}
            # EUR is queued by the call; GBP once NEWCO's job knows its currency.
            assert [j["args"]["currency"] for j in currency_jobs(queue_connector)] == ["EUR"]

            params = {"currencies": "EUR,GBp", "since": SINCE.isoformat()}
            before = (await client.get("/v1/fx/rates", params=params, headers=auth_headers)).json()
            assert before["rates"]["EUR"] == {"status": "pending", "date": [], "rate": []}
            assert before["rates"]["GBp"]["status"] == "untracked"

            await worker()
            after = (await client.get("/v1/fx/rates", params=params, headers=auth_headers)).json()

    days = [d.isoformat() for d in weekdays(SINCE, LAST_SESSION)]
    assert after["rates"]["EUR"]["status"] == "ok"
    assert after["rates"]["EUR"]["date"] == days
    assert after["rates"]["GBp"]["status"] == "ok"
    assert after["rates"]["GBp"]["date"] == days
    assert sorted(j["args"]["currency"] for j in currency_jobs(queue_connector, "succeeded")) == ["EUR", "GBP"]
    # GBp is never fetched as a pair of its own.
    assert {c[0] for c in yahoo.history_calls if c[0].endswith("=X")} == {"EURUSD=X", "GBPUSD=X"}


# --- the Nightly Run ----------------------------------------------------------


async def test_the_nightly_run_keeps_tracked_currencies_fresh(database, yahoo, queue_connector, night, worker):
    tracking.record([], ["EUR", "GBp"], SINCE)
    sync.sync_currency("EUR", 5)
    sync.sync_currency("GBP", 5)
    night(TUESDAY)
    async with queue_app.open_async():
        assert await tasks.nightly_sync(timestamp=0) == 2
        assert {j["queueing_lock"] for j in currency_jobs(queue_connector)} == {
            "sync_currency:EUR", "sync_currency:GBP",
        }
        await worker()
    for currency in ("EUR", "GBP"):
        assert stored_rates(database, currency)[-1].date == date(2026, 12, 14)  # Monday, not Tuesday
    run = nightly.report(TUESDAY).last_run
    assert (run.queued, run.succeeded, run.failed, run.pending) == (2, 2, 0, 0)


async def test_a_failing_currency_ends_failed_and_is_reported(
    database, client, auth_headers, yahoo, queue_connector, night, worker
):
    tracking.record([], ["EUR"], SINCE)
    sync.sync_currency("EUR", 5)
    night(TUESDAY)
    yahoo.history_errors["EURUSD=X"] = ConnectionError("Yahoo is down for EURUSD=X")
    async with queue_app.open_async():
        await tasks.nightly_sync(timestamp=0)
        while currency_jobs(queue_connector, "todo"):
            await worker()
    (job,) = currency_jobs(queue_connector)
    assert job["status"] == "failed"
    assert is_tracked(database, "EUR")

    body = client.get("/v1/status", headers=auth_headers).json()["nightly"]
    assert body["failed"] == {}
    assert list(body["failed_currencies"]) == ["EUR"]
    assert "Yahoo is down" in body["failed_currencies"]["EUR"]["error"]
    assert body["last_run"]["failed"] == 1


async def test_a_currency_and_a_symbol_with_the_same_name_keep_separate_outcomes(
    database, yahoo, queue_connector, night, worker
):
    # An Instrument whose Symbol is a currency code (it can happen).
    yahoo.listed["EUR"] = date(2020, 1, 2)
    yahoo.infos["EUR"] = {"quoteType": "EQUITY", "shortName": "Eur Corp", "currency": "USD"}
    tracking.record(["EUR"], ["EUR"], SINCE)
    night(TUESDAY)
    async with queue_app.open_async():
        assert await tasks.nightly_sync(timestamp=0) == 2
        await worker()
    run = nightly.report(TUESDAY).last_run
    assert (run.queued, run.succeeded) == (2, 2)


# --- GET /v1/fx/rates ---------------------------------------------------------


def test_several_currencies_in_one_call_with_gbp_derived(client, yahoo, auth_headers):
    tracking.record([], ["EUR", "GBP", "JPY"], SINCE)
    for currency in ("EUR", "GBP", "JPY"):
        sync.sync_currency(currency, 5)
    calls = yahoo.provider_calls

    body = rates(
        client, auth_headers, currencies="EUR,GBp,GBP,USD,XYZ", since="2026-12-07", until="2026-12-09"
    )
    days = ["2026-12-07", "2026-12-08", "2026-12-09"]
    closes = [fake_close(date.fromisoformat(d)) for d in days]
    assert body == {
        "as_of": "2026-12-09",
        "rates": {
            "EUR": {"status": "ok", "date": days, "rate": closes},
            "GBp": {"status": "ok", "date": days, "rate": [c / 100 for c in closes]},
            "GBP": {"status": "ok", "date": days, "rate": closes},
            "USD": {"status": "ok", "date": days, "rate": [1.0, 1.0, 1.0]},
            "XYZ": {"status": "untracked", "date": [], "rate": []},
        },
    }
    assert yahoo.provider_calls == calls  # reading never fetches


def test_untracked_currencies_are_reported_not_fetched(client, yahoo, auth_headers, database):
    body = rates(client, auth_headers, currencies="EUR,GBp", since="2026-01-01")
    assert body == {
        "as_of": None,
        "rates": {
            "EUR": {"status": "untracked", "date": [], "rate": []},
            "GBp": {"status": "untracked", "date": [], "rate": []},
        },
    }
    assert yahoo.provider_calls == 0
    assert not is_tracked(database, "EUR")


def test_open_ended_range_runs_to_the_last_stored_rate(client, yahoo, auth_headers):
    tracking.record([], ["EUR"], SINCE)
    sync.sync_currency("EUR", 5)
    body = rates(client, auth_headers, currencies="EUR,USD", since="2026-12-10")
    assert body["as_of"] == LAST_SESSION.isoformat()
    assert body["rates"]["EUR"]["date"] == ["2026-12-10", "2026-12-11"]
    # USD runs to the last finished day too, weekends left out.
    assert body["rates"]["USD"]["date"] == ["2026-12-10", "2026-12-11"]


def test_include_prior_starts_each_series_with_its_latest_rate_before_since(client, yahoo, auth_headers):
    tracking.record([], ["EUR", "GBP"], SINCE)
    for currency in ("EUR", "GBP"):
        sync.sync_currency(currency, 5)
    params = {"currencies": "EUR,GBp,USD", "since": "2026-12-05", "until": "2026-12-08"}  # since: a Saturday

    body = rates(client, auth_headers, **params, include_prior="true")

    days = ["2026-12-04", "2026-12-07", "2026-12-08"]  # Friday's rate, then the range's
    closes = [fake_close(date.fromisoformat(d)) for d in days]
    assert body == {
        "as_of": "2026-12-08",
        "rates": {
            "EUR": {"status": "ok", "date": days, "rate": closes},
            "GBp": {"status": "ok", "date": days, "rate": [c / 100 for c in closes]},
            "USD": {"status": "ok", "date": days, "rate": [1.0, 1.0, 1.0]},
        },
    }
    # Without it, the range only (the default is unchanged).
    assert rates(client, auth_headers, **params)["rates"]["EUR"]["date"] == days[1:]


def test_include_prior_reaches_back_however_old_the_rate_is(client, yahoo, auth_headers):
    tracking.record([], ["EUR"], SINCE)
    sync.sync_currency("EUR", 5)

    body = rates(client, auth_headers, currencies="EUR", since="2027-01-04", include_prior="true")

    # Nothing stored in the range: only the latest rate before it.
    assert body["rates"]["EUR"] == {
        "status": "ok",
        "date": [LAST_SESSION.isoformat()],
        "rate": [fake_close(LAST_SESSION)],
    }
    assert body["as_of"] == LAST_SESSION.isoformat()


def test_include_prior_adds_nothing_without_an_earlier_rate(client, yahoo, auth_headers):
    tracking.record([], ["EUR", "JPY"], SINCE)
    sync.sync_currency("EUR", 5)  # JPY stays pending: tracked, nothing stored

    body = rates(
        client, auth_headers, currencies="EUR,JPY,CHF", since=SINCE.isoformat(), until="2026-11-03",
        include_prior="true",
    )

    assert body["rates"] == {
        "EUR": {
            "status": "ok",
            "date": ["2026-11-02", "2026-11-03"],
            "rate": [fake_close(SINCE), fake_close(date(2026, 11, 3))],
        },
        "JPY": {"status": "pending", "date": [], "rate": []},
        "CHF": {"status": "untracked", "date": [], "rate": []},
    }


@pytest.mark.parametrize(
    "params",
    [
        {"currencies": "EURO", "since": "2026-01-01"},
        {"currencies": " , ", "since": "2026-01-01"},
        {"currencies": "EUR", "since": "2026-02-01", "until": "2026-01-01"},
        {"currencies": ",".join(f"A{chr(65 + i // 26)}{chr(65 + i % 26)}" for i in range(101)), "since": "2026-01-01"},
        {"currencies": "EUR"},
    ],
)
def test_bad_requests_are_rejected(client, auth_headers, params):
    assert client.get("/v1/fx/rates", params=params, headers=auth_headers).status_code == 422


def test_needs_an_app_key(client):
    assert client.get("/v1/fx/rates", params={"currencies": "EUR", "since": "2026-01-01"}).status_code == 401
