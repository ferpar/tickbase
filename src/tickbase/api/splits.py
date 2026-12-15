"""GET /v1/splits: stored Splits for many Symbols in one call."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel

from tickbase import bars, splits
from tickbase.auth import CurrentApp
from tickbase.symbols import normalize_symbols

router = APIRouter()

MAX_SYMBOLS_PER_REQUEST = 500


class SplitOut(BaseModel):
    date: date
    # New shares per old share: 2 for 2-for-1, 0.1 for a 1-for-10 reverse split.
    ratio: float


class SymbolSplitsOut(BaseModel):
    status: bars.Status
    # Oldest first.
    splits: list[SplitOut]


class SplitsResponse(BaseModel):
    # Every requested Symbol (upper-cased, deduplicated).
    splits: dict[str, SymbolSplitsOut]


@router.get("/splits", response_model=SplitsResponse)
def get_splits(
    caller: CurrentApp,
    symbols: Annotated[str, Query(description="Comma-separated Symbols")],
) -> SplitsResponse:
    """Stored Splits only; never calls the provider. They cover each Tracked
    Instrument's stored range (they come with its Daily Bars)."""
    wanted = normalize_symbols(symbols.split(","))
    if len(wanted) > MAX_SYMBOLS_PER_REQUEST:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"At most {MAX_SYMBOLS_PER_REQUEST} symbols per request"
        )
    found = splits.query(wanted)
    return SplitsResponse(
        splits={
            symbol: SymbolSplitsOut(
                status=s.status, splits=[SplitOut(date=x.date, ratio=x.ratio) for x in s.splits]
            )
            for symbol, s in found.items()
        }
    )
