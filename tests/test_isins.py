"""The ISIN backfill and the gap report (tickbase#17, #21), against stubbed
downloads (`tests/fake_web.py`) and Postgres (`database` fixture), through
`python -m tickbase.facts isins|gaps` and `GET /v1/instruments`."""

import pytest
import sqlalchemy as sa

from tests.fake_web import FIRDS_DATE, FIRDS_RECORDS_1, FakeWeb, firds_xml, firds_zip
from tickbase import db, facts, instruments, isins
from tickbase.openfigi import OpenFigi
from tickbase.schema import instruments as instruments_table
from tickbase.yahoo import InstrumentFacts

pytestmark = pytest.mark.usefixtures("database")


@pytest.fixture
def web(monkeypatch):
    """The stubbed internet, wired into the commands; OpenFIGI never sleeps."""
    fake = FakeWeb()
    monkeypatch.setattr(isins, "http_client", fake.client)
    monkeypatch.setattr(
        isins, "openfigi_client", lambda client: OpenFigi(client, api_key=None, sleep=lambda s: None)
    )
    return fake


def store(*symbols, instrument_type="stock", exchange=None, names=None):
    names = names or {}
    with db.engine().begin() as conn:
        for symbol in symbols:
            instruments.store_facts(conn, InstrumentFacts(
                symbol=symbol, name=names.get(symbol, f"{symbol} name"), currency="EUR",
                instrument_type=instrument_type, listing_country=None, price_hint=2, exchange=exchange,
                description=None,
            ))


def stored_isins(database):
    with database.connect() as conn:
        return dict(conn.execute(sa.select(instruments_table.c.symbol, instruments_table.c.isin)).all())


def backfill(web, dry_run=False):
    with web.client() as client:
        return isins.backfill(client, isins.openfigi_client(client), dry_run=dry_run)


def outcomes(report):
    return {r.symbol: r.outcome for r in report.results}


def figi_jobs(web):
    return sorted((j["idValue"], j["exchCode"]) for batch in web.figi_requests for j in batch)


# --- the backfill ---------------------------------------------------------


def test_fills_isins_of_euronext_and_xetra_listings(web, database):
    store("SAN.PA", "ASML.AS", "ABI.BR", "EDP.LS", "ENI.MI", "EQNR.OL", "RYA.IR", "SAP.DE")
    store("IWDA.AS", "VWCE.MI", "EUNL.DE", instrument_type="etf")
    report = backfill(web)
    assert set(outcomes(report).values()) == {"stored"}
    assert stored_isins(database) == {
        "SAN.PA": "FR0000120578", "ASML.AS": "NL0010273215", "ABI.BR": "BE0974293251",
        "EDP.LS": "PTEDP0AM0009", "ENI.MI": "IT0003132476", "EQNR.OL": "NO0010096985",
        "RYA.IR": "IE00BYTBXV33", "SAP.DE": "DE0007164600",
        "IWDA.AS": "IE00B4L5Y983", "VWCE.MI": "IE00BK5BQT80", "EUNL.DE": "IE00B4L5Y983",
    }
    # Each ISIN was cross-checked with its venue's exchange code.
    assert ("DE0007164600", "GR") in figi_jobs(web)
    assert ("IE00B4L5Y983", "NA") in figi_jobs(web) and ("IE00B4L5Y983", "GR") in figi_jobs(web)


def test_a_second_run_changes_nothing_and_asks_openfigi_nothing(web, database):
    store("SAN.PA", "SAP.DE")
    backfill(web)
    before = stored_isins(database)
    web.requests.clear()
    report = backfill(web)
    assert outcomes(report) == {"SAN.PA": "unchanged", "SAP.DE": "unchanged"}
    assert web.figi_requests == []
    assert stored_isins(database) == before


def test_only_instruments_on_covered_venues_are_looked_for(web, database):
    store("HSBA.L", "AAPL", "^GSPC", "SAN.PA")
    report = backfill(web)
    assert outcomes(report) == {"SAN.PA": "stored"}
    assert figi_jobs(web) == [("FR0000120578", "FP")]


def test_a_bad_check_digit_is_reported_not_stored(web, database):
    store("BAD.PA")
    [result] = backfill(web).results
    assert (result.outcome, result.isin) == ("bad_check_digit", "FR0000120579")
    assert stored_isins(database) == {"BAD.PA": None}
    assert web.figi_requests == []


@pytest.mark.parametrize(
    "rig, outcome",
    [
        (lambda web: web.figi.update({("FR0000120578", "FP"): ["SNY"]}), "figi_mismatch"),
        (lambda web: web.figi.pop(("FR0000120578", "FP")), "figi_not_found"),
        (lambda web: web.figi_job_errors.add(("FR0000120578", "FP")), "figi_failed"),
        (lambda web: web.figi_statuses.extend([500]), "figi_failed"),
    ],
)
def test_an_isin_openfigi_doesnt_confirm_is_reported_not_stored(web, database, rig, outcome):
    store("SAN.PA")
    rig(web)
    [result] = backfill(web).results
    assert (result.symbol, result.outcome, result.isin) == ("SAN.PA", outcome, "FR0000120578")
    assert stored_isins(database) == {"SAN.PA": None}


def test_a_mismatch_says_what_openfigi_answered(web, database):
    store("SAN.PA")
    web.figi[("FR0000120578", "FP")] = ["SNY"]
    [result] = backfill(web).results
    assert "SNY" in result.detail


def test_a_changed_isin_replaces_the_stored_one_once_confirmed(web, database):
    store("MC.PA")
    with database.begin() as conn:
        conn.execute(sa.update(instruments_table).values(isin="FR0000120578"))
    [result] = backfill(web).results
    assert result.outcome == "stored"
    assert stored_isins(database) == {"MC.PA": "FR0000121014"}


def test_an_unconfirmed_new_isin_leaves_the_stored_one(web, database):
    store("MC.PA")
    with database.begin() as conn:
        conn.execute(sa.update(instruments_table).values(isin="FR0000120578"))
    web.figi.pop(("FR0000121014", "FP"))
    backfill(web)
    assert stored_isins(database) == {"MC.PA": "FR0000120578"}


def test_overrides_are_never_replaced(web, database, client, auth_headers):
    store("SAN.PA")
    assert facts.main(["override", "SAN.PA", "--isin", "US0378331005"]) == 0
    [result] = backfill(web).results
    assert result.outcome == "overridden"
    assert web.figi_requests == []
    body = client.get("/v1/instruments", params={"symbols": "SAN.PA"}, headers=auth_headers).json()
    assert body["instruments"]["SAN.PA"]["isin"] == "US0378331005"


def test_a_symbol_with_two_isins_on_its_venue_is_ambiguous(web, database):
    store("TWIN.PA")
    [result] = backfill(web).results
    assert result.outcome == "ambiguous"
    assert "FR0000121014" in result.detail and "FR0000120578" in result.detail
    assert stored_isins(database) == {"TWIN.PA": None}


def test_a_listing_on_two_venues_is_found_on_each(web, database):
    store("SOLB.BR", "SOLB.PA")
    backfill(web)
    assert stored_isins(database) == {"SOLB.BR": "BE0003470755", "SOLB.PA": "BE0003470755"}


def test_a_symbol_missing_from_its_venues_file_is_not_listed(web, database):
    store("NOPE.PA", "NOPE.DE")
    assert outcomes(backfill(web)) == {"NOPE.PA": "not_listed", "NOPE.DE": "not_listed"}


def test_a_failed_download_is_reported_and_the_rest_still_filled(web, database):
    store("SAP.DE", "NOPE.DE", "SAN.PA")
    web.files["xetra_csv"] = None
    report = backfill(web)
    assert set(report.source_errors) == {"xetra"}
    assert outcomes(report) == {"SAP.DE": "source_failed", "NOPE.DE": "source_failed", "SAN.PA": "stored"}


def test_dry_run_checks_but_stores_nothing(web, database):
    store("SAN.PA")
    [result] = backfill(web, dry_run=True).results
    assert result.outcome == "stored"
    assert stored_isins(database) == {"SAN.PA": None}


def test_no_instrument_on_a_covered_venue_downloads_nothing(web, database):
    store("AAPL")
    assert backfill(web).results == []
    assert web.requests == []


# --- serving --------------------------------------------------------------


def test_the_found_isin_is_served_and_an_override_wins(web, database, client, auth_headers):
    store("SAN.PA")
    backfill(web)

    def served():
        body = client.get("/v1/instruments", params={"symbols": "SAN.PA"}, headers=auth_headers).json()
        return body["instruments"]["SAN.PA"]["isin"]

    assert served() == "FR0000120578"
    assert facts.main(["override", "SAN.PA", "--isin", "US0378331005"]) == 0
    assert served() == "US0378331005"
    assert facts.main(["clear", "SAN.PA", "--isin"]) == 0
    assert served() == "FR0000120578"


def test_a_facts_refresh_keeps_the_found_isin(web, database, yahoo):
    yahoo.infos["SAN.PA"] = {"quoteType": "EQUITY", "shortName": "Sanofi", "currency": "EUR"}
    store("SAN.PA")
    backfill(web)
    assert facts.main(["refresh", "SAN.PA", "--pause", "0"]) == 0
    assert stored_isins(database) == {"SAN.PA": "FR0000120578"}


# --- the gap report -------------------------------------------------------


def test_the_gap_report_lists_every_instrument_missing_an_isin_or_a_tradingview_code(web, database):
    store("SAN.PA", "SAP.DE", "RYA.IR")  # both found: no gap
    store("AAPL", exchange="NMS")  # code derived, no ISIN
    store("^VIX", instrument_type="index")  # neither
    store("HSBA.L")  # code derived, no source for LSE
    store("7203.T")  # neither
    backfill(web)
    gaps = {g.symbol: (g.missing_isin, g.missing_tradingview_code) for g in isins.gaps()}
    assert gaps == {
        "AAPL": (True, False),
        "^VIX": (True, True),
        "HSBA.L": (True, False),
        "7203.T": (True, True),
    }


def test_an_override_fills_a_gap(web, database):
    store("^VIX", instrument_type="index")
    assert facts.main(["override", "^VIX", "--tv", "CBOE:VIX"]) == 0
    assert [(g.symbol, g.missing_isin, g.missing_tradingview_code) for g in isins.gaps()] == [("^VIX", True, False)]


def test_the_gap_report_prints_a_ready_to_paste_override_command(database, capsys):
    store("AAPL", exchange="NMS")
    store("^VIX", instrument_type="index")
    assert facts.main(["gaps"]) == 0
    out = capsys.readouterr().out
    assert "python -m tickbase.facts override AAPL --isin ''\n" in out
    # Quoted for the shell; an empty value is refused, so pasting it unfilled stores nothing.
    assert "python -m tickbase.facts override '^VIX' --isin '' --tv ''\n" in out
    assert "# ^VIX: ^VIX name (index)" in out


def test_a_pasted_command_left_unfilled_is_refused():
    with pytest.raises(SystemExit) as exit_:
        facts.main(["override", "AAPL", "--isin", ""])
    assert exit_.value.code == 2


# --- the command ------------------------------------------------------------


def test_the_isins_command_fills_reports_and_ends_with_the_gaps(web, database, capsys):
    store("SAN.PA", "BAD.PA", "AAPL")
    assert facts.main(["isins"]) == 0
    out = capsys.readouterr().out
    assert "SAN.PA: stored FR0000120578" in out
    assert "BAD.PA: bad_check_digit FR0000120579" in out
    assert "python -m tickbase.facts override AAPL --isin ''" in out
    assert "python -m tickbase.facts override BAD.PA --isin ''" in out
    assert stored_isins(database)["SAN.PA"] == "FR0000120578"


def test_the_isins_command_fails_when_a_source_does(web, database, capsys):
    store("SAP.DE")
    web.files["xetra_page"] = None
    assert facts.main(["isins"]) == 1
    assert "xetra" in capsys.readouterr().out


def test_the_isins_command_dry_run(web, database):
    store("SAN.PA")
    assert facts.main(["isins", "--dry-run"]) == 0
    assert stored_isins(database) == {"SAN.PA": None}


# --- Spanish listings: ESMA FIRDS + OpenFIGI + the name check ---------------------

# Yahoo's names for them (its real short names, as stored).
SPANISH = {
    "SAN.MC": "BANCO SANTANDER S.A.",
    "BBVA.MC": "BANCO BILBAO VIZCAYA ARGENTARIA",
    "ITX.MC": "INDUSTRIA DE DISE...O TEXTIL S.",
    "IBE.MC": "ACCIONES IBERDROLA",
    "TEF.MC": "TELEFONICA,S.A.",
    "GRF-P.MC": "Grifols, S.A.",
}


def store_spanish(*symbols, names=None):
    store(*symbols, names={**SPANISH, **(names or {})})


def esma_requests(web):
    return [r for r in web.requests if r.url.host.endswith("esma.europa.eu")]


def test_fills_spanish_isins_from_firds(web, database):
    store_spanish(*SPANISH)
    report = backfill(web)
    assert set(outcomes(report).values()) == {"stored"}
    assert stored_isins(database) == {
        "SAN.MC": "ES0113900J37", "BBVA.MC": "ES0113211835", "ITX.MC": "ES0148396007",
        "IBE.MC": "ES0144580Y14", "TEF.MC": "ES0178430E18", "GRF-P.MC": "ES0171996095",
    }
    # Every FIRDS ISIN on BME was mapped on BME's exchange code, once.
    assert figi_jobs(web) == sorted((isin, "SM") for isin in [
        "ES0113900J37", "ES0113211835", "ES0148396007", "ES0144580Y14", "ES0178430E18", "ES0171996095",
    ])


def test_a_spanish_rerun_changes_nothing_and_asks_openfigi_nothing(web, database):
    store_spanish("SAN.MC", "TEF.MC")
    backfill(web)
    web.requests.clear()
    assert outcomes(backfill(web)) == {"SAN.MC": "unchanged", "TEF.MC": "unchanged"}
    assert web.figi_requests == []


def test_stored_isins_are_never_mapped_again(web, database):
    store_spanish("SAN.MC", "TEF.MC")
    backfill(web)
    store_spanish("IBE.MC")
    web.requests.clear()
    assert outcomes(backfill(web)) == {"SAN.MC": "unchanged", "TEF.MC": "unchanged", "IBE.MC": "stored"}
    mapped = {isin for isin, _ in figi_jobs(web)}
    assert "ES0144580Y14" in mapped and not mapped & {"ES0113900J37", "ES0178430E18"}


def test_a_name_that_disagrees_is_reported_not_stored(web, database):
    store_spanish("SAN.MC", names={"SAN.MC": "Telefonica, S.A."})
    [result] = backfill(web).results
    assert (result.outcome, result.isin) == ("name_mismatch", "ES0113900J37")
    assert "BANCO SANTANDER S.A." in result.detail and "Telefonica, S.A." in result.detail
    assert stored_isins(database) == {"SAN.MC": None}


def test_two_firds_isins_mapping_to_one_ticker_are_ambiguous(web, database):
    store_spanish("SAN.MC")
    web.figi[("ES0178430E18", "SM")] = ["SAN"]
    [result] = backfill(web).results
    assert result.outcome == "ambiguous"
    assert "ES0113900J37" in result.detail and "ES0178430E18" in result.detail
    assert stored_isins(database) == {"SAN.MC": None}


def test_a_bad_check_digit_from_firds_is_reported_not_stored(web, database):
    name = f"FULINS_E_{FIRDS_DATE}_01of02"
    web.files[f"{name}.zip"] = firds_zip(
        name, firds_xml(name, [r.replace("ES0113900J37", "ES0113900J38") for r in FIRDS_RECORDS_1])
    )
    web.figi[("ES0113900J38", "SM")] = ["SAN"]
    store_spanish("SAN.MC")
    [result] = backfill(web).results
    assert (result.outcome, result.isin) == ("bad_check_digit", "ES0113900J38")
    assert stored_isins(database) == {"SAN.MC": None}


@pytest.mark.parametrize("symbol, name", [("XYZ.MC", "Xyz, S.A."), ("CLNX.MC", "Cellnex Telecom, S.A.")])
def test_a_spanish_symbol_no_firds_isin_maps_to_is_not_listed(web, database, symbol, name):
    # Cellnex's record says its trading on XMAD has ended, so it isn't read.
    store(symbol, names={symbol: name})
    assert outcomes(backfill(web)) == {symbol: "not_listed"}


def test_failed_mappings_leave_spanish_symbols_unresolved(web, database):
    store_spanish("SAN.MC")
    web.figi_statuses = [500]
    assert outcomes(backfill(web)) == {"SAN.MC": "figi_failed"}
    assert stored_isins(database) == {"SAN.MC": None}


def test_a_changed_spanish_isin_replaces_the_stored_one_once_matched(web, database):
    store_spanish("SAN.MC")
    with database.begin() as conn:
        conn.execute(sa.update(instruments_table).values(isin="US0378331005"))  # not in FIRDS any more
    [result] = backfill(web).results
    assert (result.outcome, result.detail) == ("stored", "was US0378331005")
    assert stored_isins(database) == {"SAN.MC": "ES0113900J37"}


def test_spanish_overrides_are_never_replaced_nor_looked_up(web, database):
    store_spanish("SAN.MC")
    assert facts.main(["override", "SAN.MC", "--isin", "US0378331005"]) == 0
    assert outcomes(backfill(web)) == {"SAN.MC": "overridden"}
    assert esma_requests(web) == [] and web.figi_requests == []


def test_firds_failing_reports_source_failed_and_keeps_stored_isins(web, database, capsys):
    store_spanish("SAN.MC", "TEF.MC")
    backfill(web)
    store_spanish("IBE.MC")
    web.files["firds_index"] = None
    assert facts.main(["isins"]) == 1
    out = capsys.readouterr().out
    assert "firds: couldn't be read" in out
    assert "IBE.MC: source_failed" in out
    assert stored_isins(database) == {"SAN.MC": "ES0113900J37", "TEF.MC": "ES0178430E18", "IBE.MC": None}


def test_a_changed_firds_format_is_a_source_failure(web, database):
    store_spanish("SAN.MC")
    web.files[f"FULINS_E_{FIRDS_DATE}_02of02.zip"] = b"<html>maintenance</html>"
    report = backfill(web)
    assert set(report.source_errors) == {"firds"}
    assert outcomes(report) == {"SAN.MC": "source_failed"}


def test_spanish_dry_run_stores_nothing(web, database):
    store_spanish("SAN.MC")
    assert outcomes(backfill(web, dry_run=True)) == {"SAN.MC": "stored"}
    assert stored_isins(database) == {"SAN.MC": None}


def test_spanish_and_euronext_listings_in_one_run(web, database):
    store_spanish("SAN.MC")
    store("SAN.PA")
    assert outcomes(backfill(web)) == {"SAN.MC": "stored", "SAN.PA": "stored"}
    assert stored_isins(database) == {"SAN.MC": "ES0113900J37", "SAN.PA": "FR0000120578"}
