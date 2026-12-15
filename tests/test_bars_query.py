"""POST /v1/bars/query against Postgres (`database` fixture)."""

from datetime import date

import pytest

from tests.conftest import LAST_SESSION, fake_close, weekdays
from tickbase import sync, tracking

pytestmark = pytest.mark.usefixtures("database")


def load(symbol, since):
    tracking.record([symbol], [], since)
    assert sync.sync_instrument(symbol, 5) == "ready"


def query(client, headers, **body):
    response = client.post("/v1/bars/query", json=body, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_untracked_symbol_is_reported_without_calling_the_provider(client, yahoo, auth_headers):
    body = query(client, auth_headers, symbols=["AAPL"], since="2026-01-01", fields=["close"])
    assert body == {"as_of": None, "bars": {"AAPL": {"status": "untracked", "date": [], "close": []}}}
    assert yahoo.provider_calls == 0


def test_column_per_field_for_many_symbols(client, yahoo, auth_headers):
    load("AAPL", date(2026, 12, 1))
    load("^GSPC", date(2026, 12, 1))
    calls = yahoo.provider_calls
    body = query(
        client, auth_headers,
        symbols=["aapl", "^GSPC", "NOPE"], since="2026-12-07", until="2026-12-09",
        fields=["close", "adj_close", "volume"],
    )
    days = [date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 9)]
    assert body["as_of"] == "2026-12-09"
    assert list(body["bars"]) == ["AAPL", "^GSPC", "NOPE"]
    aapl = body["bars"]["AAPL"]
    assert aapl["status"] == "ok"
    assert aapl["date"] == [d.isoformat() for d in days]
    assert aapl["close"] == [fake_close(d) for d in days]
    assert aapl["adj_close"] == [round(fake_close(d) * 0.9, 4) for d in days]
    assert all(isinstance(v, int) for v in aapl["volume"])
    assert set(aapl) == {"status", "date", "close", "adj_close", "volume"}
    assert body["bars"]["NOPE"]["status"] == "untracked"
    assert yahoo.provider_calls == calls


def test_open_ended_range_and_as_of(client, yahoo, auth_headers):
    load("AAPL", date(2026, 12, 1))
    body = query(client, auth_headers, symbols=["AAPL"], since="2026-12-10", fields=["open", "high", "low", "close"])
    assert body["as_of"] == LAST_SESSION.isoformat()
    assert body["bars"]["AAPL"]["date"] == ["2026-12-10", "2026-12-11"]


def test_range_edges_are_inclusive(client, yahoo, auth_headers):
    load("AAPL", date(2026, 12, 1))
    body = query(client, auth_headers, symbols=["AAPL"], since="2026-12-02", until="2026-12-02", fields=["close"])
    assert body["bars"]["AAPL"]["date"] == ["2026-12-02"]


def test_stale_symbol(client, yahoo, auth_headers, clock):
    load("AAPL", date(2026, 11, 2))
    clock(date(2026, 12, 28))  # ten sessions since the last stored bar (12-11)
    body = query(client, auth_headers, symbols=["AAPL"], since="2026-11-02", fields=["close"])
    assert body["bars"]["AAPL"]["status"] == "stale"
    assert len(body["bars"]["AAPL"]["date"]) == len(weekdays(date(2026, 11, 2), LAST_SESSION))


def test_pending_symbol(client, yahoo, auth_headers):
    tracking.record(["AAPL"], [], date(2026, 1, 1))
    body = query(client, auth_headers, symbols=["AAPL"], since="2026-01-01", fields=["close"])
    assert body["bars"]["AAPL"] == {"status": "pending", "date": [], "close": []}
    assert yahoo.provider_calls == 0


# --- include_prior --------------------------------------------------------


def test_include_prior_starts_each_series_with_its_latest_earlier_bar(client, yahoo, auth_headers):
    load("AAPL", date(2026, 12, 1))
    load("^GSPC", date(2026, 12, 1))
    calls = yahoo.provider_calls
    # 12-05 is a Saturday: the bar before it is Friday 12-04's.
    body = query(
        client, auth_headers,
        symbols=["AAPL", "^GSPC", "NOPE"], since="2026-12-05", until="2026-12-08",
        fields=["close", "volume"], include_prior=True,
    )
    aapl = body["bars"]["AAPL"]
    assert aapl["date"] == ["2026-12-04", "2026-12-07", "2026-12-08"]
    assert aapl["close"] == [fake_close(date(2026, 12, d)) for d in (4, 7, 8)]
    assert len(aapl["volume"]) == 3
    assert body["bars"]["^GSPC"]["date"][0] == "2026-12-04"
    assert body["bars"]["NOPE"] == {"status": "untracked", "date": [], "close": [], "volume": []}
    assert yahoo.provider_calls == calls


def test_the_prior_bar_is_found_however_far_back(client, yahoo, auth_headers):
    load("AAPL", date(2026, 11, 2))
    body = query(
        client, auth_headers,
        symbols=["AAPL"], since="2027-03-01", until="2027-03-01", fields=["close"], include_prior=True,
    )
    assert body["as_of"] == LAST_SESSION.isoformat()
    assert body["bars"]["AAPL"]["date"] == [LAST_SESSION.isoformat()]
    assert body["bars"]["AAPL"]["close"] == [fake_close(LAST_SESSION)]


def test_include_prior_adds_nothing_before_the_first_bar(client, yahoo, auth_headers):
    load("AAPL", date(2026, 12, 1))
    body = query(
        client, auth_headers,
        symbols=["AAPL"], since="2026-12-01", until="2026-12-01", fields=["close"], include_prior=True,
    )
    assert body["bars"]["AAPL"]["date"] == ["2026-12-01"]


def test_without_include_prior_the_range_is_unchanged(client, yahoo, auth_headers):
    load("AAPL", date(2026, 12, 1))
    body = query(client, auth_headers, symbols=["AAPL"], since="2026-12-05", until="2026-12-08", fields=["close"])
    assert body["bars"]["AAPL"]["date"] == ["2026-12-07", "2026-12-08"]


# --- bounds ---------------------------------------------------------------


def bounds(client, headers, symbols):
    response = client.get("/v1/bars/bounds", params={"symbols": symbols}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_bounds_are_each_symbols_first_and_last_stored_bar(client, yahoo, auth_headers):
    load("AAPL", date(2026, 12, 1))
    load("^GSPC", date(2026, 11, 2))
    tracking.record(["SAN.MC"], [], date(2026, 1, 1))
    calls = yahoo.provider_calls
    body = bounds(client, auth_headers, "aapl,^GSPC,SAN.MC,NOPE,AAPL")
    assert body == {
        "bounds": {
            "AAPL": {"status": "ok", "first": "2026-12-01", "last": LAST_SESSION.isoformat()},
            "^GSPC": {"status": "ok", "first": "2026-11-02", "last": LAST_SESSION.isoformat()},
            "SAN.MC": {"status": "pending", "first": None, "last": None},
            "NOPE": {"status": "untracked", "first": None, "last": None},
        }
    }
    assert yahoo.provider_calls == calls


def test_bounds_need_an_app_key(client):
    assert client.get("/v1/bars/bounds", params={"symbols": "AAPL"}).status_code == 401


def test_bounds_take_at_most_500_symbols(client, auth_headers):
    symbols = ",".join(f"S{i}" for i in range(501))
    response = client.get("/v1/bars/bounds", params={"symbols": symbols}, headers=auth_headers)
    assert response.status_code == 422
