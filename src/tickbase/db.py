"""The SQLAlchemy engine on Tickbase's own Postgres (`DATABASE_URL`).

Created lazily, so importing Tickbase (tests, the CLI) never connects.
Code works on Core connections in "commit as you go" style: each write
commits as soon as it is consistent, so the database is the checkpoint and
no transaction stays open across a network call to the provider.
"""

from sqlalchemy import Engine, create_engine

from tickbase.config import get_settings

_engine: Engine | None = None


def engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = create_engine(
            get_settings().sqlalchemy_url,
            # The api runs a few request threads; the worker one job at a time.
            pool_size=4,
            max_overflow=4,
            pool_pre_ping=True,
        )
    return _engine


def use_engine(new: Engine | None) -> Engine | None:
    """Replace the engine, returning the previous one. For tests."""
    global _engine
    previous, _engine = _engine, new
    return previous
