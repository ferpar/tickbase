"""The ISIN backfill and the gap report (ADR 0002, tickbase#17, #21). Both run
on demand (`python -m tickbase.facts isins|gaps`), never in the Nightly Run,
and never contact TradingView.

The backfill fills every stored Instrument's ISIN from one of two sources,
by its Yahoo suffix:

- The official listing files (Euronext, Xetra; `tickbase.listings`): looked
  up by exact Symbol and venue. An ISIN found is stored only once it holds
  up: its check digit, then OpenFIGI (mapping it on the venue's exchange code
  must give back the ticker the file lists, `tickbase.openfigi`).
- ESMA FIRDS for Spanish listings (`.MC`; `tickbase.firds`): FIRDS lists
  the ISINs admitted on BME's venues but no tickers, so OpenFIGI maps each
  ISIN (on `SM`) to its ticker, which must be the Symbol's. The independent
  check is then the name: FIRDS's and the stored one must agree. Plus the
  check digit.

Whatever doesn't hold up is reported, not stored. An Instrument with an ISIN
Override is skipped, so an Override is never replaced (and wins when served
anyway). Idempotent: an ISIN already stored is not checked again, so a
second run asks OpenFIGI nothing for it. A stored ISIN that a source now
gives differently is replaced only once the new one holds up. A source that
can't be read leaves its Instruments `source_failed` and their stored ISINs
as they are.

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
from sqlalchemy import Row

from tickbase import db, finished_bars, firds, instruments, listings
from tickbase.config import get_settings
from tickbase.firds import FirdsShare
from tickbase.listings import Listing, SourceError
from tickbase.openfigi import FigiError, Job, OpenFigi
from tickbase.schema import instruments as instruments_table

Outcome = Literal[
    "stored",  # found, held up, stored (or would be, in a dry run)
    "unchanged",  # the source gives the ISIN already stored
    "overridden",  # an ISIN Override is set: skipped
    "not_listed",  # not in the source covering its venue
    "source_failed",  # a source covering its venue couldn't be read this run
    "ambiguous",  # more than one ISIN for its Symbol and venue
    "bad_check_digit",
    "figi_mismatch",  # OpenFIGI maps the ISIN on that exchange to another ticker
    "figi_not_found",  # OpenFIGI knows no such ISIN on that exchange
    "figi_failed",  # OpenFIGI couldn't be asked; a later run may
    "name_mismatch",  # FIRDS: the ISIN's name and the stored name disagree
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


@dataclass
class _Run:
    """What one backfill run found so far."""

    results: dict[str, IsinResult] = field(default_factory=dict)
    # Symbol → the ISIN to store.
    confirmed: dict[str, str] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)

    def report(self, symbol: str, outcome: Outcome, isin: str | None = None, detail: str | None = None) -> None:
        self.results[symbol] = IsinResult(symbol, outcome, isin, detail)

    def store(self, symbol: str, isin: str, was: str | None) -> None:
        self.confirmed[symbol] = isin
        self.report(symbol, "stored", isin, f"was {was}" if was else None)


def http_client() -> httpx.Client:
    return httpx.Client(headers={"User-Agent": "tickbase-isin-backfill"})


def openfigi_client(client: httpx.Client) -> OpenFigi:
    return OpenFigi(client, api_key=get_settings().openfigi_api_key)


def _suffix(symbol: str) -> str | None:
    base, dot, suffix = symbol.rpartition(".")
    return suffix if dot and base else None


def backfill(client: httpx.Client, figi: OpenFigi, dry_run: bool = False) -> Backfill:
    """Fill stored Instruments' ISINs from the listing files and FIRDS. With
    `dry_run`, everything is checked but nothing stored."""
    with db.engine().connect() as conn:
        rows = conn.execute(
            sa.select(
                instruments_table.c.symbol,
                instruments_table.c.name,
                instruments_table.c.isin,
                instruments_table.c.isin_override,
            ).order_by(instruments_table.c.symbol)
        ).all()
    run = _Run()
    todo: dict[str, list[Row]] = defaultdict(list)
    for row in rows:
        suffix = _suffix(row.symbol)
        if suffix not in listings.SUFFIXES and suffix != firds.SUFFIX:
            continue
        if row.isin_override:
            run.report(row.symbol, "overridden", row.isin_override)
        else:
            todo["firds" if suffix == firds.SUFFIX else "listings"].append(row)

    if todo["listings"]:
        _from_listings(client, figi, todo["listings"], run)
    if todo["firds"]:
        _from_firds(client, figi, todo["firds"], [r.isin for r in rows if _suffix(r.symbol) == firds.SUFFIX], run)

    if run.confirmed and not dry_run:
        with db.engine().begin() as conn:
            instruments.store_official_isins(conn, run.confirmed)
    return Backfill(results=[run.results[s] for s in sorted(run.results)], source_errors=run.errors)


def _from_listings(client: httpx.Client, figi: OpenFigi, rows: list[Row], run: _Run) -> None:
    """The official listing files: found by Symbol, cross-checked through
    OpenFIGI."""
    fetched = listings.fetch(client)
    run.errors.update(fetched.errors)
    by_symbol: dict[str, list[Listing]] = defaultdict(list)
    for listing in fetched.listings:
        by_symbol[listing.symbol].append(listing)

    to_check: list[tuple[Listing, str | None]] = []
    for row in rows:
        symbol = row.symbol
        found = by_symbol.get(symbol, [])
        if not found:
            covered = _suffix(symbol) in fetched.covered
            run.report(symbol, "not_listed" if covered else "source_failed")
            continue
        distinct = sorted({f.isin for f in found})
        if len(distinct) > 1:
            run.report(symbol, "ambiguous", detail=", ".join(sorted({f"{f.isin} ({f.source})" for f in found})))
            continue
        listing = found[0]
        if not instruments.is_isin(listing.isin):
            run.report(symbol, "bad_check_digit", listing.isin, f"in {listing.source}")
        elif listing.isin == row.isin:
            run.report(symbol, "unchanged", listing.isin)
        else:
            to_check.append((listing, row.isin))

    answers = figi.map([Job(l.isin, l.exch_code) for l, _ in to_check]) if to_check else []
    for (listing, was), answer in zip(to_check, answers):
        symbol = listing.symbol
        if isinstance(answer, FigiError):
            run.report(symbol, f"figi_{answer.code}", listing.isin, answer.detail)
        elif listing.ticker in {t.upper() for t in answer}:
            run.store(symbol, listing.isin, was)
        else:
            detail = (f"OpenFIGI maps it on {listing.exch_code} to {', '.join(sorted(answer))}, "
                      f"{listing.source} lists {listing.ticker}")
            run.report(symbol, "figi_mismatch", listing.isin, detail)


def _from_firds(
    client: httpx.Client, figi: OpenFigi, rows: list[Row], stored: list[str | None], run: _Run
) -> None:
    """Spanish listings from FIRDS: OpenFIGI maps each FIRDS ISIN to its
    ticker, the Symbol's must be among them, and the names must agree.
    `stored` are the ISINs `.MC` Instruments already hold: never mapped
    again."""
    try:
        shares = firds.fetch(client, finished_bars.today())
    except (httpx.HTTPError, SourceError) as exc:
        run.errors["firds"] = f"{type(exc).__name__}: {exc}"
        for row in rows:
            run.report(row.symbol, "source_failed")
        return
    on_bme = {share.isin for share in shares}

    need = []
    for row in rows:
        if row.isin and row.isin in on_bme:
            run.report(row.symbol, "unchanged", row.isin)
        else:
            need.append(row)
    if not need:
        return

    held = {isin for isin in stored if isin}
    to_map = [share for share in shares if share.isin not in held]
    answers = figi.map([Job(share.isin, firds.EXCH_CODE) for share in to_map]) if to_map else []
    by_ticker: dict[str, list[FirdsShare]] = defaultdict(list)
    for share, answer in zip(to_map, answers):
        if not isinstance(answer, FigiError):
            for ticker in answer:
                by_ticker[firds.ticker_key(ticker)].append(share)
    unmapped = any(isinstance(a, FigiError) and a.code == "failed" for a in answers)

    for row in need:
        symbol = row.symbol
        found = by_ticker.get(firds.ticker_key(symbol.rpartition(".")[0]), [])
        if not found:
            run.report(symbol, "figi_failed" if unmapped else "not_listed",
                       detail="some FIRDS ISINs couldn't be mapped" if unmapped else None)
            continue
        if len({share.isin for share in found}) > 1:
            run.report(symbol, "ambiguous",
                       detail=", ".join(sorted({f"{s.isin} ({s.name})" for s in found})) + " in FIRDS")
            continue
        share = found[0]
        if not instruments.is_isin(share.isin):
            run.report(symbol, "bad_check_digit", share.isin, "in FIRDS")
        elif not firds.same_name(share.name, row.name):
            run.report(symbol, "name_mismatch", share.isin, f"FIRDS names it {share.name!r}, stored {row.name!r}")
        else:
            run.store(symbol, share.isin, row.isin)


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
