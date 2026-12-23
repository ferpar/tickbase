"""Shared fixtures. No test touches the network.

Most tests need no database either. Those that exercise storage (upserts,
advisory locks, tracking, bars queries) run against a real Postgres through the
`database` fixture: a throwaway `postgres:16-alpine` container (testcontainers),
started once per run, only when such a test runs, and migrated with
`alembic upgrade heads`. Docker must be running; if it isn't, those tests fail
rather than skip.

Set TEST_DATABASE_URL to use an existing server instead (faster loops, or CI
without Docker): its database is created if missing and migrated, e.g.
TEST_DATABASE_URL=postgresql://tickbase:tickbase@localhost:5433/tickbase_test
"""

import hashlib
import math
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# Settings are read once and cached, so configure them before importing tickbase.
TEST_KEYS = {"asistrader": "test-key-asistrader", "portfolio": "test-key-portfolio"}
os.environ["APP_KEYS"] = ",".join(
    f"{app}:{hashlib.sha256(key.encode()).hexdigest()}" for app, key in TEST_KEYS.items()
)
os.environ["DATABASE_URL"] = "postgresql://unused:unused@localhost:1/unused"
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
POSTGRES_IMAGE = "postgres:16-alpine"  # the image docker-compose.yml deploys

import pandas as pd  # noqa: E402
import pytest  # noqa: E402
import sqlalchemy as sa  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from procrastinate.testing import InMemoryConnector  # noqa: E402
from yfinance.exceptions import YFPricesMissingError, YFRateLimitError, YFTzMissingError  # noqa: E402

from tickbase import db, finished_bars, quotes, throttle, tracking, yahoo as yahoo_module  # noqa: E402
from tickbase.config import to_sqlalchemy_url  # noqa: E402
from tickbase.main import app  # noqa: E402
from tickbase.queue import app as queue_app  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

# The tests' "today" (UTC): a Monday, so the last finished session is Friday.
TODAY = date(2026, 12, 14)
LAST_SESSION = date(2026, 12, 11)


def weekdays(start: date, end: date) -> list[date]:
    """Monday-to-Friday dates in start..end (inclusive): the fake's sessions."""
    out, day = [], start
    while day <= end:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def fake_close(day: date) -> float:
    return round(10 + (day.toordinal() % 1000) / 10, 2)


class FakeYahoo:
    """Stands in for the `yfinance` module inside tickbase.yahoo.

    Quotes (`history(period="1d")`, counted in `quote_calls`): `prices` maps
    Symbol → last close (NaN for a Symbol Yahoo lists but can't price); a
    Symbol absent from `prices` is unknown (YFTzMissingError). `quote_errors`
    fails one Symbol's fetch; `quote_rate_limited` throttles one Symbol's
    fetch (as Yahoo does partway through a burst). Currency comes from
    `fast_info` (`currencies`, counted in `currency_calls`).

    History: every weekday from the Symbol's `listed` date has a bar, up to
    and including `today` (whose bar is unfinished, as Yahoo's live bar is),
    or up to its `last_traded` date. `history_errors` fails one Symbol.
    Close is `fake_close(day)`, Adj Close 90% of it. `splits` and `dividends`
    (Symbol → [(date, value)]) appear in the action columns on their date,
    and, like Yahoo, restate every earlier bar once their date has come
    (`today`): Close (and open, high, low) divided by the Split's ratio, Adj
    Close also by 2% per dividend. Like yfinance, a range
    with no bars raises YFPricesMissingError and an unknown Symbol
    YFTzMissingError (the code under test passes raise_errors=True).

    Facts come from `infos` (yfinance's `.info`: `exchange` is Yahoo's
    exchange code, `longBusinessSummary` the description); search returns
    `search_quotes`.

    `rate_limited` makes every history, facts and search call raise
    yfinance's `YFRateLimitError`, as when Yahoo throttles (the call is
    still counted).
    """

    def __init__(self, prices: dict[str, float], currencies: dict[str, str]):
        self.prices = prices
        self.currencies = currencies
        self.quote_calls: list[str] = []
        self.currency_calls: list[str] = []
        self.quote_errors: dict[str, Exception] = {}
        self.quote_rate_limited: set[str] = set()

        self.today = TODAY
        self.listed: dict[str, date] = {
            "SAN.MC": date(2000, 1, 3),
            "AAPL": date(1990, 1, 2),
            "^GSPC": date(1990, 1, 2),
            "NEWCO": date(2026, 11, 2),  # listed recently
            # FX pairs (`<CCY>USD=X`).
            "EURUSD=X": date(2003, 12, 1),
            "GBPUSD=X": date(2003, 12, 1),
            "JPYUSD=X": date(2003, 12, 1),
        }
        self.splits: dict[str, list[tuple[date, float]]] = {}
        self.dividends: dict[str, list[tuple[date, float]]] = {}
        # The last session a Symbol traded (no bars after it: halted, delisted).
        self.last_traded: dict[str, date] = {}
        self.infos: dict[str, dict] = {
            "SAN.MC": {"quoteType": "EQUITY", "shortName": "Banco Santander", "currency": "EUR",
                       "market": "es_market", "priceHint": 3, "exchange": "MCE",
                       "longBusinessSummary": "Banco Santander, S.A. is a bank."},
            "AAPL": {"quoteType": "EQUITY", "shortName": "Apple Inc.", "currency": "USD",
                     "market": "us_market", "priceHint": 2, "exchange": "NMS",
                     "longBusinessSummary": "Apple Inc. designs smartphones."},
            # Yahoo has no business summary for an index.
            "^GSPC": {"quoteType": "INDEX", "shortName": "S&P 500", "currency": "USD",
                      "market": "us_market", "priceHint": 2, "exchange": "SNP"},
            # A listing the TradingView tables don't cover (no exchange code).
            "NEWCO": {"quoteType": "EQUITY", "longName": "NewCo plc", "currency": "GBp",
                      "market": "gb_market", "priceHint": 2},
            "EURUSD=X": {"quoteType": "CURRENCY", "shortName": "EUR/USD", "currency": "USD"},
            "GBPUSD=X": {"quoteType": "CURRENCY", "shortName": "GBP/USD", "currency": "USD"},
            "JPYUSD=X": {"quoteType": "CURRENCY", "shortName": "JPY/USD", "currency": "USD"},
        }
        self.search_quotes: list[dict] = [
            {"symbol": "^GSPC", "quoteType": "INDEX", "exchange": "SNP", "shortname": "S&P 500"},
            {"symbol": "SPY", "quoteType": "ETF", "exchange": "PCX", "shortname": "SPDR S&P 500"},
            {"symbol": "ES=F", "quoteType": "FUTURE", "exchange": "CME", "shortname": "E-Mini S&P 500"},
            {"symbol": "^SPX", "quoteType": "INDEX", "exchange": "WCB", "longname": "S&P 500 INDEX"},
            {"symbol": "SAN.MC", "quoteType": "EQUITY", "exchange": "MCE", "shortname": "Banco Santander"},
        ]
        self.history_calls: list[tuple[str, date, date]] = []
        self.info_calls: list[str] = []
        self.search_calls: list[str] = []
        self.history_error: Exception | None = None
        # Per-Symbol history failures (a Symbol Yahoo keeps failing on).
        self.history_errors: dict[str, Exception] = {}
        self.search_error: Exception | None = None
        # Fail every history call after this many have succeeded (a crash mid-load).
        self.fail_history_after: int | None = None
        self.history_delay = 0.0
        self.rate_limited = False
        self._lock = threading.Lock()

    @property
    def provider_calls(self) -> int:
        return (len(self.history_calls) + len(self.info_calls) + len(self.search_calls)
                + len(self.quote_calls) + len(self.currency_calls))

    def _quote_history(self, symbol: str, **kwargs):
        with self._lock:
            self.quote_calls.append(symbol)
        if self.rate_limited or symbol in self.quote_rate_limited:
            raise YFRateLimitError()
        if symbol in self.quote_errors:
            raise self.quote_errors[symbol]
        if symbol not in self.prices:
            raise YFTzMissingError(symbol)
        index = pd.DatetimeIndex([pd.Timestamp(self.today)]).tz_localize("Europe/Madrid")
        return pd.DataFrame({"Open": [1.0], "Close": [self.prices[symbol]]}, index=index)

    def history_frame(self, symbol: str, start: date, end_exclusive: date) -> pd.DataFrame:
        first = max(start, self.listed[symbol])
        last = min(end_exclusive - timedelta(days=1), self.today, self.last_traded.get(symbol, date.max))
        days = weekdays(first, last)
        # Actions whose date has come restate every earlier bar.
        splits = [(d, r) for d, r in self.splits.get(symbol, []) if d <= self.today]
        dividends = [(d, a) for d, a in self.dividends.get(symbol, []) if d <= self.today]
        closes, adj_closes = [], []
        for day in days:
            close = fake_close(day)
            for split_day, ratio in splits:
                if day < split_day:
                    close /= ratio
            adj = close * 0.9
            for dividend_day, _ in dividends:
                if day < dividend_day:
                    adj *= 0.98
            closes.append(round(close, 6))
            adj_closes.append(round(adj, 4))
        split_on = dict(splits)
        dividend_on = dict(dividends)
        index = pd.DatetimeIndex([pd.Timestamp(d) for d in days]).tz_localize("Europe/Madrid")
        return pd.DataFrame(
            {
                "Open": [c - 0.1 for c in closes],
                "High": [c + 0.5 for c in closes],
                "Low": [c - 0.5 for c in closes],
                "Close": closes,
                "Adj Close": adj_closes,
                "Volume": [1000 + i for i in range(len(days))],
                "Dividends": [dividend_on.get(d, 0.0) for d in days],
                "Stock Splits": [split_on.get(d, 0.0) for d in days],
            },
            index=index,
        )

    def _history(self, symbol: str, start, end, **kwargs):
        start, end = date.fromisoformat(start), date.fromisoformat(end)
        with self._lock:
            succeeded = len(self.history_calls)
            self.history_calls.append((symbol, start, end - timedelta(days=1)))
        if self.history_delay:
            time.sleep(self.history_delay)
        if self.rate_limited:
            raise YFRateLimitError()
        if self.history_error is not None:
            raise self.history_error
        if symbol in self.history_errors:
            raise self.history_errors[symbol]
        if self.fail_history_after is not None and succeeded >= self.fail_history_after:
            raise ConnectionError("worker killed")
        if symbol not in self.listed:
            raise YFTzMissingError(symbol)
        df = self.history_frame(symbol, start, end)
        if df.empty:
            raise YFPricesMissingError(symbol, f" (1d {start} -> {end})")
        return df

    def Ticker(self, symbol):  # noqa: N802 - mirrors yfinance's API
        fake = self

        class _Ticker:
            @property
            def fast_info(self):
                with fake._lock:
                    fake.currency_calls.append(symbol)
                return {"currency": fake.currencies.get(symbol)}

            @property
            def info(self):
                fake.info_calls.append(symbol)
                if fake.rate_limited:
                    raise YFRateLimitError()
                return dict(fake.infos.get(symbol, {"trailingPegRatio": None}))

            def history(self, **kwargs):
                if "period" in kwargs:
                    return fake._quote_history(symbol, **kwargs)
                return fake._history(symbol, **kwargs)

        return _Ticker()

    def Search(self, query, **kwargs):  # noqa: N802 - mirrors yfinance's API
        self.search_calls.append(query)
        if self.rate_limited:
            raise YFRateLimitError()
        if self.search_error is not None:
            raise self.search_error

        class _Search:
            quotes = [dict(q) for q in self.search_quotes]

        return _Search()


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Pin Tickbase's clock to TODAY. Returns a setter to move it."""
    current = [TODAY]
    monkeypatch.setattr(finished_bars, "today", lambda: current[0])

    def set_today(day: date) -> None:
        current[0] = day

    return set_today


@pytest.fixture(autouse=True)
def history_floor(monkeypatch):
    """Pin the History Floor (`tracking.history_floor`). By default there is
    none (`date.max`): every Tracked Instrument is kept from its App's date,
    so tests about loading aren't about the floor. Returns a setter; the
    floor's own tests set it (`set_floor(HISTORY_FLOOR)`)."""
    current = [date.max]
    monkeypatch.setattr(tracking, "history_floor", lambda: current[0])

    def set_floor(day: date) -> None:
        current[0] = day

    return set_floor


class ThrottleClock:
    def __init__(self):
        self.now = datetime.now(timezone.utc)

    def advance(self, by: timedelta) -> None:
        self.now += by


@pytest.fixture
def throttle_clock(monkeypatch):
    """Pin the throttle's clock (`throttle.now`) to the real time when the
    test starts, so pauses end in the real future, as the in-memory queue's
    `scheduled_at` expects; `advance` moves it forward."""
    clock = ThrottleClock()
    monkeypatch.setattr(throttle, "now", lambda: clock.now)
    return clock


@pytest.fixture
def quote_clock(monkeypatch):
    """Pin the Quotes' clock (`quotes.now`, the time a Quote is taken and
    checked) to the real time, to the second, when the test starts;
    `advance` moves it forward."""
    clock = ThrottleClock()
    clock.now = clock.now.replace(microsecond=0)
    monkeypatch.setattr(quotes, "now", lambda: clock.now)
    return clock


@pytest.fixture
def yahoo_unreachable(monkeypatch):
    """Yahoo can't be reached: any use of yfinance fails the test."""

    class Unreachable:
        def __getattr__(self, name):
            raise AssertionError(f"yfinance.{name} used: Yahoo is unreachable")

    monkeypatch.setattr(yahoo_module, "yf", Unreachable())


@pytest.fixture
def yahoo(monkeypatch):
    fake = FakeYahoo(
        prices={"SAN.MC": 4.512, "^GSPC": 6050.25, "AAPL": 231.5, "HALTED": math.nan},
        currencies={"SAN.MC": "EUR", "^GSPC": "USD", "AAPL": "USD"},
    )
    monkeypatch.setattr(yahoo_module, "yf", fake)
    return fake


@pytest.fixture
def queue_connector():
    connector = InMemoryConnector()
    with queue_app.replace_connector(connector):
        yield connector


@pytest.fixture
def night(clock, yahoo):
    """Move Tickbase's clock and the fake provider to a night's date."""

    def at(day: date) -> None:
        clock(day)
        yahoo.today = day

    return at


@pytest.fixture
def worker(queue_connector, monkeypatch):
    """Run the queued jobs until none is left to run now. Retries are due at
    once (as if their backoff had passed). Periodic tasks are left out so the
    worker never defers a real run by itself."""
    monkeypatch.setattr(queue_app.periodic_registry, "periodic_tasks", {})

    async def run() -> None:
        for job in queue_connector.jobs.values():
            if job["status"] == "todo":
                job["scheduled_at"] = None
        await queue_app.run_worker_async(wait=False, install_signal_handlers=False)

    return run


@pytest.fixture
def client(queue_connector):
    with TestClient(app) as c:
        yield c


@pytest.fixture
def auth_headers():
    return {"X-App-Key": TEST_KEYS["asistrader"]}


# --- Postgres -------------------------------------------------------------

TABLES = (
    "daily_bars", "splits", "instruments", "tracked_instruments", "tracked_currencies",
    "fx_rates", "nightly_runs", "nightly_run_symbols", "provider_throttle", "quotes",
)


def _ensure_database(url: sa.URL) -> None:
    """Create `url`'s database on an existing server if it's missing."""
    admin = sa.create_engine(
        url.set(database="postgres"), isolation_level="AUTOCOMMIT", connect_args={"connect_timeout": 2}
    )
    try:
        with admin.connect() as conn:
            exists = conn.execute(
                sa.text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": url.database}
            ).first()
            if not exists:
                conn.execute(sa.text(f'CREATE DATABASE "{url.database}"'))
    except sa.exc.OperationalError as e:
        pytest.fail(f"TEST_DATABASE_URL: Postgres not reachable at {url.host}:{url.port}: {e}")
    finally:
        admin.dispose()


@pytest.fixture(scope="session")
def pg_url():
    """A libpq URL to an empty Postgres database for this test run."""
    if TEST_DATABASE_URL:
        _ensure_database(sa.make_url(to_sqlalchemy_url(TEST_DATABASE_URL)))
        yield TEST_DATABASE_URL
        return

    from testcontainers.community.postgres import PostgresContainer

    try:
        container = PostgresContainer(POSTGRES_IMAGE, driver=None)
        container.start()
    except Exception as e:
        pytest.fail(
            f"Couldn't start a {POSTGRES_IMAGE} container for the storage tests "
            f"(is Docker running?), or set TEST_DATABASE_URL: {e}"
        )
    try:
        yield container.get_connection_url()
    finally:
        container.stop()


@pytest.fixture(scope="session")
def pg_engine(pg_url):
    url = sa.make_url(to_sqlalchemy_url(pg_url))
    engine = sa.create_engine(url, pool_size=8, max_overflow=4)
    config = Config(str(ROOT / "alembic.ini"), attributes={"configure_logger": False})
    with engine.connect() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, "heads")
        conn.commit()
    yield engine
    engine.dispose()


@pytest.fixture
def database(pg_engine):
    """A clean, migrated Postgres database that Tickbase's code uses."""
    with pg_engine.begin() as conn:
        conn.execute(sa.text(f"TRUNCATE {', '.join(TABLES)}"))
    previous = db.use_engine(pg_engine)
    yield pg_engine
    db.use_engine(previous)
