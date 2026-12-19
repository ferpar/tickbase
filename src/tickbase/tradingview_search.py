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

from tickbase import tradingview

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
                isin=_strip(hit.get("isin")),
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
    "etf": {"etf", "fund"},  # TradingView types most ETFs as "fund"
    "mutualfund": {"fund"},
}


def _type_matches(tv_type: str | None, tickbase_type: str | None) -> bool:
    if not tv_type or not tickbase_type:
        return False
    return tv_type in _TICKBASE_TO_TV_TYPE.get(tickbase_type, set())


def _base(symbol: str) -> str:
    """The ticker to search for: the Symbol without its Yahoo suffix, and
    without the leading zeros of a venue whose tickers drop them."""
    base, dot, suffix = symbol.rpartition(".")
    if not dot:
        return symbol
    if tradingview.SUFFIX_PREFIXES.get(suffix) in tradingview.UNPADDED_PREFIXES:
        return base.lstrip("0") or base
    return base


def _ticker_key(ticker: str) -> str:
    """A ticker with its share-class separator and padding dropped, so
    Yahoo's `INVE-B`, `BA` and `0857` equal TradingView's `INVE_B`, `BA.` and
    `857`."""
    return re.sub(r"[^A-Z0-9]", "", ticker.upper()).lstrip("0")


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
    source), the search is retried open. The search matches by prefix, so
    hits whose ticker is the Symbol's own win over the rest. A confident match
    needs a unique surviving hit after country filtering; currency, type and
    the hint only break ties.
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
    # The search matches by prefix ("AMD" also finds AMDL and AMDD on the same
    # venue), so when some hits are the ticker itself, only those count.
    exact = [h for h in cands if _ticker_key(h.symbol) == _ticker_key(text)]
    if exact:
        cands = exact

    want_cur = _norm_currency(currency)
    want_type = instrument_type

    def score(h: TVHit) -> tuple[int, int, int]:
        # Highest first: currency, then the exchange hint, then the type.
        return (
            1 if (want_cur and _norm_currency(h.currency) == want_cur) else 0,
            1 if (exchange_hint and h.source_id == exchange_hint) else 0,
            1 if _type_matches(h.type, want_type) else 0,
        )

    best = max(cands, key=score)
    top = [h for h in cands if score(h) == score(best)]
    if len(top) > 1:
        # Ambiguous: don't guess. Leave the stored (derived/official) value.
        return None
    hit = best
    # Require at least the currency or the hint to agree: a country-only
    # match on a generic ticker (e.g. "SAN" across many venues) is too weak.
    if score(hit)[0] == 0 and score(hit)[1] == 0:
        return None
    tv_code = f"{hit.source_id}:{hit.symbol}"
    return tv_code, hit.isin