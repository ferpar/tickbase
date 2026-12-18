"""The official listing files ISINs come from (ADR 0002, tickbase#17).

- Euronext's stocks download (Paris, Amsterdam, Brussels, Lisbon, Milan,
  Oslo, Dublin, with their Growth, Access and Expand segments) and its ETF
  download (the same venues, plus Borsa Italiana's ETFplus): semicolon CSVs
  with a byte-order mark, a header and three lines of preamble. Each row's
  `Market` names the venues it trades on ("Euronext Brussels, Paris").
- Xetra's "All tradable instruments" CSV, whose link (its path changes) is
  read from the instruments page: two lines of preamble, then a header. Its
  `Mnemonic` is the Yahoo Symbol before `.DE`.

Each row becomes one `Listing` per venue: the Yahoo Symbol it should match
exactly (`SAN` on Paris → `SAN.PA`), its ISIN, the exchange's own ticker
and the venue's exchange code, which is what OpenFIGI checks it against.
Other exchanges (BME, LSE, SIX) publish nothing as easy to read and aren't
covered; their Instruments land in the gap report.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urljoin

import httpx

DOWNLOAD_TIMEOUT_SECONDS = 120


class SourceError(Exception):
    """A listing file couldn't be downloaded, or isn't in the format expected."""


@dataclass(frozen=True)
class Venue:
    suffix: str  # Yahoo's suffix (`SAN.PA`)
    exch_code: str  # OpenFIGI's (Bloomberg's) exchange code


@dataclass(frozen=True)
class Listing:
    symbol: str  # the Yahoo Symbol, e.g. SAN.PA
    isin: str
    ticker: str  # the exchange's own code, which OpenFIGI should give back
    exch_code: str
    source: str


EURONEXT_VENUES = {
    "Paris": Venue("PA", "FP"),
    "Amsterdam": Venue("AS", "NA"),
    "Brussels": Venue("BR", "BB"),
    "Lisbon": Venue("LS", "PL"),
    "Milan": Venue("MI", "IM"),
    "Dublin": Venue("IR", "ID"),
    "Oslo": Venue("OL", "NO"),
}
# OpenFIGI lists Xetra's ETFs only under the German composite (GR), not
# under Xetra's own code (GY); a German ticker is the same on every German
# venue, so GR checks stocks and ETFs alike.
XETRA = Venue("DE", "GR")

# Segments named between "Euronext" and the venue ("Euronext Growth Paris").
_EURONEXT_SEGMENTS = ("Growth ", "Access ", "Expand ")


def euronext_venues(market: str) -> list[Venue]:
    """The venues a Euronext `Market` value names; none for markets that
    aren't a venue's own (Global Equity Market, Trading After Hours, EuroTLX,
    Expert Market)."""
    # "Euronext Amsterdam - Multi-currency Trading" trades on Amsterdam.
    market = market.split(" - ", 1)[0].strip()
    if market == "ETF Plus":
        return [EURONEXT_VENUES["Milan"]]
    if market == "Oslo Børs":
        return [EURONEXT_VENUES["Oslo"]]
    if not market.startswith("Euronext "):
        return []
    rest = market.removeprefix("Euronext ")
    for segment in _EURONEXT_SEGMENTS:
        rest = rest.removeprefix(segment)
    places = [p.strip() for p in rest.split(",")]
    if not all(p in EURONEXT_VENUES for p in places):
        return []
    return [EURONEXT_VENUES[p] for p in places]


def _rows(text: str, columns: tuple[str, ...]) -> list[dict[str, str]]:
    """The rows after the header (the first line holding every one of
    `columns`), as dicts; rows of another width (preamble) are skipped.
    Raises SourceError if there's no such header or no row follows it."""
    lines = list(csv.reader(io.StringIO(text.lstrip("\ufeff")), delimiter=";"))
    start = next((i for i, row in enumerate(lines) if set(columns) <= {c.strip() for c in row}), None)
    if start is None:
        raise SourceError(f"no header with columns {list(columns)}")
    header = [c.strip() for c in lines[start]]
    rows = [dict(zip(header, (c.strip() for c in row))) for row in lines[start + 1 :] if len(row) == len(header)]
    if not rows:
        raise SourceError("no rows")
    return rows


def _listing(ticker: str, isin: str, venue: Venue, source: str) -> Listing | None:
    ticker, isin = ticker.strip().upper(), isin.strip().upper()
    if not ticker or not isin or any(c.isspace() for c in ticker):
        return None
    return Listing(symbol=f"{ticker}.{venue.suffix}", isin=isin, ticker=ticker, exch_code=venue.exch_code, source=source)


def parse_euronext(text: str, source: str) -> list[Listing]:
    """A Euronext download (stocks or ETFs: their columns differ, these three
    are in both)."""
    found = []
    for row in _rows(text, ("ISIN", "Symbol", "Market")):
        for venue in euronext_venues(row["Market"]):
            listing = _listing(row["Symbol"], row["ISIN"], venue, source)
            if listing is not None:
                found.append(listing)
    return found


def parse_xetra(text: str) -> list[Listing]:
    """Xetra's "All tradable instruments" CSV."""
    found = []
    for row in _rows(text, ("ISIN", "Mnemonic")):
        listing = _listing(row["Mnemonic"], row["ISIN"], XETRA, "xetra")
        if listing is not None:
            found.append(listing)
    return found


# --- downloads ----------------------------------------------------------------

EURONEXT_STOCKS_URL = "https://live.euronext.com/en/pd_es/data/stocks/download?mics=dm_all_stock"
# The markets Euronext's ETF list page asks for.
_EURONEXT_ETF_MICS = (
    "ALXA,ALXB,ALXL,ALXP,ATFX,BGEM,ENXB,ENXL,ETFP,ETLX,EXGM,MERK,MIVX,MLXB,MOTX,MTAA,MTAH,MTCH,SEDX,TNLA,"
    "TNLB,VPXB,WOMF,XACD,XAMC,XAMS,XATL,XBRU,XDUB,XESM,XLDN,XLIS,XMLI,XMOT,XMSM,XOAM,XOAS,XOBD,XOSL,XPAR,XPMC"
)
EURONEXT_ETFS_URL = f"https://live.euronext.com/en/product_directory/data/etf-all-markets/download?mics={_EURONEXT_ETF_MICS}"
# The form Euronext's download button posts.
EURONEXT_FORM = {
    "args[initialLetter]": "",
    "args[fe_type]": "csv",
    "args[fe_decimal_separator]": ".",
    "args[fe_date_format]": "d/m/Y",
}
XETRA_PAGE_URL = "https://www.xetra.com/xetra-en/instruments/instruments"

_XETRA_CSV_LINK = re.compile(r'href="([^"]*allTradableInstruments\.csv)"', re.IGNORECASE)


def xetra_csv_url(page: str) -> str:
    match = _XETRA_CSV_LINK.search(page)
    if match is None:
        raise SourceError("no allTradableInstruments.csv link on Xetra's instruments page")
    return urljoin(XETRA_PAGE_URL, match.group(1))


def _text(response: httpx.Response) -> str:
    response.raise_for_status()
    return response.content.decode("utf-8-sig", errors="replace")


def _euronext(url: str, source: str) -> Callable[[httpx.Client], list[Listing]]:
    def fetch(client: httpx.Client) -> list[Listing]:
        return parse_euronext(_text(client.post(url, data=EURONEXT_FORM, timeout=DOWNLOAD_TIMEOUT_SECONDS)), source)

    return fetch


def _xetra(client: httpx.Client) -> list[Listing]:
    page = _text(client.get(XETRA_PAGE_URL, timeout=DOWNLOAD_TIMEOUT_SECONDS, follow_redirects=True))
    csv_url = xetra_csv_url(page)
    return parse_xetra(_text(client.get(csv_url, timeout=DOWNLOAD_TIMEOUT_SECONDS, follow_redirects=True)))


# Each source, how to fetch it, and the suffixes it lists.
SOURCES: dict[str, tuple[Callable[[httpx.Client], list[Listing]], frozenset[str]]] = {
    "euronext_stocks": (_euronext(EURONEXT_STOCKS_URL, "euronext_stocks"),
                        frozenset(v.suffix for v in EURONEXT_VENUES.values())),
    "euronext_etfs": (_euronext(EURONEXT_ETFS_URL, "euronext_etfs"),
                      frozenset(v.suffix for v in EURONEXT_VENUES.values())),
    "xetra": (_xetra, frozenset({XETRA.suffix})),
}

# Every suffix some source lists.
SUFFIXES = frozenset().union(*(suffixes for _, suffixes in SOURCES.values()))


@dataclass
class Fetched:
    listings: list[Listing] = field(default_factory=list)
    # Source → what went wrong.
    errors: dict[str, str] = field(default_factory=dict)
    # Suffixes every source listing them answered: there, a Symbol missing
    # from the files isn't listed.
    covered: frozenset[str] = frozenset()


def fetch(client: httpx.Client) -> Fetched:
    """Download and parse every source. A source that fails is reported in
    `errors`; the others still count."""
    out = Fetched()
    for name, (fetch_source, _) in SOURCES.items():
        try:
            out.listings.extend(fetch_source(client))
        except (httpx.HTTPError, SourceError) as exc:
            out.errors[name] = f"{type(exc).__name__}: {exc}"
    failed = frozenset().union(*(SOURCES[name][1] for name in out.errors))
    out.covered = SUFFIXES - failed
    return out
