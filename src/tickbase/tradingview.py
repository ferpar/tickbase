"""An Instrument's TradingView Code (`EXCHANGE:SYMBOL`, e.g. `BME:SAN`),
derived from its Symbol and the exchange code Yahoo reports (tickbase#16).

Tickbase never asks TradingView: its terms forbid automated queries (ADR
0002). The code is worked out from these tables instead, and whatever they
don't cover stays empty, for an operator Override to fill
(`python -m tickbase.facts override`):

- a Yahoo suffix maps to a TradingView prefix (`SAN.MC` → `BME:SAN`);
- a US listing has no suffix, so its prefix comes from the exchange code
  (`AAPL` on `NMS` → `NASDAQ:AAPL`);
- Yahoo writes share classes with a hyphen; TradingView uses a dot or an
  underscore depending on the venue (`BRK-B` → `NYSE:BRK.B`, `VOLV-B.ST` →
  `OMXSTO:VOLV_B`). A share class on a venue not listed here stays empty;
- indices come from a hand-kept table.
"""

from __future__ import annotations

# Yahoo suffix (after the last dot) → TradingView prefix.
SUFFIX_PREFIXES = {
    "MC": "BME",
    "DE": "XETR",
    "F": "FWB",
    "AS": "EURONEXT",
    "PA": "EURONEXT",
    "BR": "EURONEXT",
    "LS": "EURONEXT",
    "IR": "EURONEXT",  # Euronext Dublin
    "MI": "MIL",
    "L": "LSE",
    "SW": "SIX",
    "VI": "VIE",
    "OL": "OSL",
    "ST": "OMXSTO",
    "CO": "OMXCOP",
    "HE": "OMXHEX",
    "WA": "GPW",
    "MU": "MUN",
    "SG": "SWB",  # Stuttgart
    "DU": "DUS",
    "HM": "HAM",
    "TO": "TSX",
    "V": "TSXV",
    "CN": "CSE",  # Canadian Securities Exchange
    "MX": "BMV",
    "NS": "NSE",
    "BO": "BSE",
    "T": "TSE",
    "KS": "KRX",
    "JK": "IDX",
    "HK": "HKEX",
    "SS": "SSE",
    "SZ": "SZSE",
    "SR": "TADAWUL",
}

# TradingView prefixes whose tickers drop the leading zeros Yahoo keeps
# (`0857.HK` → `HKEX:857`).
UNPADDED_PREFIXES = {"HKEX"}

# Yahoo exchange code of a US listing (no suffix) → TradingView prefix.
US_EXCHANGE_PREFIXES = {
    "NMS": "NASDAQ",
    "NGM": "NASDAQ",
    "NCM": "NASDAQ",
    "NYQ": "NYSE",
    "PCX": "AMEX",
    "ASE": "AMEX",
    "BTS": "CBOE",
}

# TradingView prefix → what replaces Yahoo's share-class hyphen there.
SHARE_CLASS_SEPARATORS = {
    "NASDAQ": ".",
    "NYSE": ".",
    "AMEX": ".",
    "CBOE": ".",
    "LSE": ".",
    "OMXSTO": "_",
}

# Index Symbol → TradingView Code, kept by hand.
INDEX_CODES = {
    "^IBEX": "BME:IBC",
    "^GSPC": "SP:SPX",
    "^STOXX50E": "STOXX:SX5E",
    "^GDAXI": "XETR:DAX",
    "^FCHI": "EURONEXT:PX1",
    "^AEX": "EURONEXT:AEX",
    "^FTSE": "FTSE:UKX",
    "^NDX": "NASDAQ:NDX",
    "^IXIC": "NASDAQ:IXIC",
    "^DJI": "DJ:DJI",
    "^N225": "TVC:NI225",
}


def tradingview_prefix(symbol: str, exchange: str | None) -> str | None:
    """The TradingView exchange prefix (source id) for `symbol` (upper-cased,
    as Tickbase stores it): the part before the `:` in its TradingView Code, or
    None when the tables don't cover it. Used as the `exchange` hint that
    narrows a TradingView symbol search to the right venue."""
    if symbol.startswith("^"):
        code = INDEX_CODES.get(symbol)
        return code.split(":", 1)[0] if code else None
    if "=" in symbol:  # currency pairs (`EURUSD=X`), futures (`ES=F`)
        return None
    base, dot, suffix = symbol.rpartition(".")
    if dot:
        return SUFFIX_PREFIXES.get(suffix)
    return US_EXCHANGE_PREFIXES.get(exchange or "")


def tradingview_code(symbol: str, exchange: str | None) -> str | None:
    """The TradingView Code derived for `symbol` (upper-cased, as Tickbase
    stores it), or None when the tables don't cover it."""
    prefix = tradingview_prefix(symbol, exchange)
    if symbol.startswith("^"):
        return INDEX_CODES.get(symbol)
    if "=" in symbol:  # currency pairs (`EURUSD=X`), futures (`ES=F`)
        return None
    base, dot, suffix = symbol.rpartition(".")
    if not dot:
        base = symbol
    if prefix is None or not base:
        return None
    if prefix in UNPADDED_PREFIXES:
        base = base.lstrip("0") or base
    if "-" in base:
        separator = SHARE_CLASS_SEPARATORS.get(prefix)
        if separator is None:
            return None
        base = base.replace("-", separator)
    return f"{prefix}:{base}"
