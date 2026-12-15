"""GET /v1/fx/rates: daily FX Rates for many currencies in one call."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from tickbase import fx
from tickbase.auth import CurrentApp

router = APIRouter()

MAX_CURRENCIES_PER_REQUEST = 100


class RateSeriesOut(BaseModel):
    """`rate` (USD per unit of the currency) aligned with `date`, oldest
    first. With `include_prior`, the first entry may be dated before `since`."""

    status: fx.Status
    date: list[date]
    rate: list[float]


class RatesResponse(BaseModel):
    # The last date included, across all currencies but USD; null if none.
    as_of: date | None
    # Every requested currency, case kept (GBp is pence).
    rates: dict[str, RateSeriesOut]


@router.get("/fx/rates", response_model=RatesResponse)
async def get_rates(
    caller: CurrentApp,
    currencies: Annotated[str, Query(description="Comma-separated currency codes, case kept (GBp is pence)")],
    since: date,
    until: date | None = None,
    include_prior: Annotated[
        bool, Query(description="Start each series with its latest rate before `since`, if one is stored")
    ] = False,
):
    """Stored FX Rates only; never calls the provider. A sub-unit currency
    (GBp) is derived from its parent (GBP / 100); USD is 1."""
    codes = list(dict.fromkeys(c.strip() for c in currencies.split(",") if c.strip()))
    bad = [c for c in codes if not fx.is_currency_code(c)]
    if bad:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"not currency codes: {bad}")
    if not codes:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "no currencies")
    if len(codes) > MAX_CURRENCIES_PER_REQUEST:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"At most {MAX_CURRENCIES_PER_REQUEST} currencies per request"
        )
    if until is not None and until < since:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "until is before since")
    result = await run_in_threadpool(fx.query, codes, since, until, include_prior)
    # Built by hand rather than validated through RatesResponse, like
    # bars/query: a long range is many values. The model documents the shape.
    return JSONResponse(
        {
            "as_of": result.as_of.isoformat() if result.as_of else None,
            "rates": {
                currency: {
                    "status": s.status,
                    "date": [d.isoformat() for d in s.dates],
                    "rate": s.rates,
                }
                for currency, s in result.series.items()
            },
        }
    )
