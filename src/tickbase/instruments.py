"""Instrument facts: name, currency, type, listing country, price hint.

Facts are stored in `instruments` the first time Tickbase looks a Symbol up,
whether by a facts request or by a first load, and served from there after.
A facts request for a Symbol not stored yet asks Yahoo live (like search and
Quotes, facts are available for any Symbol, ADR 0004); a Symbol Yahoo doesn't
know is reported, not stored.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Literal

import sqlalchemy as sa
from sqlalchemy import Connection
from sqlalchemy.dialects.postgresql import insert as pg_insert

from tickbase import db, yahoo
from tickbase.schema import instruments
from tickbase.yahoo import InstrumentFacts, ProviderError

logger = logging.getLogger(__name__)

FACTS_LOOKUP_THREADS = 8

FactsErrorCode = Literal["not_found", "fetch_failed"]


@dataclass(frozen=True)
class FactsError:
    code: FactsErrorCode


def store_facts(conn: Connection, facts: InstrumentFacts) -> None:
    """Upsert an Instrument's facts. Not committed."""
    values = {
        "symbol": facts.symbol,
        "name": facts.name,
        "currency": facts.currency,
        "instrument_type": facts.instrument_type,
        "listing_country": facts.listing_country,
        "price_hint": facts.price_hint,
    }
    stmt = pg_insert(instruments).values(values)
    conn.execute(
        stmt.on_conflict_do_update(
            index_elements=[instruments.c.symbol],
            set_={**{k: stmt.excluded[k] for k in values if k != "symbol"}, "facts_updated_at": sa.func.now()},
        )
    )


def has_facts(conn: Connection, symbol: str) -> bool:
    return conn.execute(sa.select(instruments.c.symbol).where(instruments.c.symbol == symbol)).first() is not None


def stored_facts(conn: Connection, symbols: list[str]) -> dict[str, InstrumentFacts]:
    rows = conn.execute(sa.select(instruments).where(instruments.c.symbol.in_(symbols)))
    return {
        row.symbol: InstrumentFacts(
            symbol=row.symbol,
            name=row.name,
            currency=row.currency,
            instrument_type=row.instrument_type,
            listing_country=row.listing_country,
            price_hint=row.price_hint,
        )
        for row in rows
    }


def _lookup(symbol: str) -> InstrumentFacts | FactsError:
    try:
        facts = yahoo.fetch_facts(symbol)
    except ProviderError:
        logger.warning("Facts lookup failed for %s", symbol, exc_info=True)
        return FactsError("fetch_failed")
    return facts if facts is not None else FactsError("not_found")


def get_facts(symbols: list[str]) -> dict[str, InstrumentFacts | FactsError]:
    """Facts for each Symbol (already normalized), stored first, else live."""
    if not symbols:
        return {}
    with db.engine().connect() as conn:
        found: dict[str, InstrumentFacts | FactsError] = dict(stored_facts(conn, symbols))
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
        found.update(looked_up)
    return {s: found[s] for s in symbols}
