from tests.conftest import TEST_KEYS


def test_quotes_requires_a_key(client, yahoo):
    assert client.post("/v1/quotes", json={"symbols": ["AAPL"]}).status_code == 401


def test_quotes_rejects_an_unknown_key(client, yahoo):
    response = client.post(
        "/v1/quotes", json={"symbols": ["AAPL"]}, headers={"X-App-Key": "wrong"}
    )
    assert response.status_code == 401
    assert yahoo.download_calls == []


def test_every_configured_app_is_accepted(client, yahoo):
    for key in TEST_KEYS.values():
        response = client.post("/v1/quotes", json={"symbols": ["AAPL"]}, headers={"X-App-Key": key})
        assert response.status_code == 200


def test_quotes_contract(client, yahoo, auth_headers):
    response = client.post(
        "/v1/quotes",
        json={"symbols": ["san.mc", "^GSPC", "NOPE", "SAN.MC"]},
        headers=auth_headers,
    )
    assert response.status_code == 200
    assert response.json() == {
        "quotes": {
            "SAN.MC": {"price": 4.512, "currency": "EUR"},
            "^GSPC": {"price": 6050.25, "currency": "USD"},
        },
        "errors": {"NOPE": {"error": "no_price"}},
    }


def test_repeat_quote_request_is_served_from_cache(client, yahoo, auth_headers):
    body = {"symbols": ["AAPL", "SAN.MC"]}
    first = client.post("/v1/quotes", json=body, headers=auth_headers).json()
    second = client.post("/v1/quotes", json=body, headers=auth_headers).json()
    assert first == second
    assert len(yahoo.download_calls) == 1


def test_quotes_validates_body(client, yahoo, auth_headers):
    assert client.post("/v1/quotes", json={}, headers=auth_headers).status_code == 422
    too_many = {"symbols": [f"S{i}" for i in range(501)]}
    assert client.post("/v1/quotes", json=too_many, headers=auth_headers).status_code == 422


def test_empty_symbol_list(client, yahoo, auth_headers):
    response = client.post("/v1/quotes", json={"symbols": []}, headers=auth_headers)
    assert response.json() == {"quotes": {}, "errors": {}}
    assert yahoo.download_calls == []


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
