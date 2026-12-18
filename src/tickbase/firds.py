"""ESMA FIRDS as an ISIN source for Spanish listings (`.MC`; ADR 0002 as
amended, tickbase#21).

BME publishes no source Tickbase may use (its website's terms forbid
reproduction and call the site's information not official), so Spanish ISINs
come from FIRDS, the EU regulator's Financial Instruments Reference Data
System. Its reuse is authorised provided the source is acknowledged (the
ESMA registers' legal notice); the README credits it.

What is read: the latest weekly full file of equities (`FULINS_E_<date>_
NNofMM.zip`, about 12 MB zipped, 370 MB of XML once unzipped, streamed),
found through ESMA's documented file index. Of its records, those admitted
on a BME venue (`BME_MICS`) whose trading hasn't ended: ISIN and full name.

FIRDS has no ticker. So OpenFIGI (the ISIN on BME's exchange code, `SM`) is
the matcher here, not an independent cross-check, and the independent check
is the name: FIRDS's full name and the Instrument's stored (Yahoo) name must
agree (`same_name`). See `tickbase.isins`.
"""

from __future__ import annotations

import io
import re
import unicodedata
import zipfile
from dataclasses import dataclass
from datetime import date
from xml.etree.ElementTree import ParseError, iterparse

import httpx

from tickbase.listings import SourceError

FILES_INDEX_URL = "https://registers.esma.europa.eu/solr/esma_registers_firds_files/select"
DOWNLOAD_TIMEOUT_SECONDS = 120
# BME's venues: Madrid (where the continuous market's shares are admitted),
# Barcelona, Bilbao, Valencia and BME Growth.
BME_MICS = frozenset({"XMAD", "XBAR", "XBIL", "XVAL", "MABX"})
# OpenFIGI's (Bloomberg's) exchange code for BME, and Yahoo's suffix.
EXCH_CODE = "SM"
SUFFIX = "MC"

_NS = "{urn:iso:std:iso:20022:tech:xsd:auth.017.001.02}"
_RECORD = f"{_NS}RefData"
_ISIN = f"{_NS}FinInstrmGnlAttrbts/{_NS}Id"
_NAME = f"{_NS}FinInstrmGnlAttrbts/{_NS}FullNm"
_VENUE = f"{_NS}TradgVnRltdAttrbts/{_NS}Id"
_TERMINATION = f"{_NS}TradgVnRltdAttrbts/{_NS}TermntnDt"
_PART = re.compile(r"_(\d+)of(\d+)\.zip$")


@dataclass(frozen=True)
class FirdsShare:
    isin: str
    name: str  # FIRDS's full name
    mic: str


def latest_equity_files(client: httpx.Client) -> list[str]:
    """The download links of the latest complete week of FULINS_E files."""
    response = client.get(
        FILES_INDEX_URL,
        params={
            "q": "file_name:FULINS_E_*",
            "fl": "file_name,publication_date,download_link",
            "sort": "publication_date desc",
            "rows": "50",
            "wt": "json",
        },
        timeout=DOWNLOAD_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    try:
        docs = response.json()["response"]["docs"]
    except (ValueError, KeyError, TypeError) as exc:
        raise SourceError(f"unexpected FIRDS file index answer: {exc}") from exc
    if not docs:
        raise SourceError("the FIRDS file index lists no FULINS_E file")
    latest = max(d["publication_date"] for d in docs)
    week = sorted((d for d in docs if d["publication_date"] == latest), key=lambda d: d["file_name"])
    parts = [_PART.search(d["file_name"]) for d in week]
    if any(p is None for p in parts):
        raise SourceError(f"unexpected FIRDS file names: {[d['file_name'] for d in week]}")
    total = int(parts[0].group(2))
    if sorted(int(p.group(1)) for p in parts) != list(range(1, total + 1)):
        raise SourceError(f"FIRDS equities files of {latest}: {len(week)} of {total} parts listed")
    return [d["download_link"] for d in week]


def parse(zipped: bytes, today: date) -> list[FirdsShare]:
    """The shares one FULINS file lists on a BME venue, trading on `today`.
    Streamed: the XML is never held whole. A file that isn't a FULINS zip, or
    holds no records at all, raises SourceError."""
    shares = []
    records = 0
    try:
        with zipfile.ZipFile(io.BytesIO(zipped)) as archive:
            names = [n for n in archive.namelist() if n.lower().endswith(".xml")]
            if len(names) != 1:
                raise SourceError(f"expected one XML file in the zip, found {names}")
            with archive.open(names[0]) as xml:
                for _, element in iterparse(xml, events=("end",)):
                    if element.tag != _RECORD:
                        continue
                    records += 1
                    mic = element.findtext(_VENUE)
                    if mic in BME_MICS and _trading(element.findtext(_TERMINATION), today):
                        isin, name = element.findtext(_ISIN), element.findtext(_NAME)
                        if isin and name:
                            shares.append(FirdsShare(isin.strip().upper(), name.strip(), mic))
                    element.clear()
    except (zipfile.BadZipFile, ParseError) as exc:
        raise SourceError(f"not a FIRDS file: {exc}") from exc
    if records == 0:
        raise SourceError("no RefData records: not a FULINS file (format changed?)")
    return shares


def _trading(termination: str | None, today: date) -> bool:
    # A share still trading has none, or a far-off one (9999-12-31).
    return termination is None or date.fromisoformat(termination[:10]) > today


def fetch(client: httpx.Client, today: date) -> list[FirdsShare]:
    """Every share on a BME venue in the latest FULINS_E files, once per
    ISIN (a share admitted on several BME venues keeps its first record)."""
    shares: dict[str, FirdsShare] = {}
    for url in latest_equity_files(client):
        response = client.get(url, timeout=DOWNLOAD_TIMEOUT_SECONDS, follow_redirects=True)
        response.raise_for_status()
        for share in parse(response.content, today):
            shares.setdefault(share.isin, share)
    return list(shares.values())


# --- matching -------------------------------------------------------------------

# Legal forms and filler that don't tell companies apart.
_IGNORED = frozenset({
    "sa", "sau", "sl", "sme", "socimi", "se", "nv", "plc", "ag", "spa", "inc", "ltd", "corp",
    "acciones", "accion", "clase", "class", "serie", "series", "the",
})


# A word cut short (Yahoo cuts short names at 30 characters and turns some
# non-ASCII letters into "...") still matches a longer one it begins, from
# this many letters.
_MIN_PREFIX = 4


def _tokens(name: str) -> frozenset[str]:
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    # One-letter fragments ("S.A." → s, a; "DISE...O" → dise, o) say nothing.
    return frozenset(t for t in re.split(r"[^a-z0-9]+", plain) if len(t) > 1 and t not in _IGNORED)


def _within(words: frozenset[str], other: frozenset[str]) -> bool:
    """Every word is one of `other`'s, or begins one (from `_MIN_PREFIX` letters)."""
    return all(w in other or (len(w) >= _MIN_PREFIX and any(o.startswith(w) for o in other)) for w in words)


def same_name(firds_name: str, stored_name: str | None) -> bool:
    """Whether FIRDS's name and the stored name name the same company: ignoring
    case, accents, punctuation and legal forms, one's words are all among the
    other's ("ACCIONES IBERDROLA" and "Iberdrola, S.A."; "INDUSTRIA DE DISEÑO
    TEXTIL S.A. INDITEX-" and Yahoo's "INDUSTRIA DE DISE...O TEXTIL S."). A
    word cut short counts if it begins one of the other's."""
    if not stored_name:
        return False
    a, b = _tokens(firds_name), _tokens(stored_name)
    return bool(a) and bool(b) and (_within(a, b) or _within(b, a))


def ticker_key(ticker: str) -> str:
    """A ticker without separators, so OpenFIGI's `GRF/P` meets Yahoo's
    `GRF-P`."""
    return re.sub(r"[^A-Z0-9]", "", ticker.upper())
