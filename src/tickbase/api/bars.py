"""Daily Bars for many Symbols in one call.

POST /v1/bars/query
GET  /v1/bars/bounds?symbols=
"""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from tickbase import bars
from tickbase.auth import CurrentApp
from tickbase.symbols import normalize_symbols

router = APIRouter()

MAX_SYMBOLS_PER_REQUEST = 500


class BarsQuery(BaseModel):
    symbols: list[str] = Field(max_length=MAX_SYMBOLS_PER_REQUEST)
    since: date
    # Inclusive; open-ended when omitted.
    until: date | None = None
    fields: Annotated[list[bars.Field], Field(min_length=1)]
    # Start each series with its latest stored bar before `since`, if any.
    include_prior: bool = False


class SeriesOut(BaseModel):
    """One list per requested field, aligned with `date`, oldest first. With
    `include_prior`, the first entry may be dated before `since`."""

    status: bars.Status
    date: list[date]
    open: list[float | None] | None = None
    high: list[float | None] | None = None
    low: list[float | None] | None = None
    close: list[float | None] | None = None
    adj_close: list[float | None] | None = None
    volume: list[int | None] | None = None


class BarsResponse(BaseModel):
    # The last finished session included, across all Symbols; null if no bars.
    as_of: date | None
    # Every requested Symbol (upper-cased, deduplicated).
    bars: dict[str, SeriesOut]


@router.post("/bars/query", response_model=BarsResponse)
async def query_bars(body: BarsQuery, caller: CurrentApp):
    """Stored bars only; never calls the provider. `close` is the raw close,
    `adj_close` the split- and dividend-adjusted one (ADR 0002). With
    `include_prior`, each series starts with its latest bar before `since`
    (however old), when one is stored."""
    if body.until is not None and body.until < body.since:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "until is before since")
    fields = list(dict.fromkeys(body.fields))
    result = await run_in_threadpool(
        bars.query, normalize_symbols(body.symbols), body.since, body.until, fields, body.include_prior
    )
    # Built by hand rather than validated through BarsResponse: a response
    # can hold millions of values. The model above documents the shape.
    return JSONResponse(
        {
            "as_of": result.as_of.isoformat() if result.as_of else None,
            "bars": {
                symbol: {
                    "status": s.status,
                    "date": [d.isoformat() for d in s.dates],
                    **s.columns,
                }
                for symbol, s in result.series.items()
            },
        }
    )


class BoundsOut(BaseModel):
    status: bars.Status
    # The dates of the first and last stored bar; null when none is stored.
    first: date | None
    last: date | None


class BoundsResponse(BaseModel):
    # Every requested Symbol (upper-cased, deduplicated).
    bounds: dict[str, BoundsOut]


@router.get("/bars/bounds", response_model=BoundsResponse)
def get_bounds(
    caller: CurrentApp,
    symbols: Annotated[str, Query(description="Comma-separated Symbols")],
) -> BoundsResponse:
    """Each Symbol's stored date range (its first and last stored bar),
    whatever range was asked for when tracking it. Stored data only; never
    calls the provider."""
    wanted = normalize_symbols(symbols.split(","))
    if len(wanted) > MAX_SYMBOLS_PER_REQUEST:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"At most {MAX_SYMBOLS_PER_REQUEST} symbols per request"
        )
    found = bars.bounds(wanted)
    return BoundsResponse(
        bounds={s: BoundsOut(status=b.status, first=b.first, last=b.last) for s, b in found.items()}
    )
