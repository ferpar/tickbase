"""The OpenFIGI cross-check client (tickbase#17): batching, the free rate
limit, the api key, and each kind of answer. Stubbed, no network; a fake
clock instead of sleeping."""

import httpx
import pytest

from tests.fake_web import FakeWeb
from tickbase.openfigi import FigiError, Job, OpenFigi


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def clock():
    return FakeClock()


def figi(web, clock, api_key=None):
    return OpenFigi(web.client(), api_key=api_key, clock=clock, sleep=clock.sleep)


def test_tickers_for_each_job_in_order(clock):
    web = FakeWeb()
    web.figi_job_errors.add(("XX0000000000", "FP"))
    results = figi(web, clock).map([
        Job("FR0000121014", "FP"), Job("US0378331005", "FP"), Job("XX0000000000", "FP"), Job("DE0007164600", "GR"),
    ])
    assert results == [
        {"MC"},
        FigiError("not_found", "No identifier found."),
        FigiError("failed", "Invalid idValue."),
        {"SAP"},
    ]
    assert web.figi_requests == [[
        {"idType": "ID_ISIN", "idValue": "FR0000121014", "exchCode": "FP"},
        {"idType": "ID_ISIN", "idValue": "US0378331005", "exchCode": "FP"},
        {"idType": "ID_ISIN", "idValue": "XX0000000000", "exchCode": "FP"},
        {"idType": "ID_ISIN", "idValue": "DE0007164600", "exchCode": "GR"},
    ]]
    assert "x-openfigi-apikey" not in web.requests[0].headers


def test_without_a_key_25_requests_a_minute_of_10_jobs(clock):
    web = FakeWeb()
    stamps: list[float] = []
    handle = web.handle

    def stamped(request):
        stamps.append(clock.now)
        return handle(request)

    web.handle = stamped
    jobs = [Job("FR0000121014", "FP")] * 95
    results = figi(web, clock).map(jobs)
    assert len(results) == 95 and all(r == {"MC"} for r in results)
    assert [len(batch) for batch in web.figi_requests] == [10] * 9 + [5]
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert min(gaps) >= 60 / 25
    # Any 60 s holds at most 25 requests.
    assert all(sum(1 for s in stamps if t <= s < t + 60) <= 25 for t in stamps)


def test_with_a_key_100_jobs_a_request_and_the_key_is_sent(clock):
    web = FakeWeb()
    jobs = [Job("FR0000121014", "FP")] * 150
    figi(web, clock, api_key="secret").map(jobs)
    assert [len(batch) for batch in web.figi_requests] == [100, 50]
    assert all(r.headers["x-openfigi-apikey"] == "secret" for r in web.requests)
    assert max(clock.slept, default=0) <= 0.25
    assert sum(clock.slept) < 1  # 25 requests every 6 s


def test_a_rate_limited_request_waits_for_the_reset_and_retries(clock):
    web = FakeWeb()
    web.figi_statuses = [429]
    assert figi(web, clock).map([Job("FR0000121014", "FP")]) == [{"MC"}]
    assert len(web.figi_requests) == 2
    assert 7 in clock.slept  # the answer's ratelimit-reset


def test_a_failing_request_fails_its_jobs_only(clock):
    web = FakeWeb()
    web.figi_statuses = [500]
    jobs = [Job("FR0000121014", "FP")] * 12
    results = figi(web, clock).map(jobs)
    assert all(isinstance(r, FigiError) and r.code == "failed" for r in results[:10])
    assert results[10:] == [{"MC"}, {"MC"}]


def test_rate_limited_too_often_fails_the_jobs(clock):
    web = FakeWeb()
    web.figi_statuses = [429] * 10
    results = figi(web, clock).map([Job("FR0000121014", "FP")])
    assert isinstance(results[0], FigiError) and results[0].code == "failed"


def test_an_unreachable_service_fails_the_jobs(clock):
    def down(request):
        raise httpx.ConnectError("down")

    client = OpenFigi(httpx.Client(transport=httpx.MockTransport(down)), api_key=None, clock=clock, sleep=clock.sleep)
    [result] = client.map([Job("FR0000121014", "FP")])
    assert isinstance(result, FigiError) and result.code == "failed"
