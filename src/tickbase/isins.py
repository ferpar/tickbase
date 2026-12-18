"""The ISIN backfill and the gap report (ADR 0002, tickbase#17). Both run on
demand (`python -m tickbase.facts isins|gaps`), never in the Nightly Run, and
never contact TradingView.

The backfill looks every stored Instrument on a venue the official listing
files cover (by Yahoo suffix, `tickbase.listings`) up in them, by exact
Symbol and venue. An ISIN found is stored only once it holds up: its check
digit, then OpenFIGI (mapping it on the venue's exchange code must give back
the ticker the file lists, `tickbase.openfigi`). Whatever doesn't hold up is
reported, not stored. An Instrument with an ISIN Override is skipped, so an
Override is never replaced (and wins when served anyway). Idempotent: an ISIN
already stored is not checked again, so a second run asks OpenFIGI nothing.
A stored ISIN that a file now gives differently is replaced only once the
new one holds up.

The gap report lists every stored Instrument still missing an ISIN or a
TradingView Code (US listings and most indices, expected), each with the
override command to fill it.
"""

from __future__ import annotations

import shlex
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Literal

import httpx
import sqlalchemy as sa

from tickbase import db, instruments, listings
from tickbase.config import get_settings
from tickbase.listings import Listing
from tickbase.openfigi import FigiError, Job, OpenFigi
from tickbase.schema import instruments as instruments_table

Outcome = Literal[
    "stored",  # found, held up, stored (or would be, in a dry run)
    "unchanged",  # the file gives the ISIN already stored
    "overridden",  # an ISIN Override is set: skipped
    "not_listed",  # not in the files covering its venue
    "source_failed",  # a file covering its venue couldn't be read this run
    "ambiguous",  # its Symbol and venue have more than one ISIN in the files
    "bad_check_digit",
    "figi_mismatch",  # OpenFIGI maps the ISIN on that exchange to another ticker
    "figi_not_found",  # OpenFIGI knows no such ISIN on that exchange
    "figi_failed",  # the cross-check couldn't be made; a later run may
]

# Outcomes that leave nothing to fix by hand.
SETTLED: frozenset[Outcome] = frozenset({"stored", "unchanged", "overridden"})


@dataclass(frozen=True)
class IsinResult:
    symbol: str
    outcome: Outcome
    isin: str | None = None
    detail: str | None = None


@dataclass
class Backfill:
    # One per Instrument on a covered venue, by Symbol.
    results: list[IsinResult] = field(default_factory=list)
    # Source → what went wrong.
    source_errors: dict[str, str] = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        """Something failed that a later run may get past."""
        return bool(self.source_errors) or any(r.outcome == "figi_failed" for r in self.results)


def http_client() -> httpx.Client:
    return httpx.Client(headers={"User-Agent": "tickbase-isin-backfill"})


def openfigi_client(client: httpx.Client) -> OpenFigi:
    return OpenFigi(client, api_key=get_settings().openfigi_api_key)


def _suffix(symbol: str) -> str | None:
    base, dot, suffix = symbol.rpartition(".")
    return suffix if dot and base else None


def backfill(client: httpx.Client, figi: OpenFigi, dry_run: bool = False) -> Backfill:
    """Fill stored Instruments' ISINs from the official listing files. With
    `dry_run`, everything is checked but nothing stored."""
    with db.engine().connect() as conn:
        rows = conn.execute(
            sa.select(instruments_table.c.symbol, instruments_table.c.isin, instruments_table.c.isin_override)
            .order_by(instruments_table.c.symbol)
        ).all()
    candidates = [r for r in rows if _suffix(r.symbol) in listings.SUFFIXES]
    if not candidates:
        return Backfill()

    fetched = listings.fetch(client)
    by_symbol: dict[str, list[Listing]] = defaultdict(list)
    for listing in fetched.listings:
        by_symbol[listing.symbol].append(listing)

    results: dict[str, IsinResult] = {}
    to_check: list[tuple[Listing, str | None]] = []
    for row in candidates:
        symbol = row.symbol
        if row.isin_override:
            results[symbol] = IsinResult(symbol, "overridden", row.isin_override)
            continue
        found = by_symbol.get(symbol, [])
        if not found:
            covered = _suffix(symbol) in fetched.covered
            results[symbol] = IsinResult(symbol, "not_listed" if covered else "source_failed")
            continue
        distinct = sorted({f.isin for f in found})
        if len(distinct) > 1:
            detail = ", ".join(sorted({f"{f.isin} ({f.source})" for f in found}))
            results[symbol] = IsinResult(symbol, "ambiguous", detail=detail)
            continue
        listing = found[0]
        if not instruments.is_isin(listing.isin):
            results[symbol] = IsinResult(symbol, "bad_check_digit", listing.isin, f"in {listing.source}")
        elif listing.isin == row.isin:
            results[symbol] = IsinResult(symbol, "unchanged", listing.isin)
        else:
            to_check.append((listing, row.isin))

    answers = figi.map([Job(l.isin, l.exch_code) for l, _ in to_check]) if to_check else []
    confirmed: dict[str, str] = {}
    for (listing, was), answer in zip(to_check, answers):
        symbol = listing.symbol
        if isinstance(answer, FigiError):
            results[symbol] = IsinResult(symbol, f"figi_{answer.code}", listing.isin, answer.detail)
        elif listing.ticker in {t.upper() for t in answer}:
            confirmed[symbol] = listing.isin
            results[symbol] = IsinResult(symbol, "stored", listing.isin, f"was {was}" if was else None)
        else:
            detail = f"OpenFIGI maps it on {listing.exch_code} to {', '.join(sorted(answer))}, {listing.source} lists {listing.ticker}"
            results[symbol] = IsinResult(symbol, "figi_mismatch", listing.isin, detail)

    if confirmed and not dry_run:
        with db.engine().begin() as conn:
            instruments.store_official_isins(conn, confirmed)
    return Backfill(results=[results[s] for s in sorted(results)], source_errors=fetched.errors)


# --- the gap report -----------------------------------------------------------


@dataclass(frozen=True)
class Gap:
    symbol: str
    name: str | None
    instrument_type: str | None
    missing_isin: bool
    missing_tradingview_code: bool


def gaps() -> list[Gap]:
    """Every stored Instrument missing an ISIN or a TradingView Code, as
    served (Overrides count), by Symbol."""
    with db.engine().connect() as conn:
        stored = instruments.stored_instruments(conn, instruments.stored_symbols(conn))
    out = []
    for symbol in sorted(stored):
        instrument = stored[symbol]
        if instrument.isin is None or instrument.tradingview_code is None:
            out.append(Gap(
                symbol=symbol,
                name=instrument.facts.name,
                instrument_type=instrument.facts.instrument_type,
                missing_isin=instrument.isin is None,
                missing_tradingview_code=instrument.tradingview_code is None,
            ))
    return out


def override_command(gap: Gap) -> str:
    """The command that fills a gap, ready to paste once its empty values are
    filled in (left empty, the command refuses them and stores nothing)."""
    parts = ["python -m tickbase.facts override", shlex.quote(gap.symbol)]
    if gap.missing_isin:
        parts.append("--isin ''")
    if gap.missing_tradingview_code:
        parts.append("--tv ''")
    return " ".join(parts)


def format_gaps(found: list[Gap], reasons: dict[str, str] | None = None) -> list[str]:
    """The gap report: per Instrument a comment (what it is, what's missing,
    and why when the backfill knows) and its override command."""
    reasons = reasons or {}
    if not found:
        return ["Gaps: none; every Instrument has an ISIN and a TradingView Code."]
    lines = [f"Gaps: {len(found)} Instruments missing an ISIN or a TradingView Code:"]
    for gap in found:
        missing = [label for label, is_missing in (("ISIN", gap.missing_isin),
                                                    ("TradingView Code", gap.missing_tradingview_code)) if is_missing]
        comment = f"# {gap.symbol}: {gap.name or '?'} ({gap.instrument_type or '?'}); no {' or '.join(missing)}"
        if gap.symbol in reasons:
            comment += f"; {reasons[gap.symbol]}"
        lines += [comment, override_command(gap)]
    return lines


def describe(result: IsinResult) -> str:
    text = f"{result.symbol}: {result.outcome}"
    if result.isin:
        text += f" {result.isin}"
    if result.detail:
        text += f" ({result.detail})"
    return text
