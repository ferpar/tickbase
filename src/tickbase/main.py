"""FastAPI app: `uvicorn tickbase.main:app`."""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from tickbase import __version__
from tickbase.api import bars, fx, instruments, quotes, splits, status
from tickbase.auth import configured_apps
from tickbase.config import get_settings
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


def create_app(docs_enabled: bool) -> FastAPI:
    """The api. `docs_enabled` serves /docs, /redoc and /openapi.json
    (`DOCS_ENABLED`); otherwise they are 404."""
    docs = {} if docs_enabled else {"docs_url": None, "redoc_url": None, "openapi_url": None}
    app = FastAPI(title="Tickbase", version=__version__, lifespan=lifespan, **docs)
    for router, tag in (
        (status.router, "status"),
        (quotes.router, "quotes"),
        (instruments.router, "instruments"),
        (bars.router, "bars"),
        (splits.router, "splits"),
        (fx.router, "fx"),
    ):
        app.include_router(router, prefix="/v1", tags=[tag])
    return app


app = create_app(get_settings().docs_enabled)
