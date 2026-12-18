"""Instrument facts: name, currency, type, listing country, price hint,
exchange, TradingView Code, description and ISIN.

Facts are stored in `instruments` the first time Tickbase looks a Symbol up,
whether by a facts request or by a first load, and served from there after.
A facts request for a Symbol not stored yet asks Yahoo live (like search and
Quotes, facts are available for any Symbol, ADR 0004); a Symbol Yahoo doesn't
know is reported, not stored. `refresh_facts` looks a Symbol up again
(`python -m tickbase.facts refresh`).

The TradingView Code is derived from the Symbol and the stored exchange code
when served (`tickbase.tradingview`), unless TradingView's symbol search has
filled `tv_code` (`tickbase.tradingview_search`, nightly or on demand); the
search's value wins over the derived one. An operator's Overrides (ISIN,
TradingView Code, description) win over the derived or fetched value, and a
lookup never touches them, so they survive refreshes. The ISIN is the
official one (`isin` column, from the listing files or FIRDS, ADR 0002)
unless TradingView's search filled `tv_isin` (which wins over the official
one) or it is overridden; a lookup never touches the official ISIN either.
"""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Literal

import sqlalchemy as sa
from sqlalchemy import Connection
from sqlalchemy.dialects.postgresql import insert as pg_insert

from tickbase import db, yahoo
from tickbase.schema import instruments
from tickbase.tradingview import tradingview_code
from tickbase.yahoo import InstrumentFacts, ProviderError

logger = logging.getLogger(__name__)

FACTS_LOOKUP_THREADS = 8

FactsErrorCode = Literal["not_found", "fetch_failed"]


@dataclass(frozen=True)
class FactsError:
    code: FactsErrorCode


@dataclass(frozen=True)
class Overrides:
    """An operator's values for an Instrument, each winning over the derived
    or fetched one. None: not overridden."""

    isin: str | None = None
    tradingview_code: str | None = None
    description: str | None = None


OverrideField = Literal["isin", "tradingview_code", "description"]
OVERRIDE_FIELDS: tuple[OverrideField, ...] = ("isin", "tradingview_code", "description")
_OVERRIDE_COLUMNS = {field: f"{field}_override" for field in OVERRIDE_FIELDS}


@dataclass(frozen=True)
class Instrument:
    """What Tickbase serves for an Instrument: its fetched facts, the ISIN
    found in the official listing files, and the facts derived from them or
    overridden."""

    facts: InstrumentFacts
    overrides: Overrides = Overrides()
    official_isin: str | None = None
    # From TradingView's symbol search (`tickbase.tradingview_search`); each
    # wins over the derived Code / the official ISIN, but a manual Override
    # still wins (ADR 0002 as amended).
    tv_code: str | None = None
    tv_isin: str | None = None

    @property
    def tradingview_code(self) -> str | None:
        return (
            self.overrides.tradingview_code
            or self.tv_code
            or tradingview_code(self.facts.symbol, self.facts.exchange)
        )

    @property
    def description(self) -> str | None:
        return self.overrides.description or self.facts.description

    @property
    def isin(self) -> str | None:
        return self.overrides.isin or self.tv_isin or self.official_isin


# --- override values --------------------------------------------------------

_ISIN = re.compile(r"[A-Z]{2}[A-Z0-9]{9}[0-9]")
# `EXCHANGE:SYMBOL`; TradingView prefixes are upper-case.
_TRADINGVIEW_CODE = re.compile(r"[A-Z0-9_]+:\S+")


def is_isin(value: str) -> bool:
    """An ISIN (ISO 6166): country, 9 alphanumerics, and a check digit that
    holds (letters as 10..35, then Luhn)."""
    if not _ISIN.fullmatch(value):
        return False
    digits = "".join(str(int(c, 36)) for c in value)
    total = 0
    for i, d in enumerate(reversed(digits)):
        n = int(d) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def is_tradingview_code(value: str) -> bool:
    return _TRADINGVIEW_CODE.fullmatch(value) is not None


# --- storage ----------------------------------------------------------------


def store_facts(conn: Connection, facts: InstrumentFacts) -> None:
    """Upsert an Instrument's facts, leaving its Overrides. Not committed."""
    values = {
        "symbol": facts.symbol,
        "name": facts.name,
        "currency": facts.currency,
        "instrument_type": facts.instrument_type,
        "listing_country": facts.listing_country,
        "price_hint": facts.price_hint,
        "exchange": facts.exchange,
        "description": facts.description,
    }
    stmt = pg_insert(instruments).values(values)
    conn.execute(
        stmt.on_conflict_do_update(
            index_elements=[instruments.c.symbol],
            set_={**{k: stmt.excluded[k] for k in values if k != "symbol"}, "facts_updated_at": sa.func.now()},
        )
    )


def set_overrides(conn: Connection, symbol: str, values: dict[OverrideField, str | None]) -> bool:
    """Set (a value) or clear (None) Overrides of a stored Instrument; the
    others stay. False if the Instrument isn't stored. Not committed."""
    result = conn.execute(
        sa.update(instruments)
        .where(instruments.c.symbol == symbol)
        .values({_OVERRIDE_COLUMNS[field]: value for field, value in values.items()})
    )
    return result.rowcount == 1


def has_facts(conn: Connection, symbol: str) -> bool:
    return conn.execute(sa.select(instruments.c.symbol).where(instruments.c.symbol == symbol)).first() is not None


def stored_symbols(conn: Connection) -> list[str]:
    return list(conn.execute(sa.select(instruments.c.symbol).order_by(instruments.c.symbol)).scalars())


def store_official_isins(conn: Connection, isins: dict[str, str]) -> None:
    """Store ISINs found in the official listing files, by Symbol. Not
    committed."""
    for symbol, isin in isins.items():
        conn.execute(sa.update(instruments).where(instruments.c.symbol == symbol).values(isin=isin))


def store_tv_identifiers(conn: Connection, symbol: str, tv_code: str | None, tv_isin: str | None) -> bool:
    """Store the TradingView Code and ISIN found by TradingView's search, and
    stamp `tv_updated_at`. `None` keeps the column (a search that found no ISIN
    must not clear a value an earlier run stored). False if the Instrument
    isn't stored. Not committed."""
    values: dict[str, object] = {"tv_updated_at": sa.func.now()}
    if tv_code is not None:
        values["tv_code"] = tv_code
    if tv_isin is not None:
        values["tv_isin"] = tv_isin
    result = conn.execute(
        sa.update(instruments).where(instruments.c.symbol == symbol).values(values)
    )
    return result.rowcount == 1


def stored_instruments(conn: Connection, symbols: list[str]) -> dict[str, Instrument]:
    rows = conn.execute(sa.select(instruments).where(instruments.c.symbol.in_(symbols)))
    return {
        row.symbol: Instrument(
            facts=InstrumentFacts(
                symbol=row.symbol,
                name=row.name,
                currency=row.currency,
                instrument_type=row.instrument_type,
                listing_country=row.listing_country,
                price_hint=row.price_hint,
                exchange=row.exchange,
                description=row.description,
            ),
            overrides=Overrides(
                isin=row.isin_override,
                tradingview_code=row.tradingview_code_override,
                description=row.description_override,
            ),
            official_isin=row.isin,
            tv_code=row.tv_code,
            tv_isin=row.tv_isin,
        )
        for row in rows
    }


# --- lookups ----------------------------------------------------------------


def _lookup(symbol: str) -> InstrumentFacts | FactsError:
    try:
        facts = yahoo.fetch_facts(symbol)
    except ProviderError:
        logger.warning("Facts lookup failed for %s", symbol, exc_info=True)
        return FactsError("fetch_failed")
    return facts if facts is not None else FactsError("not_found")


def get_facts(symbols: list[str]) -> dict[str, Instrument | FactsError]:
    """Each Symbol's (already normalized) Instrument, stored first, else
    looked up live and stored."""
    if not symbols:
        return {}
    with db.engine().connect() as conn:
        found: dict[str, Instrument | FactsError] = dict(stored_instruments(conn, symbols))
    missing = [s for s in symbols if s not in found]
    if missing:
        # Network calls happen with no connection checked out.
        with ThreadPoolExecutor(max_workers=min(FACTS_LOOKUP_THREADS, len(missing))) as pool:
            looked_up = dict(zip(missing, pool.map(_lookup, missing)))
        new = [f for f in looked_up.values() if isinstance(f, InstrumentFacts)]
        if new:
            with db.engine().begin() as conn:
                for facts in sorted(new, key=lambda f: f.symbol):
                    store_facts(conn, facts)
        # Not stored before, so nothing overrides them yet.
        found.update(
            {s: Instrument(f) if isinstance(f, InstrumentFacts) else f for s, f in looked_up.items()}
        )
    return {s: found[s] for s in symbols}


def refresh_facts(symbol: str) -> InstrumentFacts | FactsError:
    """Look a Symbol's facts up again and store them, its Overrides kept.
    When the lookup fails or Yahoo answers with no facts, whatever is stored
    stays."""
    facts = _lookup(symbol)
    if isinstance(facts, InstrumentFacts):
        with db.engine().begin() as conn:
            store_facts(conn, facts)
    return facts
