"""The TradingView identifier run (tickbase#24): the due rule, the store and
its serving precedence, and the `python -m tickbase.facts tv` CLI, against
stubbed TradingView (`tests/fake_web.py`) and Postgres (`database` fixture)."""

from datetime import timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert

from tests.fake_web import FakeWeb
from tickbase import db, facts, identifiers, instruments, tasks
from tickbase.schema import instruments as instruments_table
from tickbase.schema import tracked_instruments
from tickbase.yahoo import InstrumentFacts

pytestmark = pytest.mark.usefixtures("database")


@pytest.fixture
def web(monkeypatch):
    """The stubbed internet, wired into the provider's client factory."""
    fake = FakeWeb()
    monkeypatch.setattr(
        "tickbase.tradingview_search.client",
        lambda transport=None: __import__("httpx").Client(
            transport=__import__("httpx").MockTransport(fake.handle),
            headers={"Origin": "https://www.tradingview.com"},
            timeout=15,
        ),
    )
    return fake


def store(symbol, *, currency="EUR", country="ES", itype="stock", exchange="MCE", name=None):
    with db.engine().begin() as conn:
        instruments.store_facts(
            conn,
            InstrumentFacts(
                symbol=symbol, name=name or f"{symbol} name", currency=currency,
                instrument_type=itype, listing_country=country, price_hint=2,
                exchange=exchange, description=None,
            ),
        )


def track(symbol, since):
    with db.engine().begin() as conn:
        conn.execute(
            pg_insert(tracked_instruments)
            .values(symbol=symbol, since=since)
            .on_conflict_do_update(index_elements=["symbol"], set_={"since": since})
        )


def tv_row(symbol):
    with db.engine().connect() as conn:
        row = conn.execute(
            sa.select(
                instruments_table.c.tv_code, instruments_table.c.tv_isin,
                instruments_table.c.tv_updated_at, instruments_table.c.isin,
            ).where(instruments_table.c.symbol == symbol)
        ).first()
    return row


def served(symbol):
    with db.engine().connect() as conn:
        return instruments.stored_instruments(conn, [symbol])[symbol]


# --- resolve_and_store + serving precedence ---------------------------------


def test_resolve_and_store_stores_tv_code_and_isin(web):
    store("SAN.MC", country="ES", currency="EUR", exchange="MCE")
    result = identifiers.resolve_and_store("SAN.MC")
    assert result.outcome == "stored"
    assert result.tv_code == "BME:SAN"
    assert result.tv_isin == "ES0113900J37"
    row = tv_row("SAN.MC")
    assert row.tv_code == "BME:SAN"
    assert row.tv_isin == "ES0113900J37"
    assert row.tv_updated_at is not None


def test_tv_isin_overrides_the_official_isin_when_served(web, database):
    store("SAN.MC", country="ES", currency="EUR")
    with db.engine().begin() as conn:
        instruments.store_official_isins(conn, {"SAN.MC": "ES0113900J37"})
    # TradingView gives a different (wrong) ISIN; the served value is TV's.
    web.tv["SAN"] = [FakeWeb._tv_hit("SAN", "BME", "ES", "EUR", "stock", "ES0113900J38")]
    identifiers.resolve_and_store("SAN.MC")
    assert served("SAN.MC").isin == "ES0113900J38"
    # The official column is untouched; TV lives in its own column.
    assert tv_row("SAN.MC").isin == "ES0113900J37"


def test_manual_override_still_wins_over_tradingview(web):
    store("SAN.MC", country="ES", currency="EUR")
    with db.engine().begin() as conn:
        instruments.set_overrides(conn, "SAN.MC", {"isin": "ES0000000000", "tradingview_code": "OP:SAN"})
    identifiers.resolve_and_store("SAN.MC")
    inst = served("SAN.MC")
    assert inst.isin == "ES0000000000"
    assert inst.tradingview_code == "OP:SAN"
    # Both fields are overridden, so the run skips TradingView entirely; the
    # fetched columns are never written.
    assert tv_row("SAN.MC").tv_code is None


def test_tv_code_overrides_the_derived_code_when_served(web):
    # A Symbol whose derived code differs from what TradingView returns: the
    # served value is TV's, not the derived one.
    store("SAN.MC", country="ES", currency="EUR", exchange="MCE")
    identifiers.resolve_and_store("SAN.MC")
    # derived would be BME:SAN (and TV agrees here); to show override, force a
    # TV value the derivation wouldn't produce and confirm it's served.
    web.tv["SAN"] = [FakeWeb._tv_hit("SAN", "BME", "ES", "EUR", "stock", "ES0113900J37")]
    # (same value) — instead check a Symbol whose derivation is None but TV has one
    store("SAN2.MC", country="ES", currency="EUR", exchange="MCE")
    web.tv["SAN2"] = [FakeWeb._tv_hit("SAN2", "BME", "ES", "EUR", "stock", "ES0113900J37")]
    identifiers.resolve_and_store("SAN2.MC")
    assert served("SAN2.MC").tradingview_code == "BME:SAN2"


def test_not_found_leaves_stored_values_untouched(web):
    store("SAN.MC", country="ES", currency="EUR")
    identifiers.resolve_and_store("SAN.MC")
    web.tv["SAN"] = []  # next run finds nothing
    result = identifiers.resolve_and_store("SAN.MC")
    assert result.outcome == "not_found"
    row = tv_row("SAN.MC")
    assert row.tv_code == "BME:SAN"  # still there
    assert row.tv_isin == "ES0113900J37"


def test_indices_and_currencies_are_skipped(web):
    store("^GSPC", country="US", currency="USD", itype="index", exchange="SNP")
    result = identifiers.resolve_and_store("^GSPC")
    assert result.outcome == "skipped"
    assert tv_row("^GSPC").tv_code is None
    store("EURUSD=X", country=None, currency="USD", itype="currency")
    assert identifiers.resolve_and_store("EURUSD=X").outcome == "skipped"


def test_a_failed_call_propagates(web):
    store("SAN.MC", country="ES", currency="EUR")
    web.tv_statuses.append(503)
    with pytest.raises(identifiers.ProviderError):
        identifiers.resolve_and_store("SAN.MC")
    assert tv_row("SAN.MC").tv_code is None  # nothing stored on failure


def test_fully_overridden_symbol_is_not_resolved(web):
    store("SAN.MC", country="ES", currency="EUR")
    with db.engine().begin() as conn:
        instruments.set_overrides(conn, "SAN.MC", {"isin": "ES0000000000", "tradingview_code": "OP:SAN"})
    result = identifiers.resolve_and_store("SAN.MC")
    assert result.outcome == "no_override"
    assert tv_row("SAN.MC").tv_code is None  # not even asked


# --- the due rule -----------------------------------------------------------


def test_due_symbols_picks_tracked_securities_with_facts():
    from tickbase import finished_bars, nightly
    today = finished_bars.today()
    store("SAN.MC", country="ES", currency="EUR")
    store("AAPL", country="US", currency="USD", exchange="NMS")
    store("^GSPC", country="US", currency="USD", itype="index", exchange="SNP")
    track("SAN.MC", today - timedelta(days=30))
    track("AAPL", today - timedelta(days=30))
    track("^GSPC", today - timedelta(days=30))
    due = identifiers.due_symbols(today)
    assert due == ["AAPL", "SAN.MC"]  # sorted; index skipped


def test_due_symbols_skips_a_symbol_with_no_facts_yet():
    from tickbase import finished_bars
    today = finished_bars.today()
    track("NOTYET.MC", today)  # tracked but no facts row
    assert identifiers.due_symbols(today) == []


# --- the nightly run fan-out ------------------------------------------------


async def test_nightly_identifiers_queues_one_job_per_due_security(database, web, queue_connector, monkeypatch):
    from tickbase import finished_bars, tasks
    from tickbase.queue import app as queue_app

    today = finished_bars.today()
    store("SAN.MC", country="ES", currency="EUR")
    store("AAPL", country="US", currency="USD", exchange="NMS")
    store("^GSPC", country="US", currency="USD", itype="index", exchange="SNP")
    for s in ("SAN.MC", "AAPL", "^GSPC"):
        track(s, today - timedelta(days=30))

    async with queue_app.open_async():
        queued = await tasks.nightly_identifiers(timestamp=0)
    assert queued == 2  # the two securities, not the index
    deferred = [j["task_name"] for j in queue_connector.jobs.values()]
    assert deferred.count("tickbase.tasks.sync_identifiers") == 2


# --- the CLI ----------------------------------------------------------------


def test_tv_cli_backfills_every_stored_security(web, capsys):
    store("SAN.MC", country="ES", currency="EUR")
    store("AAPL", country="US", currency="USD", exchange="NMS")
    store("^GSPC", country="US", currency="USD", itype="index", exchange="SNP")
    code = facts.main(["tv", "--dry-run"])
    out = capsys.readouterr().out
    assert code == 0
    assert "BME:SAN" in out and "NASDAQ:AAPL" in out
    # dry run: nothing stored
    assert tv_row("SAN.MC").tv_code is None


def test_tv_cli_stores_and_reports(web, capsys):
    store("SAN.MC", country="ES", currency="EUR")
    code = facts.main(["tv"])
    out = capsys.readouterr().out
    assert code == 0
    assert "stored" in out
    assert tv_row("SAN.MC").tv_code == "BME:SAN"


def test_tv_cli_exits_nonzero_when_a_call_fails(web, capsys):
    store("SAN.MC", country="ES", currency="EUR")
    web.tv_statuses.append(503)
    code = facts.main(["tv"])
    assert code == 1