"""FastAPI app: `uvicorn tickbase.main:app`."""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from tickbase import __version__
from tickbase.api import bars, fx, instruments, quotes, splits, status
from tickbase.auth import configured_apps
from tickbase.queue import app as queue_app

logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:%(message)s")
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Parse APP_KEYS now so a malformed value stops the api at startup.
    apps = configured_apps()
    if not apps:
        logger.warning("APP_KEYS is empty: every authenticated request will get 401")
    else:
        logger.info("Accepting keys for apps: %s", ", ".join(sorted(apps.values())))
    async with queue_app.open_async():
        yield


app = FastAPI(title="Tickbase", version=__version__, lifespan=lifespan)
app.include_router(status.router, prefix="/v1", tags=["status"])
app.include_router(quotes.router, prefix="/v1", tags=["quotes"])
app.include_router(instruments.router, prefix="/v1", tags=["instruments"])
app.include_router(bars.router, prefix="/v1", tags=["bars"])
app.include_router(splits.router, prefix="/v1", tags=["splits"])
app.include_router(fx.router, prefix="/v1", tags=["fx"])
