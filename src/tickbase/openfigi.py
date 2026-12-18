"""OpenFIGI's mapping api, to cross-check an ISIN found in a listing file
(ADR 0002, tickbase#17): mapping the ISIN on the venue's exchange code must
give back the ticker the file lists. OpenFIGI never returns ISINs, so it
only confirms.

Within OpenFIGI's free limits: without an api key 25 requests a minute of
at most 10 jobs each; with one (`OPENFIGI_API_KEY`) 25 requests every 6
seconds of at most 100 jobs. Requests are spaced evenly, a little wider than that,
and a rate-limited answer (429) waits for the limit's reset and retries.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import httpx

URL = "https://api.openfigi.com/v3/mapping"
REQUEST_TIMEOUT_SECONDS = 30
# Jobs per request, and seconds between requests: a little wider than the
# limits (2.4 s, 0.24 s), so network jitter never crosses them.
WITHOUT_KEY = (10, 2.5)
WITH_KEY = (100, 0.25)
# Retries of a rate-limited request before its jobs count as failed.
RATE_LIMITED_RETRIES = 3
DEFAULT_RESET_SECONDS = 60.0


@dataclass(frozen=True)
class Job:
    isin: str
    exch_code: str


@dataclass(frozen=True)
class FigiError:
    # not_found: OpenFIGI knows no such ISIN on that exchange. failed: the
    # request or the job failed; a later run may do better.
    code: Literal["not_found", "failed"]
    detail: str


# The tickers OpenFIGI maps a job to, or why it didn't.
Result = set[str] | FigiError


class OpenFigi:
    def __init__(
        self,
        client: httpx.Client,
        api_key: str | None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._client = client
        self._headers = {"X-OPENFIGI-APIKEY": api_key} if api_key else {}
        self.batch_size, self.interval = WITH_KEY if api_key else WITHOUT_KEY
        self._clock = clock
        self._sleep = sleep
        self._last_request: float | None = None

    def map(self, jobs: list[Job]) -> list[Result]:
        """Each job's Result, in order."""
        results: list[Result] = []
        for start in range(0, len(jobs), self.batch_size):
            results.extend(self._batch(jobs[start : start + self.batch_size]))
        return results

    def _wait_turn(self) -> None:
        if self._last_request is not None:
            wait = self._last_request + self.interval - self._clock()
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

    def _batch(self, batch: list[Job]) -> list[Result]:
        body = [{"idType": "ID_ISIN", "idValue": j.isin, "exchCode": j.exch_code} for j in batch]
        for _ in range(RATE_LIMITED_RETRIES + 1):
            self._wait_turn()
            try:
                response = self._client.post(URL, json=body, headers=self._headers, timeout=REQUEST_TIMEOUT_SECONDS)
            except httpx.HTTPError as exc:
                return [FigiError("failed", f"{type(exc).__name__}: {exc}")] * len(batch)
            if response.status_code == 429:
                self._sleep(_reset_seconds(response))
                continue
            if response.status_code != 200:
                return [FigiError("failed", f"HTTP {response.status_code}")] * len(batch)
            answers = response.json()
            if not isinstance(answers, list) or len(answers) != len(batch):
                return [FigiError("failed", "unexpected answer")] * len(batch)
            return [_result(answer) for answer in answers]
        return [FigiError("failed", "rate limited")] * len(batch)


def _reset_seconds(response: httpx.Response) -> float:
    try:
        return max(1.0, float(response.headers.get("ratelimit-reset", DEFAULT_RESET_SECONDS)))
    except ValueError:
        return DEFAULT_RESET_SECONDS


def _result(answer: dict) -> Result:
    if "data" in answer:
        tickers = {d["ticker"] for d in answer["data"] if d.get("ticker")}
        return tickers if tickers else FigiError("not_found", "no ticker")
    if "warning" in answer:
        return FigiError("not_found", str(answer["warning"]))
    return FigiError("failed", str(answer.get("error", answer)))
