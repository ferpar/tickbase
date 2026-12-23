import pytest

from tests.conftest import TEST_KEYS


def test_quotes_requires_a_key(client, yahoo):
    assert client.post("/v1/quotes", json={"symbols": ["AAPL"]}).status_code == 401


def test_quotes_rejects_an_unknown_key(client, yahoo):
    response = client.post(
        "/v1/quotes", json={"symbols": ["AAPL"]}, headers={"X-App-Key": "wrong"}
    )
    assert response.status_code == 401
    assert yahoo.provider_calls == 0


@pytest.mark.usefixtures("database")
def test_every_configured_app_is_accepted(client, yahoo):
    for key in TEST_KEYS.values():
        response = client.post("/v1/quotes", json={"symbols": ["AAPL"]}, headers={"X-App-Key": key})
        assert response.status_code == 200


@pytest.mark.usefixtures("database")
def test_quotes_contract(client, yahoo, auth_headers, quote_clock):
    # What AsisTrader reads: quotes.{SYM}.price and .currency; `as_of` was
    # added beside them (ADR 0003). Anything not in `quotes` is unpriced.
    from tickbase import quotes

    quotes.refresh(["SAN.MC", "^GSPC", "NOPE"])
    response = client.post(
        "/v1/quotes",
        json={"symbols": ["san.mc", "^GSPC", "NOPE", "SAN.MC", "NEW"]},
        headers=auth_headers,
    )
    assert response.status_code == 200
    as_of = quote_clock.now.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert response.json() == {
        "quotes": {
            "SAN.MC": {"price": 4.512, "currency": "EUR", "as_of": as_of},
            "^GSPC": {"price": 6050.25, "currency": "USD", "as_of": as_of},
        },
        "errors": {"NOPE": {"error": "no_price"}, "NEW": {"error": "pending"}},
    }


def test_quotes_validates_body(client, yahoo, auth_headers):
    assert client.post("/v1/quotes", json={}, headers=auth_headers).status_code == 422
    too_many = {"symbols": [f"S{i}" for i in range(501)]}
    assert client.post("/v1/quotes", json=too_many, headers=auth_headers).status_code == 422


def test_empty_symbol_list(client, yahoo, auth_headers):
    response = client.post("/v1/quotes", json={"symbols": []}, headers=auth_headers)
    assert response.json() == {"quotes": {}, "errors": {}}
    assert yahoo.provider_calls == 0


def test_status_is_open_and_reports_queue(client):
    response = client.get("/v1/status")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["queue"] == "ok"
    assert body["version"]


def test_status_degraded_when_queue_tables_missing(client, queue_connector):
    queue_connector.table_exists = False
    body = client.get("/v1/status").json()
    assert body["status"] == "degraded"
    assert body["queue"] == "unavailable"


def test_nothing_outside_v1(client):
    assert client.get("/status").status_code == 404


# --- instruments and bars: what needs no database ---------------------------

import pytest  # noqa: E402

NEW_ENDPOINTS = [
    ("get", "/v1/instruments/search?q=sp", None),
    ("get", "/v1/instruments?symbols=AAPL", None),
    ("post", "/v1/instruments/track", {"symbols": ["AAPL"], "since": "2026-01-01"}),
    ("post", "/v1/bars/query", {"symbols": ["AAPL"], "since": "2026-01-01", "fields": ["close"]}),
]


@pytest.mark.parametrize("method, url, body", NEW_ENDPOINTS)
def test_new_endpoints_require_a_key(client, yahoo, method, url, body):
    response = client.request(method, url, json=body)
    assert response.status_code == 401
    assert yahoo.provider_calls == 0


def test_search_with_type_index_returns_only_indexes(client, yahoo, auth_headers):
    response = client.get("/v1/instruments/search", params={"q": "s&p", "type": "index"}, headers=auth_headers)
    assert response.status_code == 200
    assert response.json() == {
        "results": [
            {"symbol": "^GSPC", "name": "S&P 500", "exchange": "SNP", "type": "index"},
            {"symbol": "^SPX", "name": "S&P 500 INDEX", "exchange": "WCB", "type": "index"},
        ]
    }


def test_search_accepts_several_types_and_a_limit(client, yahoo, auth_headers):
    response = client.get(
        "/v1/instruments/search",
        params=[("q", "s&p"), ("type", "stock"), ("type", "etf"), ("limit", "1")],
        headers=auth_headers,
    )
    assert [r["symbol"] for r in response.json()["results"]] == ["SPY"]


def test_search_failure_is_a_bad_gateway(client, yahoo, auth_headers):
    yahoo.search_error = ConnectionError("down")
    response = client.get("/v1/instruments/search", params={"q": "s&p"}, headers=auth_headers)
    assert response.status_code == 502


@pytest.mark.parametrize(
    "url, body",
    [
        ("/v1/instruments/track", {"symbols": ["AAPL"]}),  # no since
        ("/v1/instruments/track", {"symbols": ["AAPL"], "currencies": ["EURO"], "since": "2026-01-01"}),
        ("/v1/instruments/track", {"symbols": [f"S{i}" for i in range(501)], "since": "2026-01-01"}),
        ("/v1/bars/query", {"symbols": ["AAPL"], "since": "2026-01-01", "fields": []}),
        ("/v1/bars/query", {"symbols": ["AAPL"], "since": "2026-01-01", "fields": ["vwap"]}),
        ("/v1/bars/query", {"symbols": ["AAPL"], "since": "2026-02-01", "until": "2026-01-01", "fields": ["close"]}),
        ("/v1/bars/query", {"symbols": [f"S{i}" for i in range(501)], "since": "2026-01-01", "fields": ["close"]}),
    ],
)
def test_invalid_bodies_are_rejected(client, yahoo, auth_headers, url, body):
    assert client.post(url, json=body, headers=auth_headers).status_code == 422


def test_facts_request_is_capped(client, yahoo, auth_headers):
    symbols = ",".join(f"S{i}" for i in range(101))
    response = client.get("/v1/instruments", params={"symbols": symbols}, headers=auth_headers)
    assert response.status_code == 422
    assert yahoo.provider_calls == 0


# ── API docs are opt-in (DOCS_ENABLED) ──

DOCS_PATHS = ["/docs", "/redoc", "/openapi.json"]


@pytest.mark.parametrize("path", DOCS_PATHS)
def test_api_docs_are_off_by_default(path):
    from fastapi.testclient import TestClient

    from tickbase.config import Settings
    from tickbase.main import create_app

    assert Settings(_env_file=None).docs_enabled is False
    assert TestClient(create_app(docs_enabled=False)).get(path).status_code == 404


@pytest.mark.parametrize("path", DOCS_PATHS)
def test_api_docs_are_served_when_enabled(path):
    from fastapi.testclient import TestClient

    from tickbase.main import create_app

    assert TestClient(create_app(docs_enabled=True)).get(path).status_code == 200


def test_disabling_the_docs_keeps_the_api(client):
    assert client.get("/v1/status").status_code == 200
