"""The derived TradingView Code (tickbase#16): one table-driven test per rule.
No database, no network."""

from pathlib import Path

import pytest

from tickbase.tradingview import tradingview_code

SRC = Path(__file__).resolve().parent.parent / "src"


@pytest.mark.parametrize(
    "symbol, code",
    [
        ("SAN.MC", "BME:SAN"),
        ("SAP.DE", "XETR:SAP"),
        ("SAP.F", "FWB:SAP"),
        ("ASML.AS", "EURONEXT:ASML"),
        ("MC.PA", "EURONEXT:MC"),
        ("ABI.BR", "EURONEXT:ABI"),
        ("EDP.LS", "EURONEXT:EDP"),
        ("RYA.IR", "EURONEXT:RYA"),
        ("ENI.MI", "MIL:ENI"),
        ("HSBA.L", "LSE:HSBA"),
        ("NESN.SW", "SIX:NESN"),
        ("OMV.VI", "VIE:OMV"),
        ("EQNR.OL", "OSL:EQNR"),
        ("ERIC-B.ST", "OMXSTO:ERIC_B"),
        ("KGH.WA", "GPW:KGH"),
        ("4YW.F", "FWB:4YW"),
        ("SND.SG", "SWB:SND"),
        ("MSFT.TO", "TSX:MSFT"),
        ("SLV.CN", "CSE:SLV"),
        ("AMSC.MX", "BMV:AMSC"),
        ("LINDEINDIA.NS", "NSE:LINDEINDIA"),
        ("4503.T", "TSE:4503"),
        ("000660.KS", "KRX:000660"),
        ("1111.SR", "TADAWUL:1111"),
        ("0857.HK", "HKEX:857"),  # Hong Kong tickers drop the leading zeros
    ],
)
def test_a_yahoo_suffix_maps_to_a_tradingview_prefix(symbol, code):
    # The suffix decides, whatever exchange code Yahoo reports.
    assert tradingview_code(symbol, "XXX") == code
    assert tradingview_code(symbol, None) == code


@pytest.mark.parametrize(
    "exchange, code",
    [
        ("NMS", "NASDAQ:AAPL"),
        ("NGM", "NASDAQ:AAPL"),
        ("NCM", "NASDAQ:AAPL"),
        ("NYQ", "NYSE:AAPL"),
        ("PCX", "AMEX:AAPL"),
        ("ASE", "AMEX:AAPL"),
        ("BTS", "CBOE:AAPL"),
    ],
)
def test_a_us_listing_takes_its_prefix_from_the_exchange_code(exchange, code):
    assert tradingview_code("AAPL", exchange) == code


@pytest.mark.parametrize(
    "symbol, exchange, code",
    [
        ("BRK-B", "NYQ", "NYSE:BRK.B"),
        ("BF-B", "NYQ", "NYSE:BF.B"),
        ("BT-A.L", None, "LSE:BT.A"),
        ("VOLV-B.ST", None, "OMXSTO:VOLV_B"),
    ],
)
def test_share_class_separators_are_fixed(symbol, exchange, code):
    assert tradingview_code(symbol, exchange) == code


@pytest.mark.parametrize(
    "symbol, code",
    [
        ("^IBEX", "BME:IBC"),
        ("^GSPC", "SP:SPX"),
        ("^STOXX50E", "STOXX:SX5E"),
        ("^GDAXI", "XETR:DAX"),
        ("^FCHI", "EURONEXT:PX1"),
        ("^AEX", "EURONEXT:AEX"),
        ("^FTSE", "FTSE:UKX"),
        ("^NDX", "NASDAQ:NDX"),
        ("^IXIC", "NASDAQ:IXIC"),
        ("^DJI", "DJ:DJI"),
        ("^N225", "TVC:NI225"),
    ],
)
def test_indices_come_from_a_hand_kept_table(symbol, code):
    # Yahoo's exchange code for an index says nothing about TradingView's.
    assert tradingview_code(symbol, "SNP") == code


@pytest.mark.parametrize(
    "symbol, exchange",
    [
        ("^VIX", "CXI"),  # an index not in the table
        ("AAPL", None),  # a US listing without an exchange code
        ("AAPL", "PNK"),  # an exchange code with no prefix (OTC)
        ("FPH.NZ", "NZE"),  # a suffix with no prefix
        ("EURUSD=X", "CCY"),  # a currency pair
        ("ES=F", "CME"),  # a future
        ("BTC-USD", "CCC"),  # a cryptocurrency
        ("SAP-X.DE", None),  # a share class on a venue whose separator isn't known
        (".MC", None),  # no symbol before the suffix
    ],
)
def test_anything_not_covered_stays_empty(symbol, exchange):
    assert tradingview_code(symbol, exchange) is None


def test_only_tradingview_search_contacts_tradingview():
    """ADR 0002 as amended: the operator directed that TradingView's symbol
    search be used, so exactly one module — `tradingview_search.py`, the
    sanctioned provider — may name a TradingView host. Nothing else may."""
    offenders = [
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if "tradingview.com" in path.read_text().lower()
    ]
    assert offenders == ["tickbase/tradingview_search.py"]
