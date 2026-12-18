"""TradingView's symbol search as the source of an Instrument's TradingView
Code and ISIN (tickbase#24, ADR 0002 as amended).

ADR 0002 first had Tickbase never contact TradingView (its terms, §12a,
forbid automated queries) and derive the TradingView Code from tables, with
ISINs from the official listing files and FIRDS. The operator reversed that:
TradingView's symbol search returns both identifiers, for every venue, more
accurately than derivation can. It is the same answer a browser would give,
so the operator carries the terms question; this module is the machinery.

The endpoint is `GET https://symbol-search.tradingview.com/symbol_search/v3/`,
the one TradingView's own search box calls. It refuses a request without a
browser-shaped `Origin` (403); `symbol` carries `<em>` highlight tags the
caller must strip. Each hit carries, among other fields, the `source_id`
(TradingView's exchange id, e.g. `BME`, `NASDAQ`, `EURONEXT`), `country`,
`currency_code`, `type` and, when the venue publishes it, `isin`.

`resolve` searches the base ticker (the Symbol without its Yahoo suffix) and
picks the one hit that is the Instrument's listing: same `listing_country`,
preferring a `currency_code` match (with a GBp/GBX alias, since Yahoo writes
pence as `GBp` and TradingView as `GBX`) and the exchange hint derived from the
Symbol (`tickbase.tradingview.tradingview_prefix`). A confident, unique match
returns `(EXCHANGE:SYMBOL, ISIN)`; an ambiguous or empty result returns None,
leaving whatever is stored (the derived code, an official ISIN) untouched. A
failed call raises `ProviderError`, so a job retries it instead of mistaking a
failure for "not listed".
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import httpx

SEARCH_URL = "https://symbol-search.tradingview.com/symbol_search/v3/"
TIMEOUT_SECONDS = 15
# TradingView rejects a caller without these (Origin is mandatory, else 403).
_HEADERS = {
    "Origin": "https://www.tradingview.com",
    "Referer": "https://www.tradingview.com/",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


class ProviderError(Exception):
    """A call to TradingView failed. Retrying later may help."""


@dataclass(frozen=True)
class TVHit:
    # The ticker without the exchange prefix, e.g. "SAN" (highlights stripped).
    symbol: str
    # TradingView's exchange id, e.g. "BME", "NASDAQ", "EURONEXT".
    source_id: str
    country: str | None
    currency: str | None
    type: str | None
    isin: str | None


_EM = re.compile(r"<[^>]+>")


def _strip(text: str | None) -> str | None:
    if text is None:
        return None
    return _EM.sub("", text).strip() or None


def client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """An httpx client carrying the headers TradingView requires.

    Tests pass a `httpx.MockTransport` so the call never reaches the network.
    """
    return httpx.Client(headers=_HEADERS, timeout=TIMEOUT_SECONDS, transport=transport)


def search(client: httpx.Client, text: str, exchange: str | None = None) -> list[TVHit]:
    """TradingView's symbol search for `text`, optionally narrowed to one
    `exchange` (a source id). Raises `ProviderError` on a non-2xx answer."""
    params = {"text": text, "hl": "1", "lang": "en", "domain": "production"}
    if exchange:
        params["exchange"] = exchange
    try:
        response = client.get(SEARCH_URL, params=params)
    except httpx.HTTPError as exc:
        raise ProviderError(f"tradingview search failed for {text!r}: {exc}") from exc
    if response.status_code != 200:
        raise ProviderError(f"tradingview search for {text!r}: HTTP {response.status_code}")
    try:
        body = response.json()
    except ValueError as exc:
        raise ProviderError(f"tradingview search for {text!r}: bad json: {exc}") from exc
    out: list[TVHit] = []
    for hit in body.get("symbols") or []:
        symbol = _strip(hit.get("symbol"))
        source_id = (hit.get("source_id") or hit.get("exchange") or "").strip() or None
        if not symbol or not source_id:
            continue
        out.append(
            TVHit(
                symbol=symbol,
                source_id=source_id,
                country=(hit.get("country") or "").strip() or None,
                currency=(hit.get("currency_code") or "").strip() or None,
                type=(hit.get("type") or "").strip().lower() or None,
                isin=(hit.get("isin") or "").strip() or None,
            )
        )
    return out


# Yahoo's pence is `GBp`; TradingView's is `GBX`. A pound listing is `GBP` on
# both. Treat them as one for the currency tie-break.
def _norm_currency(code: str | None) -> str | None:
    if not code:
        return None
    code = code.upper()
    return "GBX" if code in ("GBPENCE", "GBp".upper(), "GBX") else code


# Tickbase's instrument_type → the TradingView `type` strings it matches.
_TICKBASE_TO_TV_TYPE = {
    "stock": {"stock", "dr"},
    "etf": {"etf"},
    "mutualfund": {"fund"},
}


# Primary TradingView source_ids per country, most-preferred first. A listing
# often appears under several venues (a US stock under NASDAQ, BOATS, PYTH,
# BMV…); without the Yahoo exchange code to hint at the right one, the primary
# venue is the one a person would pick. Lower index = higher preference.
_PRIMARY_VENUES: dict[str, list[str]] = {
    "US": ["NASDAQ", "NYSE", "AMEX", "CBOE", "IEX", "ARCA"],
    "CA": ["TSX", "TSXV", "CSE", "NEO"],
    "GB": ["LSE", "LSEAIM", "AQUIS"],
    "DE": ["XETR", "GER", "EOTX"],
    "FR": ["EURONEXT", "EPA"],
    "NL": ["EURONEXT", "ENA"],
    "ES": ["BME", "BMEG"],
    "CH": ["SIX", "SWB"],
    "JP": ["TSE", "TSEJ", "OJK"],
    "AU": ["ASX"],
    "HK": ["HKEX", "HKG"],
    "KR": ["KRX", "KOREA"],
}

# Venues that are never the primary listing: derivatives, DR wrappers, synthetic
# feeds, or aggregates. De-prefer them even on a tie, so a real listing wins.
_SECONDARY_VENUES = frozenset(
    {"PYTH", "BOATS", "GREY", "OTC", "BMV", "TVC", "MONEY", "FOREX", "CRYPTO"}
)


def _venue_rank(country: str | None, source_id: str) -> int:
    """Lower is preferred. A listed venue for `country` beats an unlisted one;
    a primary venue for that country beats a secondary one; anything not known
    sits in the middle."""
    if source_id in _SECONDARY_VENUES:
        return 3
    primaries = _PRIMARY_VENUES.get(country or "")
    if primaries:
        if source_id in primaries:
            return primaries.index(source_id)
        if country in _PRIMARY_VENUES:
            return 2  # an unrecognised venue in a known country, not primary
    return 2


def _type_matches(tv_type: str | None, tickbase_type: str | None) -> bool:
    if not tv_type or not tickbase_type:
        return False
    return tv_type in _TICKBASE_TO_TV_TYPE.get(tickbase_type, set())


def _base(symbol: str) -> str:
    """The ticker to search for: the Symbol without its Yahoo suffix."""
    base, dot, _ = symbol.rpartition(".")
    return base if dot else symbol


def resolve(
    client: httpx.Client,
    symbol: str,
    listing_country: str | None,
    currency: str | None,
    instrument_type: str | None,
    exchange_hint: str | None,
) -> tuple[str, str | None] | None:
    """The TradingView Code and ISIN for `symbol` (the Instrument's, as
    stored), or None when TradingView has no confident match.

    `exchange_hint` is `tradingview_prefix(symbol, exchange)`; passing it as
    the search's `exchange` narrows to the right venue. When that narrows to
    nothing useful (a wrong hint, or a venue TradingView lists under another
    source), the search is retried open. A confident match needs a unique
    surviving hit after country filtering; currency, type and the hint only
    break ties.
    """
    text = _base(symbol)
    if not text:
        return None

    def candidates(hits: list[TVHit]) -> list[TVHit]:
        return [h for h in hits if listing_country is None or h.country == listing_country]

    hits = search(client, text, exchange=exchange_hint)
    cands = candidates(hits)
    if not cands and exchange_hint:
        # The hint may be wrong (an ADR's home venue) or too narrow. Try the
        # open search before giving up.
        cands = candidates(search(client, text))
    if not cands:
        return None

    want_cur = _norm_currency(currency)
    want_type = instrument_type

    def score(h: TVHit) -> tuple[int, int, int, int]:
        # Highest first: currency, then the exchange hint, then the type, then
        # venue preference (the tiebreaker for same-country/same-currency hits
        # when the Yahoo exchange code is missing).
        return (
            1 if (want_cur and _norm_currency(h.currency) == want_cur) else 0,
            1 if (exchange_hint and h.source_id == exchange_hint) else 0,
            1 if _type_matches(h.type, want_type) else 0,
            -_venue_rank(h.country, h.source_id),
        )

    best = max(cands, key=score)
    top = [h for h in cands if score(h) == score(best)]
    if len(top) > 1:
        # Still ambiguous after the venue tiebreaker: don't guess. Leave the
        # stored (derived/official) value.
        return None
    hit = best
    # Require at least the currency or the hint to agree: a country-only
    # match on a generic ticker (e.g. "SAN" across many venues) is too weak.
    if score(hit)[0] == 0 and score(hit)[1] == 0:
        return None
    tv_code = f"{hit.source_id}:{hit.symbol}"
    return tv_code, hit.isin