"""POST /v1/bars/query: Daily Bars for many Symbols in one call."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, HTTPException, status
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


class SeriesOut(BaseModel):
    """One list per requested field, aligned with `date`."""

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
    `adj_close` the split- and dividend-adjusted one (ADR 0002)."""
    if body.until is not None and body.until < body.since:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "until is before since")
    fields = list(dict.fromkeys(body.fields))
    result = await run_in_threadpool(
        bars.query, normalize_symbols(body.symbols), body.since, body.until, fields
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
