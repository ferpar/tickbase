"""The TradingView identifier run: which Tracked Instruments to resolve from
TradingView's symbol search, and how (ADR 0002 as amended, tickbase#24).

The nightly run (`tickbase.tasks.nightly_identifiers`) and the operator CLI
(`python -m tickbase.facts tv`) both come through here. Each Tracked
Instrument that is a security (a stock, ETF or mutual fund; indices and
currencies have no ISIN) is resolved once: `tradingview_search.resolve` turns
its Symbol and stored facts into a TradingView Code and ISIN, which
`instruments.store_tv_identifiers` stores. The served value then wins over
the derived Code and the official ISIN, but a manual Override still wins.

Which Instruments are due: the same ones the Nightly Run would queue a bar
sync for (`nightly.tracked_states` + `nightly.is_due`, so Stale Instruments
are checked about weekly and a pending first load is checked nightly), and
only those whose facts are already stored (a Symbol whose first load hasn't
finished has no listing_country or currency to match on yet). The CLI backfill
resolves every stored security given by Symbol, or all of them.

A run is idempotent: it overwrites `tv_code`/`tv_isin` with what TradingView
says now, so a wrong value self-corrects on the next run. A failed call raises
`ProviderError`, so a job retries instead of storing nothing.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

import httpx

from tickbase import db, instruments, nightly, tradingview, tradingview_search
from tickbase.instruments import Instrument
from tickbase.tradingview_search import ProviderError

# Instruments TradingView's search is meaningful for: equities and funds.
# Indices (`^GSPC`) and currency pairs (`EURUSD=X`) have no ISIN, and the
# TradingView Code for an index is the hand-kept table's, not a search result.
IDENTIFIER_TYPES: frozenset[str | None] = frozenset({"stock", "etf", "mutualfund"})

Outcome = Literal[
    "stored",  # resolved and stored (or would be, in a dry run)
    "unchanged",  # TradingView gave the values already stored
    "not_found",  # no confident match; the stored (derived/official) value stays
    "skipped",  # not a security, or its facts aren't stored yet
    "no_override",  # a manual Override covers both; not re-resolved
]


@dataclass(frozen=True)
class Result:
    symbol: str
    outcome: Outcome
    tv_code: str | None = None
    tv_isin: str | None = None
    detail: str | None = None


@dataclass
class Backfill:
    results: list[Result] = field(default_factory=list)
    failed: bool = False  # a call failed that a later run may get past


def _is_security(instrument: Instrument) -> bool:
    return instrument.facts.instrument_type in IDENTIFIER_TYPES


def _both_overridden(instrument: Instrument) -> bool:
    """A Symbol whose Code and ISIN an operator has overridden: nothing to do."""
    return instrument.overrides.tradingview_code is not None and instrument.overrides.isin is not None


def _resolve(
    client: httpx.Client, instrument: Instrument
) -> tuple[str | None, str | None] | None:
    hint = tradingview.tradingview_prefix(instrument.facts.symbol, instrument.facts.exchange)
    return tradingview_search.resolve(
        client,
        instrument.facts.symbol,
        instrument.facts.listing_country,
        instrument.facts.currency,
        instrument.facts.instrument_type,
        hint,
    )


def _store(symbol: str, tv_code: str | None, tv_isin: str | None) -> None:
    with db.engine().begin() as conn:
        instruments.store_tv_identifiers(conn, symbol, tv_code, tv_isin)


def resolve_and_store(symbol: str, client: httpx.Client | None = None) -> Result:
    """Resolve one stored Instrument from TradingView and store the result.

    Opens its own client when `client` is None (the per-Symbol job path); the
    CLI backfill passes a shared one. Raises `ProviderError` on a failed call,
    so the job retries; a Symbol that is not a security or isn't stored, or one
    TradingView has no confident match for, is a `skipped`/`not_found` Result.
    """
    with db.engine().connect() as conn:
        stored = instruments.stored_instruments(conn, [symbol])
    instrument = stored.get(symbol)
    if instrument is None or not _is_security(instrument):
        return Result(symbol, "skipped")
    if _both_overridden(instrument):
        return Result(symbol, "no_override")

    owns_client = client is None
    if owns_client:
        client = tradingview_search.client()
    try:
        resolved = _resolve(client, instrument)
    finally:
        if owns_client:
            client.close()

    if resolved is None:
        return Result(symbol, "not_found")
    tv_code, tv_isin = resolved
    if tv_code == instrument.tv_code and tv_isin == instrument.tv_isin:
        return Result(symbol, "unchanged", tv_code, tv_isin)
    _store(symbol, tv_code, tv_isin)
    return Result(symbol, "stored", tv_code, tv_isin)


def due_symbols(today: date) -> list[str]:
    """The Tracked securities tonight's identifier run resolves: the same
    Instruments the Nightly Run would sync (Stale ones only about weekly), and
    only those whose facts are stored and not fully overridden."""
    with db.engine().connect() as conn:
        states = nightly.tracked_states(conn)
        symbols = [s.symbol for s in states if nightly.is_due(s, today)]
        stored = instruments.stored_instruments(conn, symbols)
    due: list[str] = []
    for state in states:
        if not nightly.is_due(state, today):
            continue
        instrument = stored.get(state.symbol)
        if instrument is None or not _is_security(instrument) or _both_overridden(instrument):
            continue
        due.append(state.symbol)
    return due


def backfill(symbols: Sequence[str] | None = None, dry_run: bool = False) -> Backfill:
    """Resolve every stored security in `symbols` (all of them when None) from
    TradingView, one shared client, and store the results. With `dry_run`,
    everything is resolved but nothing stored."""
    report = Backfill()
    with db.engine().connect() as conn:
        wanted = list(symbols) if symbols is not None else instruments.stored_symbols(conn)
        stored = instruments.stored_instruments(conn, wanted)
    targets = [stored[s] for s in wanted if s in stored]
    targets = [i for i in targets if _is_security(i) and not _both_overridden(i)]

    with tradingview_search.client() as client:
        for instrument in sorted(targets, key=lambda i: i.facts.symbol):
            symbol = instrument.facts.symbol
            try:
                resolved = _resolve(client, instrument)
            except ProviderError as exc:
                report.results.append(Result(symbol, "not_found", detail=f"provider failed: {exc}"))
                report.failed = True
                continue
            if resolved is None:
                report.results.append(Result(symbol, "not_found"))
                continue
            tv_code, tv_isin = resolved
            outcome = "unchanged" if (tv_code == instrument.tv_code and tv_isin == instrument.tv_isin) else "stored"
            if outcome == "stored" and not dry_run:
                _store(symbol, tv_code, tv_isin)
            report.results.append(Result(symbol, outcome, tv_code, tv_isin))
    return report


def describe(result: Result) -> str:
    text = f"{result.symbol}: {result.outcome}"
    if result.tv_code:
        text += f" {result.tv_code}"
    if result.tv_isin:
        text += f" ({result.tv_isin})"
    if result.detail:
        text += f" ({result.detail})"
    return text