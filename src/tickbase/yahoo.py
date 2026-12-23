"""The provider: Instrument facts, Daily Bar history, Quote prices and search
from Yahoo, via yfinance. Everything in Tickbase reaches Yahoo through here;
tests stub `yf` with the `yahoo` fixture.

Ported from AsisTrader (`ticker_service.validate_ticker_with_yfinance` and
`instrument_metadata`, `market_data_service.fetch_from_yfinance`,
`yahoo_search_service`) as separate copies (ADR 0005).

Failures are explicit: a call that fails raises `ProviderError`, so a job
retries it instead of mistaking a failed fetch for "no bars", which would
mark history as loaded when it isn't. Yahoo throttling Tickbase raises
`RateLimited`, a `ProviderError` told apart from the rest (`is_rate_limited`)
so that syncs back off instead of retrying (`tickbase.throttle`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta

import pandas as pd
import yfinance as yf
from yfinance.exceptions import YFPricesMissingError, YFRateLimitError, YFTzMissingError

from tickbase import finished_bars

logger = logging.getLogger(__name__)

HISTORY_TIMEOUT_SECONDS = 30
QUOTE_TIMEOUT_SECONDS = 20
# Yahoo filters nothing by type, so ask for more than we return and filter.
SEARCH_FETCH_COUNT = 25

# yfinance quoteType → Tickbase's instrument type; other quoteTypes are
# lower-cased (INDEX → index, MUTUALFUND → mutualfund, CURRENCY → currency).
_QUOTE_TYPES = {"EQUITY": "stock", "ETF": "etf"}


class ProviderError(Exception):
    """A call to the provider failed. Retrying later may help."""


class RateLimited(ProviderError):
    """Yahoo is throttling Tickbase ("Too Many Requests"). Says nothing about
    the Symbol: every call fails alike until Yahoo lets up, so the answer is
    to wait (`tickbase.throttle`), not to retry at once."""


def is_rate_limited(exc: BaseException) -> bool:
    """Whether a failed yfinance call was Yahoo throttling us: yfinance's
    `YFRateLimitError` (a 429, from history, `.info` and the crumb fetch), a
    history answer carrying Yahoo's status code 429, or an HTTP error whose
    response is a 429."""
    if isinstance(exc, YFRateLimitError):
        return True
    if isinstance(exc, YFPricesMissingError) and "status_code = 429" in (exc.debug_info or ""):
        return True
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", None) == 429


def _failure(message: str, exc: Exception) -> ProviderError:
    """The error to raise for a failed call: `RateLimited` when Yahoo is
    throttling, else `ProviderError`."""
    if is_rate_limited(exc):
        return RateLimited(f"{message}: rate limited by Yahoo ({exc})")
    return ProviderError(f"{message}: {exc}")


@dataclass(frozen=True)
class InstrumentFacts:
    symbol: str
    name: str | None
    currency: str | None
    instrument_type: str | None
    listing_country: str | None
    price_hint: int | None
    # Yahoo's exchange code (NMS, NYQ, PCX, MCE, ...): what the TradingView
    # Code of a US listing is derived from (`tickbase.tradingview`).
    exchange: str | None
    # Yahoo's long business summary; usually empty for indices.
    description: str | None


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
class Split:
    """A Split: `ratio` new shares per old share (2 for 2-for-1, 0.1 for a
    1-for-10 reverse split), effective from `date`."""

    date: date
    ratio: float


@dataclass(frozen=True)
class History:
    """What one history fetch brings: the Daily Bars and the corporate
    actions dated in the range (finished sessions only)."""

    bars: list[DailyBar]
    splits: list[Split]
    # Dates with a dividend. Only their presence matters (restatement).
    dividends: list[date]


EMPTY_HISTORY = History(bars=[], splits=[], dividends=[])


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


# Yahoo market prefixes that aren't the venue's ISO country code: `dr_market`
# is Germany's regional exchanges (Frankfurt, Munich, Stuttgart...) and
# `sr_market` is Saudi Arabia (Tadawul).
_MARKET_COUNTRIES = {"dr": "DE", "sr": "SA"}


def listing_country(market: str | None) -> str | None:
    """The listing venue's country from yfinance's `info["market"]`
    ("es_market" → "ES"). `info["country"]` is the company's domicile (ASML
    on Nasdaq says Netherlands) and must not be used."""
    prefix, _, suffix = (market or "").partition("_")
    if suffix == "market" and len(prefix) == 2 and prefix.isalpha():
        return _MARKET_COUNTRIES.get(prefix, prefix.upper())
    return None


def fetch_facts(symbol: str) -> InstrumentFacts | None:
    """An Instrument's facts, or None when Yahoo doesn't know the Symbol."""
    try:
        info = yf.Ticker(symbol).info
    except Exception as exc:
        raise _failure(f"facts lookup failed for {symbol}", exc) from exc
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
        exchange=_text(info.get("exchange")),
        description=_text(info.get("longBusinessSummary")),
    )


def _text(value: object) -> str | None:
    """A non-blank string from `.info`, stripped, else None."""
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def _float(value: object) -> float | None:
    if value is None or pd.isna(value):
        return None
    return float(value)


def _int(value: object) -> int | None:
    if value is None or pd.isna(value):
        return None
    return int(value)


def _day(idx) -> date:
    # Yahoo dates daily bars at midnight exchange time; the local date is the
    # session's date.
    return idx.date() if hasattr(idx, "date") else idx


def _actions(df: pd.DataFrame, column: str) -> list[tuple[date, float]]:
    """The non-zero values of an action column ("Stock Splits", "Dividends"),
    which holds the action on its date and 0 elsewhere. A frame without the
    column has none."""
    if column not in df.columns:
        return []
    out = []
    for idx, value in df[column].items():
        if value is None or pd.isna(value) or float(value) <= 0:
            continue
        out.append((_day(idx), float(value)))
    return out


def history_from_frame(df: pd.DataFrame, end: date) -> History:
    """Daily Bars, Splits and dividends from a yfinance history frame,
    finished sessions only.

    Rows dated after `end` are dropped (Yahoo may include the live bar).
    Actions are read before dropping the rows without any price: Yahoo puts
    an action dated on a non-trading day on a row of its own.
    """
    if df is None or df.empty:
        return EMPTY_HISTORY
    df = finished_bars.drop_unfinished(df, end)
    splits = [Split(date=d, ratio=r) for d, r in _actions(df, "Stock Splits")]
    dividends = [d for d, _ in _actions(df, "Dividends")]
    prices = [c for c in ("Open", "High", "Low", "Close") if c in df.columns]
    df = df.dropna(how="all", subset=prices or None)
    bars = []
    for idx, row in df.iterrows():
        bars.append(
            DailyBar(
                date=_day(idx),
                open=_float(row.get("Open")),
                high=_float(row.get("High")),
                low=_float(row.get("Low")),
                close=_float(row.get("Close")),
                adj_close=_float(row.get("Adj Close")),
                volume=_int(row.get("Volume")),
            )
        )
    return History(bars=bars, splits=splits, dividends=dividends)


def fetch_history(symbol: str, start: date, end: date) -> History:
    """Daily Bars, Splits and dividends dated `start`..`end` (inclusive),
    finished sessions only.

    `end` is capped at the last finished day; a range entirely after it
    returns an empty History without asking Yahoo. Empty means Yahoo
    answered and has nothing in the range (before a listing, holidays). A
    failed call raises ProviderError.

    `auto_adjust=False`: Close is the raw close (split-adjusted, not
    dividend-adjusted) and Adj Close the split- and dividend-adjusted one
    (ADR 0002). Splits and dividends come along in the same fetch
    (`actions=True`): Splits are stored, and either can trigger a
    restatement (`tickbase.sync`).
    """
    end = min(end, finished_bars.last_finished_day())
    if start > end:
        return EMPTY_HISTORY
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
            raise _failure(f"history fetch failed for {symbol}", exc) from exc
        return EMPTY_HISTORY
    except Exception as exc:
        raise _failure(f"history fetch failed for {symbol}", exc) from exc
    return history_from_frame(df, end)


def fetch_last_price(symbol: str) -> float | None:
    """A Symbol's latest price: the close of its latest session, which is the
    latest trade while the session is open (`history(period="1d")`, raw like
    Daily Bars' close). None when Yahoo answered without a price (unknown,
    delisted or not traded yet). A failed call raises ProviderError
    (`RateLimited` when Yahoo is throttling).

    One call per Symbol, as `yf.download` makes, but with `raise_errors` so a
    throttle is told apart from "no price" (`yf.download` logs both alike).
    """
    try:
        df = yf.Ticker(symbol).history(
            period="1d",
            interval="1d",
            auto_adjust=False,
            timeout=QUOTE_TIMEOUT_SECONDS,
            raise_errors=True,
        )
    except YFPricesMissingError as exc:
        if "status_code" in (exc.debug_info or ""):
            raise _failure(f"quote fetch failed for {symbol}", exc) from exc
        return None
    except YFTzMissingError:
        # Yahoo doesn't know the Symbol.
        return None
    except Exception as exc:
        raise _failure(f"quote fetch failed for {symbol}", exc) from exc
    if df is None or "Close" not in df.columns:
        return None
    closes = df["Close"].dropna()
    if closes.empty:
        return None
    return float(closes.iloc[-1])


def fetch_currency(symbol: str) -> str | None:
    """The currency Yahoo prices a Symbol in (`fast_info`), or None if the
    lookup fails. For Quotes of Symbols with no stored facts."""
    try:
        currency = yf.Ticker(symbol).fast_info.get("currency")
    except Exception:
        logger.warning("Currency lookup failed for %s", symbol, exc_info=True)
        return None
    return currency or None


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
        raise _failure(f"search failed for {query!r}", exc) from exc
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
