"""App keys: who may call Tickbase.

Each App gets one random key. Tickbase never stores the key itself, only its
SHA-256 hex digest, configured as `APP_KEYS=asistrader:<sha256>,portfolio:<sha256>`.
An App sends its key in the `X-App-Key` header on every request.

SHA-256 rather than bcrypt: the keys are 256-bit random tokens, not
passwords, so there is nothing to brute-force and a slow hash would only add
latency to every request.

Generate a key and its config entry with `python -m tickbase.auth <app-name>`.
"""

import hashlib
import hmac
import secrets
import sys
from functools import lru_cache
from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import APIKeyHeader

from tickbase.config import get_settings

APP_KEY_HEADER = "X-App-Key"

_header = APIKeyHeader(name=APP_KEY_HEADER, auto_error=False)


class AppKeysConfigError(ValueError):
    """APP_KEYS is malformed."""


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def parse_app_keys(raw: str) -> dict[str, str]:
    """Parse `name:sha256hex,...` into {digest: name}.

    Raises AppKeysConfigError on anything malformed, so a typo fails loudly at
    startup instead of silently locking an App out.
    """
    by_digest: dict[str, str] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        name, sep, digest = entry.partition(":")
        name, digest = name.strip(), digest.strip().lower()
        if not sep or not name:
            raise AppKeysConfigError(f"APP_KEYS entry {entry!r} is not name:sha256hex")
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise AppKeysConfigError(
                f"APP_KEYS entry for {name!r} is not a SHA-256 hex digest "
                "(store the hash, not the key)"
            )
        if digest in by_digest:
            raise AppKeysConfigError(f"APP_KEYS has the same key for {by_digest[digest]!r} and {name!r}")
        by_digest[digest] = name
    return by_digest


@lru_cache
def configured_apps() -> dict[str, str]:
    return parse_app_keys(get_settings().app_keys)


def identify_app(key: str | None, apps: dict[str, str]) -> str | None:
    """Return the App name a key belongs to, or None."""
    if not key:
        return None
    digest = hash_key(key)
    match = None
    # Compare against every digest in constant time; don't short-circuit.
    for known, name in apps.items():
        if hmac.compare_digest(digest, known):
            match = name
    return match


def require_app(key: Annotated[str | None, Depends(_header)]) -> str:
    """FastAPI dependency: the calling App's name, or 401."""
    app = identify_app(key, configured_apps())
    if app is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid app key",
            headers={"WWW-Authenticate": APP_KEY_HEADER},
        )
    return app


CurrentApp = Annotated[str, Depends(require_app)]


def optional_app(key: Annotated[str | None, Depends(_header)]) -> str | None:
    """FastAPI dependency for open routes that show more to Apps: the calling
    App's name, or None for a missing or unknown key (never 401)."""
    return identify_app(key, configured_apps())


OptionalApp = Annotated[str | None, Depends(optional_app)]


def _main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m tickbase.auth <app-name>", file=sys.stderr)
        return 2
    name = argv[0]
    key = secrets.token_urlsafe(32)
    print(f"App key for {name} (give this to the App; it is shown only once):")
    print(f"  {key}")
    print("APP_KEYS entry for Tickbase:")
    print(f"  {name}:{hash_key(key)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
