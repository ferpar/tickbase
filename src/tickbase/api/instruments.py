"""Instruments: search, facts and tracking.

GET  /v1/instruments/search?q=&type=&limit=
GET  /v1/instruments?symbols=
POST /v1/instruments/track
"""

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator

from tickbase import fx, instruments, tasks, yahoo
from tickbase.auth import CurrentApp
from tickbase.instruments import FactsErrorCode
from tickbase.symbols import normalize_symbols

router = APIRouter()

MAX_FACTS_SYMBOLS = 100
MAX_TRACK_SYMBOLS = 500
MAX_TRACK_CURRENCIES = 100
MAX_SEARCH_RESULTS = 25

# --- search ---------------------------------------------------------------


class SearchResultOut(BaseModel):
    symbol: str
    name: str | None
    exchange: str | None
    # stock, etf, index, mutualfund, currency, cryptocurrency, future, ...
    type: str | None


class SearchResponse(BaseModel):
    results: list[SearchResultOut]


@router.get("/instruments/search", response_model=SearchResponse)
def search_instruments(
    caller: CurrentApp,
    q: Annotated[str, Query(min_length=1, max_length=100)],
    type: Annotated[list[str] | None, Query(description="Keep only these types (repeatable), e.g. index")] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_SEARCH_RESULTS)] = 10,
) -> SearchResponse:
    """Live symbol search (any Symbol, tracked or not). `type=index` covers
    benchmarks."""
    types = {t.strip().lower() for t in type} if type else None
    try:
        found = yahoo.search(q, types=types, limit=limit)
    except yahoo.ProviderError:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Symbol search failed upstream; retry later")
    return SearchResponse(
        results=[
            SearchResultOut(symbol=r.symbol, name=r.name, exchange=r.exchange, type=r.instrument_type)
            for r in found
        ]
    )


# --- facts ----------------------------------------------------------------


class InstrumentOut(BaseModel):
    name: str | None
    currency: str | None
    type: str | None
    listing_country: str | None
    price_hint: int | None
    # Yahoo's exchange code (NMS, NYQ, PCX, MCE, ...).
    exchange: str | None
    # `EXCHANGE:SYMBOL` (e.g. BME:SAN), derived or overridden; null when
    # neither covers the Instrument.
    tradingview_code: str | None
    # Yahoo's long business summary, or an override; usually null for indices.
    description: str | None
    # From the official listing files (cross-checked) or an override.
    isin: str | None


class InstrumentErrorOut(BaseModel):
    # not_found: Yahoo doesn't know the Symbol. fetch_failed: the lookup
    # failed; retrying may help.
    error: FactsErrorCode


class InstrumentsResponse(BaseModel):
    """Every requested Symbol (upper-cased, deduplicated) appears in exactly
    one of `instruments` or `errors`."""

    instruments: dict[str, InstrumentOut]
    errors: dict[str, InstrumentErrorOut]


@router.get("/instruments", response_model=InstrumentsResponse)
def get_instruments(
    caller: CurrentApp,
    symbols: Annotated[str, Query(description="Comma-separated Symbols")],
) -> InstrumentsResponse:
    """Instrument facts. Stored facts are served from the database; a Symbol
    not stored yet is looked up live and stored."""
    wanted = normalize_symbols(symbols.split(","))
    if len(wanted) > MAX_FACTS_SYMBOLS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"At most {MAX_FACTS_SYMBOLS} symbols per request"
        )
    out: dict[str, InstrumentOut] = {}
    errors: dict[str, InstrumentErrorOut] = {}
    for symbol, found in instruments.get_facts(wanted).items():
        if isinstance(found, instruments.FactsError):
            errors[symbol] = InstrumentErrorOut(error=found.code)
        else:
            out[symbol] = InstrumentOut(
                name=found.facts.name,
                currency=found.facts.currency,
                type=found.facts.instrument_type,
                listing_country=found.facts.listing_country,
                price_hint=found.facts.price_hint,
                exchange=found.facts.exchange,
                tradingview_code=found.tradingview_code,
                description=found.description,
                isin=found.isin,
            )
    return InstrumentsResponse(instruments=out, errors=errors)


# --- track ----------------------------------------------------------------


class TrackRequest(BaseModel):
    symbols: list[str] = Field(default_factory=list, max_length=MAX_TRACK_SYMBOLS)
    # ISO codes as the provider writes them; case is kept (GBp is pence).
    currencies: list[str] = Field(default_factory=list, max_length=MAX_TRACK_CURRENCIES)
    since: date

    @field_validator("currencies")
    @classmethod
    def _currency_codes(cls, value: list[str]) -> list[str]:
        codes = list(dict.fromkeys(c.strip() for c in value if c.strip()))
        bad = [c for c in codes if not fx.is_currency_code(c)]
        if bad:
            raise ValueError(f"not currency codes: {bad}")
        return codes


class SymbolTrackOut(BaseModel):
    # ready: its history from `since` is stored and readable now.
    # queued: a background job will load it; read it again later.
    # not_found: the provider doesn't know it; it is not tracked.
    status: Literal["ready", "queued", "not_found"]


class CurrencyTrackOut(BaseModel):
    # ready: its FX Rates from `since` are stored and readable now (always so
    # for USD). queued: a background job loads them; `fx/rates` reports the
    # currency `pending` until then.
    status: Literal["ready", "queued"]


class TrackResponse(BaseModel):
    symbols: dict[str, SymbolTrackOut]
    currencies: dict[str, CurrencyTrackOut]


@router.post("/instruments/track", response_model=TrackResponse)
async def track(body: TrackRequest, caller: CurrentApp) -> TrackResponse:
    """Keep these Instruments (and currencies) fresh from `since`. Tracking
    never expires; tracking a known Symbol with an earlier `since` extends its
    history backwards. Each Instrument's currency is tracked from the same
    `since`; a sub-unit currency (GBp) is tracked as its parent (GBP).

    Of the Symbols that need a load, the first `TRACK_INLINE_LIMIT` are loaded
    before the call returns; the rest are queued (`tasks.track_and_load`).
    Async route: jobs are deferred on the event loop, blocking work runs in
    threads.
    """
    result = await tasks.track_and_load(normalize_symbols(body.symbols), body.currencies, body.since)
    loading = set(result.loading_currencies)
    return TrackResponse(
        symbols={s: SymbolTrackOut(status=st) for s, st in result.symbols.items()},
        currencies={
            c: CurrencyTrackOut(status="queued" if fx.normalize(c)[0] in loading else "ready")
            for c in body.currencies
        },
    )
