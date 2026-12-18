"""ESMA FIRDS as an ISIN source for Spanish listings (tickbase#21): finding
this week's equities files, parsing them, and the name check. Stubbed
excerpts of the real files (`tests/fake_web.py`); no database, no network."""

import json
from datetime import date

import pytest

from tests.fake_web import FIRDS_RECORDS_1, FIRDS_RECORDS_2, FakeWeb, firds_index, firds_xml, firds_zip
from tickbase import firds
from tickbase.firds import FirdsShare
from tickbase.listings import SourceError

TODAY = date(2026, 12, 14)


def parse(records, today=TODAY):
    return firds.parse(firds_zip("F", firds_xml("F", records)), today)


def test_reads_the_shares_admitted_on_a_bme_venue():
    shares = parse(FIRDS_RECORDS_1 + FIRDS_RECORDS_2)
    assert shares == [
        FirdsShare("ES0113900J37", "BANCO SANTANDER S.A.", "XMAD"),
        FirdsShare("ES0113211835", "BANCO BILBAO VIZCAYA ARGENTARIA, S.A.", "XMAD"),
        FirdsShare("ES0148396007", "INDUSTRIA DE DISEÑO TEXTIL S.A. INDITEX-", "XMAD"),
        FirdsShare("ES0144580Y14", "ACCIONES IBERDROLA", "XMAD"),
        FirdsShare("ES0178430E18", "TELEFONICA,S.A.", "XMAD"),
        FirdsShare("ES0171996095", "GRIFOLS S.A. CLASE B", "XMAD"),
    ]  # not Santander's Xetra record, not other venues', not one whose trading ended


def test_a_termination_date_still_to_come_keeps_the_share():
    [record] = [r for r in FIRDS_RECORDS_2 if "ES0105066007" in r]
    assert parse([record], today=date(2026, 1, 29)) == [
        FirdsShare("ES0105066007", "CELLNEX TELECOM, S.A.", "XMAD")
    ]
    assert parse([record], today=date(2026, 1, 30)) == []


@pytest.mark.parametrize(
    "body",
    [
        b"not a zip",
        firds_zip("F", "<BizData><unclosed>"),
        firds_zip("F", firds_xml("F", [])),  # no records at all: a changed format, not "nothing listed"
    ],
)
def test_a_file_that_isnt_a_fulins_file_is_an_error(body):
    with pytest.raises(SourceError):
        firds.parse(body, TODAY)


def test_this_weeks_equities_files_from_the_index():
    web = FakeWeb()
    assert firds.latest_equity_files(web.client()) == [
        "https://firds.esma.europa.eu/firds/FULINS_E_20261212_01of02.zip",
        "https://firds.esma.europa.eu/firds/FULINS_E_20261212_02of02.zip",
    ]
    [request] = web.requests
    assert request.url.params["q"] == "file_name:FULINS_E_*"
    assert request.url.params["sort"] == "publication_date desc"


def test_an_incomplete_week_is_an_error():
    web = FakeWeb()
    index = json.loads(firds_index())
    index["response"]["docs"] = [d for d in index["response"]["docs"] if not d["file_name"].endswith("02of02.zip")
                                 or "20261205" in d["file_name"]]
    web.files["firds_index"] = json.dumps(index)
    with pytest.raises(SourceError, match="parts"):
        firds.latest_equity_files(web.client())


def test_an_empty_index_is_an_error():
    web = FakeWeb()
    web.files["firds_index"] = json.dumps({"response": {"numFound": 0, "docs": []}})
    with pytest.raises(SourceError):
        firds.latest_equity_files(web.client())


def test_fetch_reads_every_part_once_per_isin():
    shares = firds.fetch(FakeWeb().client(), TODAY)
    assert [s.isin for s in shares] == [
        "ES0113900J37", "ES0113211835", "ES0148396007", "ES0144580Y14", "ES0178430E18", "ES0171996095",
    ]


@pytest.mark.parametrize(
    "firds_name, yahoo_name",
    [
        ("BANCO SANTANDER S.A.", "Banco Santander, S.A."),
        ("ACCIONES IBERDROLA", "Iberdrola, S.A."),
        ("INDUSTRIA DE DISEÑO TEXTIL S.A. INDITEX-", "Industria de Diseño Textil, S.A."),
        ("TELEFONICA,S.A.", "Telefónica, S.A."),
        ("BANCO BILBAO VIZCAYA ARGENTARIA, S.A.", "Banco Bilbao Vizcaya Argentaria, S.A."),
        ("AENA, S.M.E., S.A.", "Aena S.M.E., S.A."),
        ("GRIFOLS S.A. CLASE B", "Grifols, S.A."),
        ("ACS, ACTIVIDADES DE CONSTRUCCION Y SERVICIOS, S.A.", "ACS, Actividades de Construccion y Servicios"),
        # Yahoo's real short names: cut at 30 characters, a non-ASCII letter
        # turned into "...".
        ("INDUSTRIA DE DISE\u00d1O TEXTIL S.A. INDITEX-", "INDUSTRIA DE DISE...O TEXTIL S."),
        ("BANCO BILBAO VIZCAYA ARGENTARIA, S.A.", "BANCO BILBAO VIZCAYA ARGENTARI"),
    ],
)
def test_names_agree_ignoring_case_accents_punctuation_and_legal_forms(firds_name, yahoo_name):
    assert firds.same_name(firds_name, yahoo_name)


@pytest.mark.parametrize(
    "firds_name, yahoo_name",
    [
        ("BANCO SANTANDER S.A.", "Banco Bilbao Vizcaya Argentaria, S.A."),
        ("TELEFONICA,S.A.", "Iberdrola, S.A."),
        ("BANCO SANTANDER S.A.", None),
        ("S.A.", "S.A."),  # nothing left to compare
        ("BANCO SANTANDER S.A.", "BANCO SABADELL"),  # a shared word isn't enough
        ("BANCO SANTANDER S.A.", "BANCO SAN"),  # a cut word counts from 4 letters
    ],
)
def test_names_that_dont_agree(firds_name, yahoo_name):
    assert not firds.same_name(firds_name, yahoo_name)


@pytest.mark.parametrize("ticker, symbol", [("SAN", "SAN.MC"), ("GRF/P", "GRF-P.MC"), ("bbva", "BBVA.MC")])
def test_openfigi_tickers_match_yahoo_symbols_whatever_the_separator(ticker, symbol):
    assert firds.ticker_key(ticker) == firds.ticker_key(symbol.removesuffix(".MC"))
