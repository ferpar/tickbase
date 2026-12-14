"""GET /v1/status: open health for everyone, the Nightly Run's state for Apps
only. Needs Postgres (`database` fixture) for the Nightly Run's state."""

from datetime import date

import pytest

from tickbase import nightly, sync, tracking

pytestmark = pytest.mark.usefixtures("database")

TUESDAY = date(2026, 12, 15)


def test_the_nightly_state_is_shown_only_to_apps(client, auth_headers, yahoo):
    tracking.record(["AAPL"], [], date(2026, 11, 2))
    sync.sync_instrument("AAPL", 5)
    plan = nightly.start_run(TUESDAY)
    nightly.record_queued(plan.run_id, ["AAPL"], already_queued=0)

    anonymous = client.get("/v1/status").json()
    assert set(anonymous) == {"status", "version", "queue"}
    assert client.get("/v1/status", headers={"X-App-Key": "wrong"}).json() == anonymous

    body = client.get("/v1/status", headers=auth_headers).json()
    run = body["nightly"]["last_run"]
    assert run["started_at"]
    assert {k: v for k, v in run.items() if k != "started_at"} == {
        "finished_at": None,  # its job hasn't ended yet
        "queued": 1,
        "succeeded": 0,
        "failed": 0,
        "pending": 1,
        "already_queued": 0,
        "stale_skipped": 0,
    }
    assert body["nightly"]["failed"] == {}
    assert body["nightly"]["stale"] == []
    assert body["nightly"]["failed_currencies"] == {}


def test_failed_symbols_and_stale_instruments(client, auth_headers, yahoo, clock):
    yahoo.listed["OLDCO"] = date(2020, 1, 2)
    yahoo.infos["OLDCO"] = {"quoteType": "EQUITY", "shortName": "OldCo", "currency": "USD"}
    yahoo.last_traded["OLDCO"] = date(2026, 11, 20)
    tracking.record(["AAPL", "SAN.MC", "OLDCO"], [], date(2026, 11, 2))
    for symbol in ("AAPL", "SAN.MC", "OLDCO"):
        sync.sync_instrument(symbol, 5)

    clock(TUESDAY)
    plan = nightly.start_run(TUESDAY)
    nightly.record_queued(plan.run_id, plan.due, already_queued=0)
    nightly.record_outcome(plan.run_id, "AAPL", nightly.FAILED, error="ProviderError: down")
    nightly.record_outcome(plan.run_id, "SAN.MC", "ready")
    nightly.record_outcome(plan.run_id, "OLDCO", "ready")

    body = client.get("/v1/status", headers=auth_headers).json()["nightly"]
    assert body["last_run"]["finished_at"] is not None
    assert (body["last_run"]["succeeded"], body["last_run"]["failed"]) == (2, 1)
    assert list(body["failed"]) == ["AAPL"]
    assert body["failed"]["AAPL"]["error"] == "ProviderError: down"
    assert body["failed"]["AAPL"]["failed_at"]
    assert body["stale"] == ["OLDCO"]

    # The next run's success clears it.
    plan = nightly.start_run(date(2026, 12, 16))
    nightly.record_outcome(plan.run_id, "AAPL", "ready")
    assert client.get("/v1/status", headers=auth_headers).json()["nightly"]["failed"] == {}


def test_before_any_run(client, auth_headers):
    assert client.get("/v1/status", headers=auth_headers).json()["nightly"] == {
        "last_run": None, "failed": {}, "stale": [], "failed_currencies": {},
    }
