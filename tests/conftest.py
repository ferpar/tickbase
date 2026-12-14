"""Shared fixtures. No test touches the network or a real database."""

import hashlib
import math
import os

# Settings are read once and cached, so configure them before importing tickbase.
TEST_KEYS = {"asistrader": "test-key-asistrader", "portfolio": "test-key-portfolio"}
os.environ["APP_KEYS"] = ",".join(
    f"{app}:{hashlib.sha256(key.encode()).hexdigest()}" for app, key in TEST_KEYS.items()
)
os.environ["DATABASE_URL"] = "postgresql://unused:unused@localhost:1/unused"

import pandas as pd  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from procrastinate.testing import InMemoryConnector  # noqa: E402

from tickbase import quotes  # noqa: E402
from tickbase.main import app  # noqa: E402
from tickbase.queue import app as queue_app  # noqa: E402


class FakeYahoo:
    """Stands in for the `yfinance` module inside tickbase.quotes.

    `prices` maps Symbol → last close (NaN for a Symbol Yahoo lists but can't
    price). Symbols absent from `prices` are missing from the download frame.
    Like yfinance 1.6.0 with group_by="ticker", the frame has (symbol, field)
    MultiIndex columns even for one Symbol; `flat_single` mimics older
    versions, which returned flat OHLCV columns for a single Symbol.
    """

    def __init__(self, prices: dict[str, float], currencies: dict[str, str]):
        self.prices = prices
        self.currencies = currencies
        self.download_calls: list[list[str]] = []
        self.currency_calls: list[str] = []
        self.download_error: Exception | None = None
        self.flat_single = False

    def download(self, tickers, **kwargs):
        symbols = list(tickers)
        self.download_calls.append(symbols)
        if self.download_error is not None:
            raise self.download_error
        index = pd.DatetimeIndex(["2026-12-14"])
        known = [s for s in symbols if s in self.prices]
        if not known:
            return pd.DataFrame()
        if len(symbols) == 1 and self.flat_single:
            return pd.DataFrame({"Open": [1.0], "Close": [self.prices[symbols[0]]]}, index=index)
        columns = pd.MultiIndex.from_tuples(
            [(s, field) for s in known for field in ("Open", "Close")]
        )
        row = [v for s in known for v in (1.0, self.prices[s])]
        return pd.DataFrame([row], index=index, columns=columns)

    def Ticker(self, symbol):  # noqa: N802 - mirrors yfinance's API
        fake = self

        class _Ticker:
            @property
            def fast_info(self):
                fake.currency_calls.append(symbol)
                return {"currency": fake.currencies.get(symbol)}

        return _Ticker()


@pytest.fixture
def yahoo(monkeypatch):
    fake = FakeYahoo(
        prices={"SAN.MC": 4.512, "^GSPC": 6050.25, "AAPL": 231.5, "HALTED": math.nan},
        currencies={"SAN.MC": "EUR", "^GSPC": "USD", "AAPL": "USD"},
    )
    monkeypatch.setattr(quotes, "yf", fake)
    quotes.clear_caches()
    yield fake
    quotes.clear_caches()


@pytest.fixture
def queue_connector():
    connector = InMemoryConnector()
    with queue_app.replace_connector(connector):
        yield connector


@pytest.fixture
def client(queue_connector):
    with TestClient(app) as c:
        yield c


@pytest.fixture
def auth_headers():
    return {"X-App-Key": TEST_KEYS["asistrader"]}
