"""Quotes: the latest price of an Instrument, fetched live from Yahoo.

Quotes are never stored. Valid results are kept in a process-local cache for
`QUOTE_CACHE_TTL_SECONDS`, so a burst of requests (several Apps, or one App
navigating) only reaches Yahoo once per Symbol per minute. Each uvicorn worker
process has its own cache.

Ported from AsisTrader's `ticker_service.get_batch_prices` / `_fetch_chunk`.
The one change: Tickbase has no Instrument table yet, so currency always comes
from `fast_info`. Those lookups run in parallel and are cached for a day,
since an Instrument's currency practically never changes.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Literal

import pandas as pd
import yfinance as yf

logger = logging.getLogger(__name__)

# yfinance's `yf.download(symbols, threads=True)` is parallel HTTP (one request
# per Symbol, fired concurrently), not one batched call. With 50+ Symbols Yahoo
# rate-limits aggressively, so requests are split into sequential chunks.
QUOTE_CHUNK_SIZE = 30
QUOTE_CACHE_TTL_SECONDS = 60
# Cap how long one chunk may block. These calls run on a request thread, so an
# unbounded one holds that thread until Yahoo answers or the socket dies.
QUOTE_FETCH_TIMEOUT_SECONDS = 20

CURRENCY_CACHE_TTL_SECONDS = 24 * 60 * 60
CURRENCY_LOOKUP_THREADS = 8

ErrorCode = Literal["no_price", "fetch_failed"]


@dataclass(frozen=True)
class Quote:
    price: float
    currency: str | None


@dataclass(frozen=True)
class QuoteError:
    code: ErrorCode


QuoteResult = Quote | QuoteError


class _TTLCache[V]:
    def __init__(self, ttl_seconds: float):
        self._ttl = ttl_seconds
        self._entries: dict[str, tuple[float, V]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> V | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if time.monotonic() >= expires_at:
                del self._entries[key]
                return None
            return value

    def put(self, key: str, value: V) -> None:
        with self._lock:
            self._entries[key] = (time.monotonic() + self._ttl, value)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_quote_cache: _TTLCache[Quote] = _TTLCache(QUOTE_CACHE_TTL_SECONDS)
_currency_cache: _TTLCache[str] = _TTLCache(CURRENCY_CACHE_TTL_SECONDS)


def clear_caches() -> None:
    """Test helper: wipe the in-process caches."""
    _quote_cache.clear()
    _currency_cache.clear()


def normalize_symbols(symbols: list[str]) -> list[str]:
    """Upper-case, strip, drop blanks and duplicates, keep order."""
    seen: dict[str, None] = {}
    for s in symbols:
        s = s.strip().upper()
        if s:
            seen.setdefault(s, None)
    return list(seen)


def _lookup_currency(symbol: str) -> str | None:
    cached = _currency_cache.get(symbol)
    if cached is not None:
        return cached
    try:
        currency = yf.Ticker(symbol).fast_info.get("currency")
    except Exception:
        logger.warning("Currency lookup failed for %s", symbol, exc_info=True)
        return None
    if currency:
        _currency_cache.put(symbol, currency)
    return currency or None


def _lookup_currencies(symbols: list[str]) -> dict[str, str | None]:
    if not symbols:
        return {}
    if len(symbols) == 1:
        return {symbols[0]: _lookup_currency(symbols[0])}
    with ThreadPoolExecutor(max_workers=min(CURRENCY_LOOKUP_THREADS, len(symbols))) as pool:
        return dict(zip(symbols, pool.map(_lookup_currency, symbols)))


def _last_close(df: pd.DataFrame, symbol: str) -> float | None:
    # With group_by="ticker", yfinance returns (symbol, field) MultiIndex
    # columns, even for a single Symbol in 1.6.0. Older versions returned flat
    # OHLCV for one Symbol, so decide by the frame's shape, not the count.
    if isinstance(df.columns, pd.MultiIndex):
        if symbol not in df.columns.get_level_values(0):
            return None
        sub = df[symbol]
    else:
        sub = df
    # yfinance sometimes returns a sub-frame with no "Close" for thinly traded
    # or delisted Symbols: treat it as unpriced rather than throwing.
    if "Close" not in sub.columns:
        return None
    closes = sub["Close"]
    if not isinstance(closes, pd.Series):
        return None
    closes = closes.dropna()
    if closes.empty:
        return None
    return float(closes.iloc[-1])


def _fetch_chunk(symbols: list[str]) -> dict[str, QuoteResult]:
    """Fetch one chunk via yf.download. Returns a result for every Symbol."""
    try:
        df = yf.download(
            tickers=symbols,
            period="1d",
            progress=False,
            group_by="ticker",
            auto_adjust=False,
            threads=True,
            timeout=QUOTE_FETCH_TIMEOUT_SECONDS,
        )
    except Exception:
        logger.exception("yfinance download failed for %s", symbols)
        return {s: QuoteError("fetch_failed") for s in symbols}

    prices: dict[str, float] = {}
    if df is not None and not df.empty:
        for symbol in symbols:
            try:
                price = _last_close(df, symbol)
            except Exception:
                logger.exception("Failed to extract quote for %s", symbol)
                price = None
            if price is not None:
                prices[symbol] = price

    currencies = _lookup_currencies(list(prices))
    return {
        s: Quote(price=prices[s], currency=currencies.get(s)) if s in prices else QuoteError("no_price")
        for s in symbols
    }


def get_quotes(symbols: list[str]) -> dict[str, QuoteResult]:
    """Latest Quote for each Symbol, keyed by normalized Symbol.

    Every requested Symbol appears in the result, either as a Quote or as a
    QuoteError. Only Quotes are cached: an error may be a transient Yahoo
    failure and should be retried on the next call.
    """
    wanted = normalize_symbols(symbols)
    results: dict[str, QuoteResult] = {}
    to_fetch: list[str] = []
    for symbol in wanted:
        cached = _quote_cache.get(symbol)
        if cached is not None:
            results[symbol] = cached
        else:
            to_fetch.append(symbol)

    for start in range(0, len(to_fetch), QUOTE_CHUNK_SIZE):
        for symbol, result in _fetch_chunk(to_fetch[start : start + QUOTE_CHUNK_SIZE]).items():
            results[symbol] = result
            if isinstance(result, Quote):
                _quote_cache.put(symbol, result)

    return {s: results[s] for s in wanted}
