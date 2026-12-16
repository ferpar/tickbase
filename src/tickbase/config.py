"""Settings, read from the environment."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Plain libpq URL (postgresql://user:pass@host:port/db). psycopg and the
    # procrastinate connector take it as-is; Alembic gets the SQLAlchemy
    # spelling via `sqlalchemy_url`.
    database_url: str = "postgresql://tickbase:tickbase@localhost:5433/tickbase"

    # Comma-separated `name:sha256hex` pairs, one per App. See tickbase.auth.
    app_keys: str = ""

    # Serve the interactive API docs (/docs, /redoc, /openapi.json). Off by
    # default: the api is public, and its shape is no one else's business.
    # docker-compose.dev.yml turns it on.
    docs_enabled: bool = False

    @property
    def sqlalchemy_url(self) -> str:
        return to_sqlalchemy_url(self.database_url)


def to_sqlalchemy_url(url: str) -> str:
    """Point a libpq URL at SQLAlchemy's psycopg (v3) driver."""
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


@lru_cache
def get_settings() -> Settings:
    return Settings()
