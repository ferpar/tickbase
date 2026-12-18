"""Exchange, TradingView Code, description and ISIN as Instrument facts, the
operator's Overrides and the facts refresh (tickbase#16): the
`python -m tickbase.facts` commands against Postgres (`database` fixture),
read back through `GET /v1/instruments`."""

import pytest
import sqlalchemy as sa

from tickbase import facts, instruments
from tickbase.schema import instruments as instruments_table

pytestmark = pytest.mark.usefixtures("database")

SANTANDER_ISIN = "ES0113900J37"
APPLE_ISIN = "US0378331005"


def served(client, headers, symbol):
    body = client.get("/v1/instruments", params={"symbols": symbol}, headers=headers).json()
    assert symbol in body["instruments"], body
    return body["instruments"][symbol]


def new_facts(served_facts):
    return {k: served_facts[k] for k in ("exchange", "tradingview_code", "description", "isin")}


def cli(*argv):
    return facts.main([*argv])


def store_without_new_facts(database, symbol):
    """An Instrument stored before tickbase#16: no exchange, no description."""
    instruments.get_facts([symbol])
    with database.begin() as conn:
        conn.execute(
            sa.update(instruments_table)
            .where(instruments_table.c.symbol == symbol)
            .values(exchange=None, description=None)
        )


# --- serving --------------------------------------------------------------


def test_a_us_listing_gets_its_code_from_the_stored_exchange(client, yahoo, auth_headers):
    assert new_facts(served(client, auth_headers, "AAPL")) == {
        "exchange": "NMS",
        "tradingview_code": "NASDAQ:AAPL",
        "description": "Apple Inc. designs smartphones.",
        "isin": None,
    }


def test_a_listing_the_tables_dont_cover_has_no_code(client, yahoo, auth_headers):
    assert new_facts(served(client, auth_headers, "NEWCO")) == {
        "exchange": None, "tradingview_code": None, "description": None, "isin": None,
    }


# --- refresh (the backfill) -------------------------------------------------


def test_refresh_brings_the_new_facts_to_instruments_stored_before(client, yahoo, auth_headers, database, capsys):
    store_without_new_facts(database, "AAPL")
    store_without_new_facts(database, "SAN.MC")
    assert new_facts(served(client, auth_headers, "AAPL"))["exchange"] is None
    # Without an exchange code a US listing's code can't be derived; a
    # suffix's can.
    assert new_facts(served(client, auth_headers, "AAPL"))["tradingview_code"] is None
    assert new_facts(served(client, auth_headers, "SAN.MC"))["tradingview_code"] == "BME:SAN"

    yahoo.info_calls.clear()
    assert cli("refresh", "--pause", "0") == 0

    assert sorted(yahoo.info_calls) == ["AAPL", "SAN.MC"]  # every stored Instrument
    assert new_facts(served(client, auth_headers, "AAPL")) == {
        "exchange": "NMS",
        "tradingview_code": "NASDAQ:AAPL",
        "description": "Apple Inc. designs smartphones.",
        "isin": None,
    }
    assert served(client, auth_headers, "SAN.MC")["description"] == "Banco Santander, S.A. is a bank."
    assert "2 refreshed" in capsys.readouterr().out


def test_refresh_takes_the_latest_facts(client, yahoo, auth_headers):
    served(client, auth_headers, "AAPL")
    yahoo.infos["AAPL"].update(exchange="NYQ", shortName="Apple Renamed")
    assert cli("refresh", "AAPL", "--pause", "0") == 0
    body = served(client, auth_headers, "AAPL")
    assert (body["name"], body["exchange"], body["tradingview_code"]) == ("Apple Renamed", "NYQ", "NYSE:AAPL")


def test_refresh_keeps_the_stored_facts_when_a_lookup_fails(client, yahoo, auth_headers, monkeypatch, capsys):
    served(client, auth_headers, "AAPL")
    served(client, auth_headers, "SAN.MC")
    yahoo.infos["SAN.MC"] = {}  # Yahoo answers with no facts

    real_ticker = yahoo.Ticker

    def failing_for_aapl(symbol):
        if symbol == "AAPL":
            raise ConnectionError("down")
        return real_ticker(symbol)

    monkeypatch.setattr(yahoo, "Ticker", failing_for_aapl)
    assert cli("refresh", "--pause", "0") == 1

    monkeypatch.setattr(yahoo, "Ticker", real_ticker)
    assert served(client, auth_headers, "AAPL")["exchange"] == "NMS"
    assert served(client, auth_headers, "SAN.MC")["name"] == "Banco Santander"
    out = capsys.readouterr().out
    assert "AAPL: fetch_failed" in out
    assert "SAN.MC: not_found" in out


def test_refreshing_a_symbol_not_stored_stores_it(client, yahoo, auth_headers):
    assert cli("refresh", "aapl", "--pause", "0") == 0
    yahoo.info_calls.clear()
    assert served(client, auth_headers, "AAPL")["tradingview_code"] == "NASDAQ:AAPL"
    assert yahoo.info_calls == []  # served from storage


# --- overrides ------------------------------------------------------------


def test_an_override_sets_each_fact(client, yahoo, auth_headers, capsys):
    assert cli(
        "override", "^GSPC",
        "--isin", "US78378X1072",
        "--tv", "TVC:SPX",
        "--description", "The 500 largest US companies.",
    ) == 0
    assert new_facts(served(client, auth_headers, "^GSPC")) == {
        "exchange": "SNP",
        "tradingview_code": "TVC:SPX",
        "description": "The 500 largest US companies.",
        "isin": "US78378X1072",
    }
    assert "TVC:SPX" in capsys.readouterr().out


def test_an_override_beats_the_derived_and_fetched_values(client, yahoo, auth_headers):
    served(client, auth_headers, "SAN.MC")
    assert cli("override", "SAN.MC", "--tradingview-code", "BME:SAN2", "--description", "Mine.") == 0
    body = served(client, auth_headers, "SAN.MC")
    assert (body["tradingview_code"], body["description"]) == ("BME:SAN2", "Mine.")
    # Setting one fact leaves the others' overrides alone.
    assert cli("override", "SAN.MC", "--isin", SANTANDER_ISIN) == 0
    assert new_facts(served(client, auth_headers, "SAN.MC")) == {
        "exchange": "MCE", "tradingview_code": "BME:SAN2", "description": "Mine.", "isin": SANTANDER_ISIN,
    }


def test_an_override_survives_a_facts_refresh(client, yahoo, auth_headers):
    assert cli("override", "AAPL", "--tv", "NASDAQ:AAPL2", "--description", "Mine.", "--isin", APPLE_ISIN) == 0
    yahoo.infos["AAPL"].update(exchange="NYQ", longBusinessSummary="Changed.", shortName="Apple Renamed")
    assert cli("refresh", "--pause", "0") == 0
    body = served(client, auth_headers, "AAPL")
    assert body["name"] == "Apple Renamed"  # the refresh happened
    assert new_facts(body) == {
        "exchange": "NYQ", "tradingview_code": "NASDAQ:AAPL2", "description": "Mine.", "isin": APPLE_ISIN,
    }


@pytest.mark.parametrize(
    "flag, fact, back_to",
    [
        ("--isin", "isin", None),
        ("--tv", "tradingview_code", "NASDAQ:AAPL"),
        ("--description", "description", "Apple Inc. designs smartphones."),
    ],
)
def test_clearing_an_override_brings_back_the_derived_or_fetched_value(client, yahoo, auth_headers, flag, fact, back_to):
    assert cli("override", "AAPL", "--tv", "X:Y", "--description", "Mine.", "--isin", APPLE_ISIN) == 0
    assert cli("clear", "AAPL", flag) == 0
    after = new_facts(served(client, auth_headers, "AAPL"))
    assert after[fact] == back_to
    # The other overrides stay.
    others = {"isin": APPLE_ISIN, "tradingview_code": "X:Y", "description": "Mine."}
    del others[fact]
    assert {k: after[k] for k in others} == others


def test_clear_without_flags_clears_every_override(client, yahoo, auth_headers):
    assert cli("override", "AAPL", "--tv", "X:Y", "--description", "Mine.", "--isin", APPLE_ISIN) == 0
    assert cli("clear", "AAPL") == 0
    assert new_facts(served(client, auth_headers, "AAPL")) == {
        "exchange": "NMS",
        "tradingview_code": "NASDAQ:AAPL",
        "description": "Apple Inc. designs smartphones.",
        "isin": None,
    }


def test_an_override_for_a_symbol_not_stored_looks_it_up_first(client, yahoo, auth_headers):
    assert cli("override", "aapl", "--isin", APPLE_ISIN) == 0
    assert yahoo.info_calls == ["AAPL"]
    assert served(client, auth_headers, "AAPL")["isin"] == APPLE_ISIN


def test_an_override_for_a_symbol_yahoo_doesnt_know_is_refused(yahoo, database, capsys):
    assert cli("override", "NOPE", "--isin", APPLE_ISIN) == 1
    assert "NOPE: not_found" in capsys.readouterr().err
    with database.connect() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(instruments_table)).scalar() == 0


@pytest.mark.parametrize(
    "argv",
    [
        ["override", "AAPL"],  # nothing to set
        ["override", "AAPL", "--isin", "US0378331006"],  # wrong check digit
        ["override", "AAPL", "--isin", "US037833100"],  # too short
        ["override", "AAPL", "--tv", "AAPL"],  # no prefix
        ["override", "AAPL", "--tv", "nasdaq:AAPL"],  # TradingView prefixes are upper-case
        ["override", "AAPL", "--description", "  "],  # blank: use clear
    ],
)
def test_bad_overrides_are_refused_before_anything_is_stored(yahoo, argv, capsys):
    with pytest.raises(SystemExit) as exit_:
        cli(*argv)
    assert exit_.value.code == 2
    assert yahoo.provider_calls == 0
