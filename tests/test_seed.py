"""The seed command (issue #5), end to end: a throwaway AsisTrader-shaped
source database next to Tickbase's (same Postgres server), the fake provider,
the in-memory queue and a worker running the jobs."""

from datetime import date

import pytest
import sqlalchemy as sa

from tests.conftest import LAST_SESSION, TODAY, fake_close, weekdays
from tickbase import seed
from tickbase.config import to_sqlalchemy_url
from tickbase.queue import app as queue_app
from tickbase.schema import daily_bars, fx_rates, tracked_currencies, tracked_instruments

pytestmark = pytest.mark.usefixtures("database")

SOURCE_DB = "asistrader_source"

# A minimal copy of AsisTrader's tables the seed reads.
SOURCE_DDL = """
CREATE TABLE tickers (symbol varchar PRIMARY KEY, name varchar, currency varchar);
CREATE TABLE market_data (
    id serial PRIMARY KEY, ticker varchar NOT NULL REFERENCES tickers(symbol), date date NOT NULL,
    open float, high float, low float, close float, adj_close float, volume float,
    UNIQUE (ticker, date));
CREATE TABLE benchmarks (symbol varchar PRIMARY KEY, name varchar, currency varchar);
CREATE TABLE benchmark_market_data (
    id serial PRIMARY KEY, benchmark varchar NOT NULL REFERENCES benchmarks(symbol), date date NOT NULL,
    open float, high float, low float, close float, volume float,
    UNIQUE (benchmark, date));
CREATE TABLE fx_rates (
    id serial PRIMARY KEY, currency varchar(3) NOT NULL, date date NOT NULL, rate_to_usd float NOT NULL,
    UNIQUE (currency, date));
"""

# The provisional close AsisTrader kept for SAN.MC (a sync mid-session).
PROVISIONAL_DAY = date(2026, 12, 4)


@pytest.fixture(scope="session")
def source_url(pg_url):
    """A libpq URL to a fresh AsisTrader-shaped database on the test server."""
    url = sa.make_url(to_sqlalchemy_url(pg_url))
    admin = sa.create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{SOURCE_DB}"'))
        conn.execute(sa.text(f'CREATE DATABASE "{SOURCE_DB}"'))
    admin.dispose()
    source = url.set(database=SOURCE_DB)
    engine = sa.create_engine(source)
    with engine.begin() as conn:
        conn.exec_driver_sql(SOURCE_DDL)
    engine.dispose()
    return source.set(drivername="postgresql").render_as_string(hide_password=False)


@pytest.fixture
def source(source_url):
    """The source database, emptied; returns a writable engine to fill it."""
    engine = sa.create_engine(to_sqlalchemy_url(source_url))
    with engine.begin() as conn:
        conn.execute(sa.text("TRUNCATE market_data, benchmark_market_data, fx_rates, tickers, benchmarks"))
    yield engine
    engine.dispose()


def add_ticker(engine, symbol, currency, days, closes=None):
    closes = closes or {}
    with engine.begin() as conn:
        conn.execute(sa.text("INSERT INTO tickers (symbol, currency) VALUES (:s, :c)"), {"s": symbol, "c": currency})
        if days:
            conn.execute(
                sa.text("INSERT INTO market_data (ticker, date, close, adj_close) VALUES (:s, :d, :c, :c)"),
                [{"s": symbol, "d": d, "c": closes.get(d, fake_close(d))} for d in days],
            )


def add_benchmark(engine, symbol, days):
    with engine.begin() as conn:
        conn.execute(sa.text("INSERT INTO benchmarks (symbol, currency) VALUES (:s, 'USD')"), {"s": symbol})
        conn.execute(
            sa.text("INSERT INTO benchmark_market_data (benchmark, date, close) VALUES (:s, :d, :c)"),
            [{"s": symbol, "d": d, "c": fake_close(d)} for d in days],
        )


def add_rates(engine, currency, days):
    with engine.begin() as conn:
        conn.execute(
            sa.text("INSERT INTO fx_rates (currency, date, rate_to_usd) VALUES (:c, :d, :r)"),
            [{"c": currency, "d": d, "r": fake_close(d)} for d in days],
        )


@pytest.fixture
def asistrader(source):
    """What AsisTrader holds: bars that match the provider's, except one
    provisional SAN.MC close and an unfinished bar for today; NEWCO from
    before the provider's first bar; GONE.MC, which the provider doesn't
    know; EMPTY, a ticker without bars; a benchmark; EUR and GBP rates."""
    san_days = weekdays(date(2026, 10, 1), LAST_SESSION) + [TODAY]
    add_ticker(source, "SAN.MC", "EUR", san_days, {PROVISIONAL_DAY: fake_close(PROVISIONAL_DAY) + 0.37, TODAY: 99.0})
    add_ticker(source, "AAPL", "USD", weekdays(date(2026, 11, 2), LAST_SESSION))
    add_ticker(source, "NEWCO", "GBp", weekdays(date(2026, 10, 1), LAST_SESSION))
    add_ticker(source, "GONE.MC", "EUR", weekdays(date(2026, 11, 2), date(2026, 11, 27)))
    add_ticker(source, "EMPTY", "USD", [])
    add_benchmark(source, "^GSPC", weekdays(date(2026, 9, 1), LAST_SESSION))
    add_rates(source, "EUR", weekdays(date(2026, 10, 1), LAST_SESSION))
    add_rates(source, "GBP", weekdays(date(2026, 11, 2), LAST_SESSION))
    return source


@pytest.fixture
def worker(queue_connector, monkeypatch):
    """Run queued jobs, retries included (as if their backoff had passed),
    until none is left. Periodic tasks are left out."""
    monkeypatch.setattr(queue_app.periodic_registry, "periodic_tasks", {})

    async def run() -> None:
        for _ in range(10):
            todo = [j for j in queue_connector.jobs.values() if j["status"] == "todo"]
            if not todo:
                return
            for job in todo:
                job["scheduled_at"] = None
            await queue_app.run_worker_async(wait=False, install_signal_handlers=False)
        raise AssertionError("jobs still queued after 10 rounds")

    return run


def jobs(connector, status=None):
    return sorted(
        (j["task_name"].rsplit(".", 1)[1], next(iter(j["args"].values())))
        for j in connector.jobs.values()
        if status is None or j["status"] == status
    )


def test_plan_lists_every_series_from_its_earliest_date(asistrader, source_url, capsys):
    plan = seed.load_plan(source_url)
    assert [(t.key, t.kinds, t.since) for t in plan.symbols] == [
        ("AAPL", ("instrument",), date(2026, 11, 2)),
        ("GONE.MC", ("instrument",), date(2026, 11, 2)),
        ("NEWCO", ("instrument",), date(2026, 10, 1)),
        ("SAN.MC", ("instrument",), date(2026, 10, 1)),
        ("^GSPC", ("benchmark",), date(2026, 9, 1)),
    ]
    assert [(t.key, t.since) for t in plan.currencies] == [("EUR", date(2026, 10, 1)), ("GBP", date(2026, 11, 2))]
    assert plan.skipped == [("instrument", "EMPTY", "no stored history in AsisTrader")]

    assert seed.main(["plan", "--source-url", source_url]) == 0
    out = capsys.readouterr().out
    assert "5 Symbols and 2 currencies to track (7 need a load)." in out
    assert "SAN.MC           2026-10-01  instrument           track" in out
    assert "instrument EMPTY: no stored history in AsisTrader" in out


def test_a_symbol_in_tickers_and_benchmarks_is_tracked_once_from_the_earlier_date():
    sources = [
        seed.SourceSeries("instrument", "spy", "SPY", date(2026, 3, 1), LAST_SESSION, 10),
        seed.SourceSeries("benchmark", "SPY", "SPY", date(2026, 1, 5), LAST_SESSION, 10),
        seed.SourceSeries("currency", "USD", "USD", date(2026, 1, 5), LAST_SESSION, 10),
    ]
    plan = seed.make_plan(sources)
    assert plan.symbols == [seed.Target("SPY", ("instrument", "benchmark"), date(2026, 1, 5))]
    assert plan.currencies == []
    assert plan.skipped == [("currency", "USD", "USD is the anchor; nothing to load")]


async def test_run_tracks_everything_from_its_date_through_background_jobs(asistrader, source_url, yahoo, queue_connector, database):
    result = await seed.run(seed.load_plan(source_url))

    # Nothing is loaded inline: every load is a job.
    assert yahoo.history_calls == []
    assert jobs(queue_connector) == [
        ("sync_currency", "EUR"), ("sync_currency", "GBP"),
        ("sync_instrument", "AAPL"), ("sync_instrument", "GONE.MC"), ("sync_instrument", "NEWCO"),
        ("sync_instrument", "SAN.MC"), ("sync_instrument", "^GSPC"),
    ]
    assert sorted(result.new_jobs) == ["AAPL", "EUR", "GBP", "GONE.MC", "NEWCO", "SAN.MC", "^GSPC"]
    with database.connect() as conn:
        assert dict(conn.execute(sa.select(tracked_instruments.c.symbol, tracked_instruments.c.since)).all()) == {
            "AAPL": date(2026, 11, 2), "GONE.MC": date(2026, 11, 2), "NEWCO": date(2026, 10, 1),
            "SAN.MC": date(2026, 10, 1), "^GSPC": date(2026, 9, 1),
        }
        assert dict(conn.execute(sa.select(tracked_currencies.c.currency, tracked_currencies.c.since)).all()) == {
            "EUR": date(2026, 10, 1), "GBP": date(2026, 11, 2),
        }
        # Nothing was copied from AsisTrader.
        assert conn.execute(sa.select(sa.func.count()).select_from(daily_bars)).scalar_one() == 0
        assert conn.execute(sa.select(sa.func.count()).select_from(fx_rates)).scalar_one() == 0


async def test_run_again_queues_nothing_new(asistrader, source_url, yahoo, queue_connector, worker):
    plan = seed.load_plan(source_url)
    await seed.run(plan)
    queued = jobs(queue_connector)

    # While the jobs wait: everything is already queued.
    assert (await seed.run(plan)).new_jobs == []
    assert jobs(queue_connector) == queued

    # Once they're done: everything is loaded. GONE.MC, which the provider
    # doesn't know, was untracked by its job; a rerun tries it again.
    await worker()
    calls = yahoo.provider_calls
    again = await seed.run(plan)
    assert again.new_jobs == ["GONE.MC"]
    assert sorted(again.ready) == ["AAPL", "NEWCO", "SAN.MC", "^GSPC"]
    assert jobs(queue_connector, "todo") == [("sync_instrument", "GONE.MC")]
    assert yahoo.provider_calls == calls


async def test_report_lists_unloadable_and_late_starting_series(asistrader, source_url, yahoo, queue_connector, worker):
    yahoo.history_errors["AAPL"] = ConnectionError("Yahoo keeps failing")
    plan = seed.load_plan(source_url)
    await seed.run(plan)

    early = await seed.report(plan)
    assert early.jobs_waiting == 7
    assert {s.key: s.status for s in early.all}["SAN.MC"] == "pending"

    await worker()
    rep = await seed.report(plan)
    assert rep.jobs_waiting == 0
    by_key = {s.key: s for s in rep.all}
    assert {k: s.status for k, s in by_key.items()} == {
        "AAPL": "pending", "GONE.MC": "untracked", "NEWCO": "ok", "SAN.MC": "ok", "^GSPC": "ok",
        "EUR": "ok", "GBP": "ok",
    }
    assert {s.key: s.unloaded for s in rep.all if s.unloaded} == {
        "AAPL": "first load failed (retries spent)",
        "GONE.MC": "untracked: the provider doesn't know it",
    }
    # The provider's NEWCO starts on its listing date, after AsisTrader's first bar.
    assert [s.key for s in rep.all if s.starts_late] == ["NEWCO"]
    assert by_key["NEWCO"].earliest == date(2026, 11, 2)
    assert by_key["SAN.MC"].earliest == date(2026, 10, 1)
    assert by_key["SAN.MC"].latest == LAST_SESSION

    text = "\n".join(seed.format_report(rep))
    assert "Not loaded (2):" in text
    assert "  GONE.MC: untracked: the provider doesn't know it" in text
    assert "  NEWCO: Tickbase from 2026-11-02, AsisTrader from 2026-10-01" in text


async def test_compare_finds_the_provisional_close_and_nothing_else(asistrader, source_url, yahoo, queue_connector, worker, database):
    plan = seed.load_plan(source_url)
    await seed.run(plan)
    await worker()

    def snapshot():
        with database.connect() as conn:
            return [
                conn.execute(sa.select(sa.func.count()).select_from(t)).scalar_one()
                for t in (daily_bars, fx_rates, tracked_instruments, tracked_currencies)
            ]

    before, calls, queued = snapshot(), yahoo.provider_calls, len(queue_connector.jobs)
    result = seed.compare(source_url, plan.sources)

    assert [(d.kind, d.key, d.date) for d in result.differences] == [("instrument", "SAN.MC", PROVISIONAL_DAY)]
    by_key = {(s.kind, s.key): s for s in result.series}
    san = by_key[("instrument", "SAN.MC")]
    assert san.compared == len(weekdays(date(2026, 10, 1), LAST_SESSION))
    assert san.only_asistrader == 1  # today's unfinished bar
    assert by_key[("benchmark", "^GSPC")].compared == len(weekdays(date(2026, 9, 1), LAST_SESSION))
    assert by_key[("currency", "EUR")].differences == []
    assert by_key[("instrument", "GONE.MC")].compared == 0
    # NEWCO's AsisTrader bars from before the provider's listing are not differences.
    assert by_key[("instrument", "NEWCO")].only_asistrader == len(weekdays(date(2026, 10, 1), date(2026, 10, 30)))

    # It reads only.
    assert snapshot() == before
    assert yahoo.provider_calls == calls
    assert len(queue_connector.jobs) == queued

    text = "\n".join(seed.format_comparison(result))
    assert "1 series differ, on 1 days in all" in text
    assert "instrument SAN.MC           2026-12-04" in text


def test_the_source_session_is_read_only(source, source_url):
    engine = seed.source_engine(source_url)
    try:
        with engine.connect() as conn:
            assert conn.execute(sa.text("SHOW transaction_read_only")).scalar_one() == "on"
            with pytest.raises(sa.exc.DBAPIError) as err:
                conn.execute(sa.text("INSERT INTO tickers (symbol) VALUES ('X')"))
            assert err.value.orig.sqlstate == "25006"  # read_only_sql_transaction
    finally:
        engine.dispose()
    with source.connect() as conn:
        assert conn.execute(sa.text("SELECT count(*) FROM tickers")).scalar_one() == 0


def test_the_cli_needs_a_source(monkeypatch, capsys):
    monkeypatch.delenv(seed.SOURCE_URL_ENV, raising=False)
    assert seed.main(["plan"]) == 2
    assert seed.SOURCE_URL_ENV in capsys.readouterr().err
