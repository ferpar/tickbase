"""Symbol normalization, shared by every endpoint that takes Symbols."""


def normalize_symbols(symbols: list[str]) -> list[str]:
    """Upper-case, strip, drop blanks and duplicates, keep order."""
    seen: dict[str, None] = {}
    for s in symbols:
        s = s.strip().upper()
        if s:
            seen.setdefault(s, None)
    return list(seen)
