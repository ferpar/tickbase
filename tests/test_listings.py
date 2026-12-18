"""The official listing files (tickbase#17): parsing each format, mapping
venues to Yahoo suffixes, and the downloads, against stubbed files. No
database, no network."""

import pytest

from tests.fake_web import EURONEXT_ETFS, EURONEXT_STOCKS, XETRA_CSV, FakeWeb
from tickbase import listings
from tickbase.listings import Listing


def by_symbol(found):
    return {(l.symbol, l.isin): l for l in found}


@pytest.mark.parametrize(
    "market, venues",
    [
        ("Euronext Paris", ["PA"]),
        ("Euronext Amsterdam", ["AS"]),
        ("Euronext Brussels", ["BR"]),
        ("Euronext Lisbon", ["LS"]),
        ("Euronext Milan", ["MI"]),
        ("Euronext Dublin", ["IR"]),
        ("Oslo Børs", ["OL"]),
        ("Euronext Growth Paris", ["PA"]),
        ("Euronext Access Lisbon", ["LS"]),
        ("Euronext Expand Oslo", ["OL"]),
        ("Euronext Growth Oslo", ["OL"]),
        ("Euronext Brussels, Paris", ["BR", "PA"]),
        ("Euronext Growth Brussels, Paris", ["BR", "PA"]),
        ("Euronext Paris, Amsterdam, Brussels", ["PA", "AS", "BR"]),
        ("Euronext Amsterdam - Multi-currency Trading", ["AS"]),
        ("ETF Plus", ["MI"]),  # Borsa Italiana's ETF market
        ("Euronext Global Equity Market", []),
        ("Trading After Hours", []),
        ("EuroTLX", []),
        ("Euronext Expert Market", []),
    ],
)
def test_euronext_markets_map_to_yahoo_suffixes(market, venues):
    assert [v.suffix for v in listings.euronext_venues(market)] == venues


def test_euronext_stocks_file():
    found = by_symbol(listings.parse_euronext(EURONEXT_STOCKS, "euronext_stocks"))
    assert found[("MC.PA", "FR0000121014")] == Listing(
        symbol="MC.PA", isin="FR0000121014", ticker="MC", exch_code="FP", source="euronext_stocks"
    )
    assert {(s, l.exch_code) for (s, _), l in found.items()} >= {
        ("SAN.PA", "FP"), ("ASML.AS", "NA"), ("ABI.BR", "BB"), ("EDP.LS", "PL"), ("ENI.MI", "IM"),
        ("EQNR.OL", "NO"), ("RYA.IR", "ID"), ("AL2SI.PA", "FP"),
        # A listing on two venues is one Listing per venue.
        ("SOLB.BR", "BB"), ("SOLB.PA", "FP"),
    }
    # Markets that aren't a Euronext venue (the Global Equity Market) are left out.
    assert not any(isin == "US88554D2053" for _, isin in found)
    # Parsing doesn't judge: bad check digits and duplicates are the backfill's business.
    assert ("BAD.PA", "FR0000120579") in found
    assert {isin for s, isin in found if s == "TWIN.PA"} == {"FR0000121014", "FR0000120578"}


def test_euronext_etf_file_has_other_columns():
    found = by_symbol(listings.parse_euronext(EURONEXT_ETFS, "euronext_etfs"))
    assert set(found) == {
        ("IWDA.AS", "IE00B4L5Y983"),
        ("VWCE.MI", "IE00BK5BQT80"),
        ("CW8.PA", "LU1681043599"),
        ("ASIG.AS", "IE0007G78AC4"),
    }
    assert found[("VWCE.MI", "IE00BK5BQT80")].exch_code == "IM"


def test_xetra_file_matches_the_mnemonic_to_the_de_code():
    found = listings.parse_xetra(XETRA_CSV)
    assert found == [
        Listing(symbol="SAP.DE", isin="DE0007164600", ticker="SAP", exch_code="GR", source="xetra"),
        Listing(symbol="EUNL.DE", isin="IE00B4L5Y983", ticker="EUNL", exch_code="GR", source="xetra"),
    ]  # a row without a Mnemonic is skipped


@pytest.mark.parametrize(
    "parse, text",
    [
        (lambda t: listings.parse_euronext(t, "euronext_stocks"), "<html>Service unavailable</html>"),
        (lambda t: listings.parse_euronext(t, "euronext_stocks"), "Name;ISIN;Symbol;Market\n"),
        (listings.parse_xetra, "Market:;XETR\nsomething else;entirely\n"),
    ],
)
def test_a_file_in_another_format_is_an_error(parse, text):
    with pytest.raises(listings.SourceError):
        parse(text)


def test_xetra_csv_link_is_read_from_its_page():
    assert listings.xetra_csv_url(
        '<a href="/resource/blob/1528/ab/data/t7-xetr-allTradableInstruments.csv">x</a>'
    ) == "https://www.xetra.com/resource/blob/1528/ab/data/t7-xetr-allTradableInstruments.csv"
    with pytest.raises(listings.SourceError):
        listings.xetra_csv_url("<html>no link</html>")


def test_fetch_downloads_every_source():
    web = FakeWeb()
    found = listings.fetch(web.client())
    assert found.errors == {}
    symbols = {l.symbol for l in found.listings}
    assert {"MC.PA", "IWDA.AS", "VWCE.MI", "SAP.DE", "EUNL.DE"} <= symbols
    assert set(found.covered) == {"PA", "AS", "BR", "LS", "MI", "IR", "OL", "DE"}


def test_a_failed_source_is_reported_and_the_others_still_count():
    web = FakeWeb()
    web.files["xetra_csv"] = None
    found = listings.fetch(web.client())
    assert set(found.errors) == {"xetra"}
    assert "DE" not in found.covered  # nothing is known about .DE listings this run
    assert "PA" in found.covered
    assert not any(l.symbol.endswith(".DE") for l in found.listings)


def test_without_the_euronext_etf_list_euronext_suffixes_are_not_covered():
    web = FakeWeb()
    web.files["euronext_etfs"] = None
    found = listings.fetch(web.client())
    assert set(found.errors) == {"euronext_etfs"}
    # Without the ETF list an ETF missing from the stocks file isn't "not
    # listed": Euronext suffixes count as covered only when both files came.
    assert not {"PA", "AS", "BR", "LS", "MI", "IR", "OL"} & set(found.covered)
