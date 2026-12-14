"""POST /v1/quotes."""

from fastapi import APIRouter
from pydantic import BaseModel, Field

from tickbase.auth import CurrentApp
from tickbase.quotes import ErrorCode, Quote, get_quotes

router = APIRouter()

MAX_SYMBOLS_PER_REQUEST = 500


class QuotesRequest(BaseModel):
    symbols: list[str] = Field(max_length=MAX_SYMBOLS_PER_REQUEST)


class QuoteOut(BaseModel):
    price: float
    currency: str | None


class QuoteErrorOut(BaseModel):
    # no_price: Yahoo returned no price (unknown, delisted or not yet traded).
    # fetch_failed: the request to Yahoo failed; retrying may help.
    error: ErrorCode


class QuotesResponse(BaseModel):
    """Every requested Symbol (upper-cased, deduplicated) appears in exactly
    one of `quotes` or `errors`."""

    quotes: dict[str, QuoteOut]
    errors: dict[str, QuoteErrorOut]


@router.post("/quotes", response_model=QuotesResponse)
def post_quotes(body: QuotesRequest, caller: CurrentApp) -> QuotesResponse:
    # Sync def: yfinance blocks, so FastAPI runs this on its threadpool.
    quotes: dict[str, QuoteOut] = {}
    errors: dict[str, QuoteErrorOut] = {}
    for symbol, result in get_quotes(body.symbols).items():
        if isinstance(result, Quote):
            quotes[symbol] = QuoteOut(price=result.price, currency=result.currency)
        else:
            errors[symbol] = QuoteErrorOut(error=result.code)
    return QuotesResponse(quotes=quotes, errors=errors)
