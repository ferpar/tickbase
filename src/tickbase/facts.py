"""Operator commands for Instrument facts (tickbase#16, #17).

    python -m tickbase.facts override SYMBOL [--isin ISIN] [--tv CODE] [--description TEXT]
    python -m tickbase.facts clear SYMBOL [--isin] [--tv] [--description]
    python -m tickbase.facts refresh [SYMBOL ...] [--pause SECONDS]
    python -m tickbase.facts isins [--dry-run]
    python -m tickbase.facts gaps

- `override` sets an Instrument's Overrides: each wins over the derived or
  fetched value in `GET /v1/instruments` and survives refreshes. A Symbol not
  stored yet is looked up first; one Yahoo doesn't know is refused.
- `clear` removes the named Overrides (all three without a flag), so the
  derived or fetched value is served again.
- `refresh` looks the facts of every stored Instrument (or of the given
  Symbols) up again, one at a time, pausing between lookups: the backfill
  that brings Instruments stored before a new fact appeared up to date. A
  failed lookup keeps what is stored. Exits 1 if any lookup failed.
- `isins` fills ISINs from the official listing files and, for Spanish
  listings, ESMA FIRDS, each checked (check digit, OpenFIGI, names) before it
  is stored, and ends with the gap report
  (`tickbase.isins`). `--dry-run` checks everything and stores nothing.
  Exits 1 if a file couldn't be read or a cross-check couldn't be made.
- `gaps` prints the gap report alone: each Instrument missing an ISIN or a
  TradingView Code, with the `override` command to fill it.

Never contacts TradingView (ADR 0002).
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from collections.abc import Sequence

from tickbase import db, instruments, isins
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
    parser = argparse.ArgumentParser(prog="python -m tickbase.facts", description="Instrument facts: Overrides, refresh, ISINs and gaps.")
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

    fill = sub.add_parser("isins", help="Fill ISINs from the official listing files, then report the gaps")
    fill.add_argument("--dry-run", action="store_true", help="Check everything, store nothing")

    sub.add_parser("gaps", help="Instruments missing an ISIN or a TradingView Code, with override commands")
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


def _isins(dry_run: bool) -> int:
    with isins.http_client() as client:
        report = isins.backfill(client, isins.openfigi_client(client), dry_run=dry_run)
    for source, error in report.source_errors.items():
        print(f"{source}: couldn't be read ({error})")
    counts = Counter(r.outcome for r in report.results)
    for result in report.results:
        if result.outcome not in ("unchanged", "overridden"):
            print(isins.describe(result))
    print(
        f"{len(report.results)} Instruments on covered venues: "
        + ", ".join(f"{n} {outcome}" for outcome, n in sorted(counts.items()))
        + (" (dry run: nothing stored)" if dry_run else "")
    )
    reasons = {r.symbol: isins.describe(r).split(": ", 1)[1] for r in report.results if r.outcome not in isins.SETTLED}
    print()
    print("\n".join(isins.format_gaps(isins.gaps(), reasons)))
    return 1 if report.failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "refresh":
        return _refresh(normalize_symbols(args.symbols), args.pause)
    if args.command == "isins":
        return _isins(args.dry_run)
    if args.command == "gaps":
        print("\n".join(isins.format_gaps(isins.gaps())))
        return 0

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
