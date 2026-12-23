"""POST /v1/quotes."""

import asyncio
import logging
from datetime import datetime

from fastapi import APIRouter
from pydantic import BaseModel, Field

from tickbase import tasks
from tickbase.auth import CurrentApp
from tickbase.quotes import ErrorCode, Quote, lookup

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_SYMBOLS_PER_REQUEST = 500


class QuotesRequest(BaseModel):
    symbols: list[str] = Field(max_length=MAX_SYMBOLS_PER_REQUEST)


class QuoteOut(BaseModel):
    price: float
    currency: str | None
    # When Tickbase took this Quote from Yahoo (UTC). Quotes are refreshed
    # hourly on weekdays, so it is usually under an hour old.
    as_of: datetime


class QuoteErrorOut(BaseModel):
    # no_price: Yahoo had no price when last asked (unknown, delisted or not
    # yet traded).
    # pending: no Quote is stored yet; a refresh is queued, ask again shortly.
    error: ErrorCode


class QuotesResponse(BaseModel):
    """Every requested Symbol (upper-cased, deduplicated) appears in exactly
    one of `quotes` or `errors`."""

    quotes: dict[str, QuoteOut]
    errors: dict[str, QuoteErrorOut]


@router.post("/quotes", response_model=QuotesResponse)
async def post_quotes(body: QuotesRequest, caller: CurrentApp) -> QuotesResponse:
    """The stored Quote of each Symbol (ADR 0003): never fetched while the
    request waits. A Symbol that needs one (no stored Quote yet, or an
    untracked one last checked an hour or more ago) gets a one-off refresh
    queued, once per Symbol however often it is asked for. Async route: jobs
    are deferred on the event loop, the read runs in a thread."""
    found = await asyncio.to_thread(lookup, body.symbols)
    for symbol in found.to_refresh:
        try:
            await tasks.queue_quote_refresh(symbol)
        except Exception:
            # The answer doesn't depend on it: the next request queues it.
            logger.exception("Couldn't queue a Quote refresh of %s", symbol)
    quotes: dict[str, QuoteOut] = {}
    errors: dict[str, QuoteErrorOut] = {}
    for symbol, result in found.results.items():
        if isinstance(result, Quote):
            quotes[symbol] = QuoteOut(price=result.price, currency=result.currency, as_of=result.as_of)
        else:
            errors[symbol] = QuoteErrorOut(error=result.code)
    return QuotesResponse(quotes=quotes, errors=errors)
