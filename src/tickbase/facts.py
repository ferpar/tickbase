"""Operator commands for Instrument facts (tickbase#16).

    python -m tickbase.facts override SYMBOL [--isin ISIN] [--tv CODE] [--description TEXT]
    python -m tickbase.facts clear SYMBOL [--isin] [--tv] [--description]
    python -m tickbase.facts refresh [SYMBOL ...] [--pause SECONDS]

- `override` sets an Instrument's Overrides: each wins over the derived or
  fetched value in `GET /v1/instruments` and survives refreshes. A Symbol not
  stored yet is looked up first; one Yahoo doesn't know is refused.
- `clear` removes the named Overrides (all three without a flag), so the
  derived or fetched value is served again.
- `refresh` looks the facts of every stored Instrument (or of the given
  Symbols) up again, one at a time, pausing between lookups: the backfill
  that brings Instruments stored before a new fact appeared up to date. A
  failed lookup keeps what is stored. Exits 1 if any lookup failed.

Never contacts TradingView (ADR 0002).
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from collections.abc import Sequence

from tickbase import db, instruments
from tickbase.instruments import OVERRIDE_FIELDS, FactsError, Instrument, OverrideField
from tickbase.symbols import normalize_symbols

DEFAULT_PAUSE_SECONDS = 0.5


def _isin(value: str) -> str:
    value = value.strip().upper()
    if not instruments.is_isin(value):
        raise argparse.ArgumentTypeError(f"not an ISIN (or its check digit is wrong): {value!r}")
    return value


def _tradingview_code(value: str) -> str:
    value = value.strip()
    if not instruments.is_tradingview_code(value):
        raise argparse.ArgumentTypeError(f"not a TradingView Code (EXCHANGE:SYMBOL, upper-case prefix): {value!r}")
    return value


def _description(value: str) -> str:
    value = value.strip()
    if not value:
        raise argparse.ArgumentTypeError("empty description (use `clear --description` to remove one)")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m tickbase.facts", description="Instrument facts: Overrides and refresh.")
    sub = parser.add_subparsers(dest="command", required=True)

    override = sub.add_parser("override", help="Set Overrides for one Instrument")
    override.add_argument("symbol")
    override.add_argument("--isin", type=_isin)
    override.add_argument("--tv", "--tradingview-code", dest="tradingview_code", type=_tradingview_code)
    override.add_argument("--description", type=_description)

    clear = sub.add_parser("clear", help="Remove Overrides for one Instrument (all without a flag)")
    clear.add_argument("symbol")
    clear.add_argument("--isin", action="store_true")
    clear.add_argument("--tv", "--tradingview-code", dest="tradingview_code", action="store_true")
    clear.add_argument("--description", action="store_true")

    refresh = sub.add_parser("refresh", help="Look facts up again (every stored Instrument without Symbols)")
    refresh.add_argument("symbols", nargs="*")
    refresh.add_argument(
        "--pause", type=float, default=DEFAULT_PAUSE_SECONDS, help="Seconds between lookups (default %(default)s)"
    )
    return parser


def _symbol(value: str) -> str:
    symbols = normalize_symbols([value])
    return symbols[0] if symbols else ""


def _describe(symbol: str, instrument: Instrument) -> list[str]:
    def line(field: OverrideField, value: str | None) -> str:
        overridden = getattr(instrument.overrides, field) is not None
        return f"  {field}: {value if value is not None else '-'}{'  (override)' if overridden else ''}"

    return [
        f"{symbol}:",
        f"  exchange: {instrument.facts.exchange or '-'}",
        line("tradingview_code", instrument.tradingview_code),
        line("isin", instrument.isin),
        line("description", instrument.description),
    ]


def _set(symbol: str, values: dict[OverrideField, str | None], look_up: bool) -> int:
    """Store `values` as `symbol`'s Overrides (None clears one). With
    `look_up`, a Symbol not stored yet is looked up and stored first."""
    if look_up:
        found = instruments.get_facts([symbol])[symbol]
        if isinstance(found, FactsError):
            print(f"{symbol}: {found.code}; nothing stored", file=sys.stderr)
            return 1
    with db.engine().begin() as conn:
        if not instruments.set_overrides(conn, symbol, values):
            print(f"{symbol}: not stored", file=sys.stderr)
            return 1
    print("\n".join(_describe(symbol, instruments.get_facts([symbol])[symbol])))
    return 0


def _refresh(symbols: list[str], pause: float) -> int:
    if not symbols:
        with db.engine().connect() as conn:
            symbols = instruments.stored_symbols(conn)
    outcomes: Counter[str] = Counter()
    for i, symbol in enumerate(symbols):
        if i and pause > 0:
            time.sleep(pause)
        result = instruments.refresh_facts(symbol)
        if isinstance(result, FactsError):
            outcomes[result.code] += 1
            print(f"{symbol}: {result.code} (stored facts kept)")
        else:
            outcomes["refreshed"] += 1
    failed = outcomes["not_found"] + outcomes["fetch_failed"]
    print(
        f"{len(symbols)} Instruments: {outcomes['refreshed']} refreshed, "
        f"{outcomes['not_found']} not found, {outcomes['fetch_failed']} failed"
    )
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "refresh":
        return _refresh(normalize_symbols(args.symbols), args.pause)

    symbol = _symbol(args.symbol)
    if not symbol:
        parser.error("empty symbol")
    if args.command == "override":
        values = {f: getattr(args, f) for f in OVERRIDE_FIELDS if getattr(args, f) is not None}
        if not values:
            parser.error("override: pass at least one of --isin, --tv, --description")
        return _set(symbol, values, look_up=True)
    fields = [f for f in OVERRIDE_FIELDS if getattr(args, f)] or list(OVERRIDE_FIELDS)
    return _set(symbol, dict.fromkeys(fields), look_up=False)


if __name__ == "__main__":
    raise SystemExit(main())
