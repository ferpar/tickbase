"""The provider adapter, against the fake yfinance. No database."""

from datetime import date

import pandas as pd
import pytest
from yfinance.exceptions import YFPricesMissingError, YFRateLimitError, YFTzMissingError

from tests.conftest import LAST_SESSION, TODAY, fake_close
from tickbase import yahoo as provider
from tickbase.yahoo import DailyBar, InstrumentFacts, ProviderError, RateLimited, Split


def test_bars_are_finished_sessions_only(yahoo):
    # The fake has a live bar for TODAY; the range asked for runs past it.
    bars = provider.fetch_history("SAN.MC", date(2026, 12, 7), TODAY).bars
    assert [b.date for b in bars] == [date(2026, 12, d) for d in (7, 8, 9, 10, 11)]
    # end is capped at the last finished day before asking Yahoo.
    assert yahoo.history_calls == [("SAN.MC", date(2026, 12, 7), date(2026, 12, 13))]


def test_bar_fields_keep_raw_and_adjusted_closes_apart(yahoo):
    (bar,) = provider.fetch_history("AAPL", LAST_SESSION, LAST_SESSION).bars
    close = fake_close(LAST_SESSION)
    assert bar == DailyBar(
        date=LAST_SESSION,
        open=close - 0.1,
        high=close + 0.5,
        low=close - 0.5,
        close=close,
        adj_close=round(close * 0.9, 4),
        volume=1000,
    )
    assert isinstance(bar.volume, int)


def test_range_after_last_finished_day_asks_nothing(yahoo):
    assert provider.fetch_history("AAPL", TODAY, TODAY) == provider.EMPTY_HISTORY
    assert yahoo.history_calls == []


def test_range_without_bars_is_empty_not_an_error(yahoo):
    # Before the listing: yfinance raises YFPricesMissingError.
    assert provider.fetch_history("NEWCO", date(2020, 1, 1), date(2020, 12, 31)) == provider.EMPTY_HISTORY


def test_failed_fetch_raises(yahoo):
    yahoo.history_error = ConnectionError("yahoo down")
    with pytest.raises(ProviderError):
        provider.fetch_history("AAPL", date(2026, 1, 1), date(2026, 2, 1))


def test_http_error_answer_is_a_failure_not_an_empty_range(yahoo):
    yahoo.history_error = YFPricesMissingError("AAPL", " (1d)(Yahoo status_code = 500)")
    with pytest.raises(ProviderError):
        provider.fetch_history("AAPL", date(2026, 1, 1), date(2026, 2, 1))


def test_unknown_symbol_history_is_a_failure(yahoo):
    # Facts are checked before any history load; a Symbol that loses its
    # timezone afterwards is more likely a transient failure than "no bars".
    with pytest.raises(ProviderError):
        provider.fetch_history("NOPE", date(2026, 1, 1), date(2026, 2, 1))


def test_rows_without_prices_are_dropped():
    index = pd.DatetimeIndex(["2026-12-10", "2026-12-11"])
    df = pd.DataFrame(
        {
            "Open": [float("nan"), 1.0],
            "High": [float("nan"), 2.0],
            "Low": [float("nan"), 0.5],
            "Close": [float("nan"), 1.5],
            "Adj Close": [float("nan"), float("nan")],
            "Volume": [0, float("nan")],
            "Dividends": [0.2, 0.0],
        },
        index=index,
    )
    history = provider.history_from_frame(df, date(2026, 12, 11))
    (bar,) = history.bars
    assert bar.date == date(2026, 12, 11)
    assert bar.adj_close is None and bar.volume is None
    # The action on the row without prices is kept.
    assert history.dividends == [date(2026, 12, 10)]


def test_splits_and_dividends_come_with_the_bars(yahoo):
    yahoo.splits["AAPL"] = [(date(2026, 12, 9), 4.0), (TODAY, 2.0)]
    yahoo.dividends["AAPL"] = [(date(2026, 12, 8), 0.25)]
    history = provider.fetch_history("AAPL", date(2026, 12, 7), TODAY)
    # Today's session is unfinished: its Split comes with tomorrow's fetch.
    assert history.splits == [Split(date=date(2026, 12, 9), ratio=4.0)]
    assert history.dividends == [date(2026, 12, 8)]
    assert len(history.bars) == 5


def test_a_frame_without_action_columns_has_no_actions():
    index = pd.DatetimeIndex(["2026-12-11"])
    df = pd.DataFrame({"Open": [1.0], "High": [2.0], "Low": [0.5], "Close": [1.5]}, index=index)
    history = provider.history_from_frame(df, date(2026, 12, 11))
    assert (len(history.bars), history.splits, history.dividends) == (1, [], [])


def test_facts_of_a_stock_and_an_index(yahoo):
    assert provider.fetch_facts("SAN.MC") == InstrumentFacts(
        symbol="SAN.MC",
        name="Banco Santander",
        currency="EUR",
        instrument_type="stock",
        listing_country="ES",
        price_hint=3,
        exchange="MCE",
        description="Banco Santander, S.A. is a bank.",
    )
    gspc = provider.fetch_facts("^GSPC")
    assert gspc.instrument_type == "index"
    assert gspc.listing_country == "US"
    assert gspc.exchange == "SNP"
    assert gspc.description is None


def test_facts_blank_exchange_and_description_are_none(yahoo):
    yahoo.infos["AAPL"].update(exchange="", longBusinessSummary="  ")
    facts = provider.fetch_facts("AAPL")
    assert (facts.exchange, facts.description) == (None, None)


def test_facts_name_falls_back_to_long_name_and_currency_keeps_case(yahoo):
    facts = provider.fetch_facts("NEWCO")
    assert facts.name == "NewCo plc"
    assert facts.currency == "GBp"


def test_facts_of_unknown_symbol_is_none(yahoo):
    assert provider.fetch_facts("NOPE") is None


def test_facts_lookup_failure_raises(yahoo, monkeypatch):
    def boom(symbol):
        raise ConnectionError("down")

    monkeypatch.setattr(yahoo, "Ticker", boom)
    with pytest.raises(ProviderError):
        provider.fetch_facts("AAPL")


@pytest.mark.parametrize(
    "market, country",
    [
        ("es_market", "ES"),
        ("us_market", "US"),
        ("dr_market", "DE"),  # Germany's regional exchanges
        ("sr_market", "SA"),  # Saudi Arabia
        ("ccc_market", None),
        ("es", None),
        (None, None),
    ],
)
def test_listing_country(market, country):
    assert provider.listing_country(market) == country


def test_search_maps_types(yahoo):
    results = provider.search("s&p")
    assert [(r.symbol, r.instrument_type) for r in results] == [
        ("^GSPC", "index"),
        ("SPY", "etf"),
        ("ES=F", "future"),
        ("^SPX", "index"),
        ("SAN.MC", "stock"),
    ]
    assert results[3].name == "S&P 500 INDEX"


def test_search_restricted_to_indexes_returns_only_indexes(yahoo):
    results = provider.search("s&p", types={"index"})
    assert [r.symbol for r in results] == ["^GSPC", "^SPX"]


def test_search_limit_and_blank_query(yahoo):
    assert len(provider.search("s&p", limit=2)) == 2
    assert provider.search("   ") == []
    assert yahoo.search_calls == ["s&p"]


def test_search_failure_raises(yahoo):
    yahoo.search_error = ConnectionError("down")
    with pytest.raises(ProviderError):
        provider.search("s&p")


# --- throttling ---------------------------------------------------------------


def test_throttled_history_is_rate_limited_not_an_empty_range(yahoo):
    yahoo.rate_limited = True
    with pytest.raises(RateLimited, match="rate limited"):
        provider.fetch_history("AAPL", date(2026, 1, 1), date(2026, 2, 1))


def test_throttled_facts_are_rate_limited_not_unknown(yahoo):
    yahoo.rate_limited = True
    with pytest.raises(RateLimited):
        provider.fetch_facts("AAPL")


def test_throttled_search_is_rate_limited(yahoo):
    yahoo.rate_limited = True
    with pytest.raises(RateLimited):
        provider.search("s&p")


def test_a_history_answer_with_status_429_is_rate_limited(yahoo):
    yahoo.history_error = YFPricesMissingError("AAPL", " (1d)(Yahoo status_code = 429)")
    with pytest.raises(RateLimited):
        provider.fetch_history("AAPL", date(2026, 1, 1), date(2026, 2, 1))


@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("yahoo down"),
        YFPricesMissingError("AAPL", " (1d)(Yahoo status_code = 500)"),
        YFTzMissingError("AAPL"),
    ],
)
def test_other_failures_are_not_rate_limited(yahoo, error):
    yahoo.history_error = error
    with pytest.raises(ProviderError) as raised:
        provider.fetch_history("AAPL", date(2026, 1, 1), date(2026, 2, 1))
    assert not isinstance(raised.value, RateLimited)


class _HTTPError(Exception):
    def __init__(self, status_code):
        super().__init__(f"HTTP {status_code}")
        self.response = type("Response", (), {"status_code": status_code})()


@pytest.mark.parametrize(
    "error, rate_limited",
    [
        (YFRateLimitError(), True),
        (YFPricesMissingError("AAPL", " (1d)(Yahoo status_code = 429)"), True),
        (_HTTPError(429), True),
        (_HTTPError(404), False),
        (YFPricesMissingError("AAPL", " (1d 2020-01-01 -> 2020-12-31)"), False),
        (ConnectionError("Too many open files"), False),
    ],
)
def test_is_rate_limited(error, rate_limited):
    assert provider.is_rate_limited(error) is rate_limited
