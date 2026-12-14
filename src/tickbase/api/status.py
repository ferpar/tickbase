"""GET /v1/status: health. Deliberately unauthenticated (see README)."""

import asyncio
import logging
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from tickbase import __version__
from tickbase.queue import app as queue_app

logger = logging.getLogger(__name__)
router = APIRouter()

QUEUE_CHECK_TIMEOUT_SECONDS = 3


class StatusResponse(BaseModel):
    status: Literal["ok", "degraded"]
    version: str
    # ok: the database answers and the queue's tables exist.
    queue: Literal["ok", "unavailable"]


async def _queue_ok() -> bool:
    try:
        return await asyncio.wait_for(
            queue_app.check_connection_async(), QUEUE_CHECK_TIMEOUT_SECONDS
        )
    except Exception:
        logger.warning("Queue check failed", exc_info=True)
        return False


@router.get("/status", response_model=StatusResponse)
async def get_status() -> StatusResponse:
    queue_ok = await _queue_ok()
    return StatusResponse(
        status="ok" if queue_ok else "degraded",
        version=__version__,
        queue="ok" if queue_ok else "unavailable",
    )
