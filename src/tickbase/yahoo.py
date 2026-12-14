"""The provider: Instrument facts, Daily Bar history and search from Yahoo,
via yfinance. Everything else in Tickbase reaches Yahoo through here (Quotes
excepted, see `quotes.py`); tests stub `yf` with the `yahoo` fixture.

Ported from AsisTrader (`ticker_service.validate_ticker_with_yfinance` and
`instrument_metadata`, `market_data_service.fetch_from_yfinance`,
`yahoo_search_service`) as separate copies (ADR 0005).

Failures are explicit: a call that fails raises `ProviderError`, so a job
retries it instead of mistaking a failed fetch for "no bars", which would
mark history as loaded when it isn't.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta

import pandas as pd
import yfinance as yf
from yfinance.exceptions import YFPricesMissingError

from tickbase import finished_bars

logger = logging.getLogger(__name__)

HISTORY_TIMEOUT_SECONDS = 30
# Yahoo filters nothing by type, so ask for more than we return and filter.
SEARCH_FETCH_COUNT = 25

# yfinance quoteType → Tickbase's instrument type; other quoteTypes are
# lower-cased (INDEX → index, MUTUALFUND → mutualfund, CURRENCY → currency).
_QUOTE_TYPES = {"EQUITY": "stock", "ETF": "etf"}


class ProviderError(Exception):
    """A call to the provider failed. Retrying later may help."""


@dataclass(frozen=True)
class InstrumentFacts:
    symbol: str
    name: str | None
    currency: str | None
    instrument_type: str | None
    listing_country: str | None
    price_hint: int | None


@dataclass(frozen=True)
class DailyBar:
    date: date
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    adj_close: float | None
    volume: int | None


@dataclass(frozen=True)
class SearchResult:
    symbol: str
    name: str | None
    exchange: str | None
    instrument_type: str | None


def instrument_type(quote_type: str | None) -> str | None:
    if not quote_type:
        return None
    return _QUOTE_TYPES.get(quote_type.upper(), quote_type.lower())


def listing_country(market: str | None) -> str | None:
    """The listing venue's country from yfinance's `info["market"]`
    ("es_market" → "ES"). `info["country"]` is the company's domicile (ASML
    on Nasdaq says Netherlands) and must not be used."""
    prefix, _, suffix = (market or "").partition("_")
    if suffix == "market" and len(prefix) == 2 and prefix.isalpha():
        return prefix.upper()
    return None


def fetch_facts(symbol: str) -> InstrumentFacts | None:
    """An Instrument's facts, or None when Yahoo doesn't know the Symbol."""
    try:
        info = yf.Ticker(symbol).info
    except Exception as exc:
        raise ProviderError(f"facts lookup failed for {symbol}: {exc}") from exc
    # yfinance answers an unknown Symbol with a near-empty dict.
    if not info or info.get("quoteType") is None:
        return None
    price_hint = info.get("priceHint")
    return InstrumentFacts(
        symbol=symbol,
        name=info.get("shortName") or info.get("longName"),
        currency=info.get("currency") or None,
        instrument_type=instrument_type(info.get("quoteType")),
        listing_country=listing_country(info.get("market")),
        price_hint=int(price_hint) if price_hint is not None else None,
    )


def _float(value: object) -> float | None:
    if value is None or pd.isna(value):
        return None
    return float(value)


def _int(value: object) -> int | None:
    if value is None or pd.isna(value):
        return None
    return int(value)


def bars_from_frame(df: pd.DataFrame, end: date) -> list[DailyBar]:
    """Daily Bars from a yfinance history frame, finished sessions only.

    Rows dated after `end` are dropped (Yahoo may include the live bar), as
    are rows without any price (action-only rows on non-trading days).
    """
    if df is None or df.empty:
        return []
    df = finished_bars.drop_unfinished(df, end)
    prices = [c for c in ("Open", "High", "Low", "Close") if c in df.columns]
    df = df.dropna(how="all", subset=prices or None)
    bars = []
    for idx, row in df.iterrows():
        bars.append(
            DailyBar(
                # Yahoo dates daily bars at midnight exchange time; the local
                # date is the session's date.
                date=idx.date() if hasattr(idx, "date") else idx,
                open=_float(row.get("Open")),
                high=_float(row.get("High")),
                low=_float(row.get("Low")),
                close=_float(row.get("Close")),
                adj_close=_float(row.get("Adj Close")),
                volume=_int(row.get("Volume")),
            )
        )
    return bars


def fetch_daily_bars(symbol: str, start: date, end: date) -> list[DailyBar]:
    """Daily Bars dated `start`..`end` (inclusive), finished sessions only.

    `end` is capped at the last finished day; a range entirely after it
    returns [] without asking Yahoo. An empty list means Yahoo answered and
    has no bars in the range (before a listing, holidays). A failed call
    raises ProviderError.

    `auto_adjust=False`: Close is the raw close (split-adjusted, not
    dividend-adjusted) and Adj Close the split- and dividend-adjusted one
    (ADR 0002). Dividends and Stock Splits come along (`actions=True`) for
    restatement (tickbase#3/#4), which reads them from the same fetch.
    """
    end = min(end, finished_bars.last_finished_day())
    if start > end:
        return []
    try:
        df = yf.Ticker(symbol).history(
            start=start.isoformat(),
            # yfinance's end is exclusive.
            end=(end + timedelta(days=1)).isoformat(),
            interval="1d",
            auto_adjust=False,
            actions=True,
            timeout=HISTORY_TIMEOUT_SECONDS,
            # Without it yfinance logs failures and returns an empty frame,
            # which would read as "no bars".
            raise_errors=True,
        )
    except YFPricesMissingError as exc:
        # Yahoo answered with no prices for the range. Its HTTP-error answers
        # come through the same exception, carrying the status code: those
        # are failures, not an empty range.
        if "status_code" in (exc.debug_info or ""):
            raise ProviderError(f"history fetch failed for {symbol}: {exc}") from exc
        return []
    except Exception as exc:
        raise ProviderError(f"history fetch failed for {symbol}: {exc}") from exc
    return bars_from_frame(df, end)


def search(query: str, types: set[str] | None = None, limit: int = 10) -> list[SearchResult]:
    """Yahoo's symbol search, optionally restricted to instrument types."""
    query = query.strip()
    if not query:
        return []
    try:
        found = yf.Search(
            query,
            max_results=SEARCH_FETCH_COUNT,
            news_count=0,
            lists_count=0,
            include_cb=False,
            recommended=0,
            raise_errors=True,
        ).quotes
    except Exception as exc:
        raise ProviderError(f"search failed for {query!r}: {exc}") from exc
    results = []
    for quote in found:
        kind = instrument_type(quote.get("quoteType"))
        if types and kind not in types:
            continue
        results.append(
            SearchResult(
                symbol=quote["symbol"],
                name=quote.get("shortname") or quote.get("longname"),
                exchange=quote.get("exchange"),
                instrument_type=kind,
            )
        )
    return results[:limit]
