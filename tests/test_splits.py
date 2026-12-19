"""Splits: stored from every bar fetch, read with GET /v1/splits.
Needs Postgres (`database` fixture)."""

from datetime import date

import pytest

from tickbase import sync, tracking

pytestmark = pytest.mark.usefixtures("database")


def load(symbol, since):
    """What `track` does for one Symbol: record it, load the App's range."""
    tracking.record([symbol], [], since)
    assert sync.sync_instrument(symbol, 5, asked_since=since) == "ready"


def get_splits(client, headers, symbols):
    response = client.get("/v1/splits", params={"symbols": symbols}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_splits_in_a_first_load_are_stored_and_served(client, yahoo, auth_headers, monkeypatch):
    monkeypatch.setattr(sync, "WINDOW_DAYS", 30)  # several windows
    yahoo.splits["AAPL"] = [(date(2020, 8, 31), 4.0), (date(2026, 6, 9), 0.5)]
    load("AAPL", date(2020, 1, 1))
    calls = yahoo.provider_calls

    body = get_splits(client, auth_headers, "aapl,SAN.MC")
    assert body == {
        "splits": {
            "AAPL": {"status": "ok", "splits": [
                {"date": "2020-08-31", "ratio": 4.0},
                {"date": "2026-06-09", "ratio": 0.5},
            ]},
            "SAN.MC": {"status": "untracked", "splits": []},
        }
    }
    assert yahoo.provider_calls == calls  # reading never fetches


def test_splits_before_since_are_not_known(client, yahoo, auth_headers):
    yahoo.splits["AAPL"] = [(date(2020, 8, 31), 4.0)]
    load("AAPL", date(2026, 1, 1))
    assert get_splits(client, auth_headers, "AAPL")["splits"]["AAPL"] == {"status": "ok", "splits": []}


def test_extending_backwards_brings_older_splits(client, yahoo, auth_headers):
    yahoo.splits["AAPL"] = [(date(2020, 8, 31), 4.0)]
    load("AAPL", date(2026, 1, 1))
    load("AAPL", date(2020, 1, 1))
    assert get_splits(client, auth_headers, "AAPL")["splits"]["AAPL"]["splits"] == [
        {"date": "2020-08-31", "ratio": 4.0}
    ]


def test_pending_symbol_is_reported(client, yahoo, auth_headers):
    tracking.record(["AAPL"], [], date(2026, 1, 1))  # first load queued
    assert get_splits(client, auth_headers, "AAPL")["splits"]["AAPL"] == {"status": "pending", "splits": []}
    assert yahoo.provider_calls == 0


def test_too_many_symbols_is_rejected(client, auth_headers):
    symbols = ",".join(f"S{i}" for i in range(501))
    response = client.get("/v1/splits", params={"symbols": symbols}, headers=auth_headers)
    assert response.status_code == 422


def test_needs_an_app_key(client):
    assert client.get("/v1/splits", params={"symbols": "AAPL"}).status_code == 401
