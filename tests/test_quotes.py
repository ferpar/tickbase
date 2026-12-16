import pytest

from tickbase import quotes
from tickbase.quotes import Quote, QuoteError, get_quotes, normalize_symbols


def test_prices_known_symbols_with_currency(yahoo):
    result = get_quotes(["SAN.MC", "^GSPC"])
    assert result == {
        "SAN.MC": Quote(price=4.512, currency="EUR"),
        "^GSPC": Quote(price=6050.25, currency="USD"),
    }


def test_reports_unpriceable_symbols_per_symbol(yahoo):
    result = get_quotes(["AAPL", "NOPE", "HALTED"])
    assert result["AAPL"] == Quote(price=231.5, currency="USD")
    assert result["NOPE"] == QuoteError("no_price")
    assert result["HALTED"] == QuoteError("no_price")


def test_single_symbol_multiindex_frame_is_priced(yahoo):
    # Regression: yfinance 1.6.0 returns MultiIndex columns for one Symbol too.
    assert get_quotes(["aapl"]) == {"AAPL": Quote(price=231.5, currency="USD")}
    assert get_quotes(["NOPE2"]) == {"NOPE2": QuoteError("no_price")}


def test_single_uncached_symbol_after_cache_hits_is_priced(yahoo):
    get_quotes(["AAPL"])
    result = get_quotes(["AAPL", "SAN.MC"])
    assert yahoo.download_calls[-1] == ["SAN.MC"]
    assert result["SAN.MC"] == Quote(price=4.512, currency="EUR")


def test_single_symbol_flat_frame_is_priced(yahoo):
    yahoo.flat_single = True
    assert get_quotes(["AAPL"]) == {"AAPL": Quote(price=231.5, currency="USD")}


def test_download_failure_is_reported_as_fetch_failed(yahoo):
    yahoo.download_error = RuntimeError("yahoo down")
    assert get_quotes(["AAPL", "SAN.MC"]) == {
        "AAPL": QuoteError("fetch_failed"),
        "SAN.MC": QuoteError("fetch_failed"),
    }


def test_repeat_within_ttl_is_served_from_cache(yahoo):
    get_quotes(["AAPL", "SAN.MC"])
    get_quotes(["SAN.MC", "AAPL"])
    assert len(yahoo.download_calls) == 1


def test_only_misses_are_fetched(yahoo):
    get_quotes(["AAPL"])
    get_quotes(["AAPL", "SAN.MC"])
    assert yahoo.download_calls == [["AAPL"], ["SAN.MC"]]


def test_errors_are_not_cached(yahoo):
    get_quotes(["NOPE"])
    get_quotes(["NOPE"])
    assert yahoo.download_calls == [["NOPE"], ["NOPE"]]


def test_cache_expires_after_ttl(yahoo, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(quotes.time, "monotonic", lambda: now[0])
    get_quotes(["AAPL"])
    now[0] += quotes.QUOTE_CACHE_TTL_SECONDS - 1
    get_quotes(["AAPL"])
    assert len(yahoo.download_calls) == 1
    now[0] += 2
    get_quotes(["AAPL"])
    assert len(yahoo.download_calls) == 2


def test_currency_is_cached_longer_than_quotes(yahoo, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(quotes.time, "monotonic", lambda: now[0])
    get_quotes(["AAPL"])
    now[0] += quotes.QUOTE_CACHE_TTL_SECONDS + 1
    get_quotes(["AAPL"])
    assert len(yahoo.download_calls) == 2
    assert yahoo.currency_calls == ["AAPL"]


def test_large_requests_are_chunked(yahoo, monkeypatch):
    monkeypatch.setattr(quotes, "QUOTE_CHUNK_SIZE", 2)
    result = get_quotes(["AAPL", "SAN.MC", "^GSPC", "NOPE", "HALTED"])
    assert [len(c) for c in yahoo.download_calls] == [2, 2, 1]
    assert list(result) == ["AAPL", "SAN.MC", "^GSPC", "NOPE", "HALTED"]


def test_missing_currency_still_returns_price(yahoo):
    yahoo.prices["XYZ"] = 10.0
    assert get_quotes(["XYZ"]) == {"XYZ": Quote(price=10.0, currency=None)}


@pytest.mark.parametrize(
    "raw, expected",
    [
        ([" aapl ", "AAPL", "san.mc", ""], ["AAPL", "SAN.MC"]),
        ([], []),
    ],
)
def test_normalize_symbols(raw, expected):
    assert normalize_symbols(raw) == expected


def test_concurrent_requests_download_one_at_a_time(yahoo):
    import threading
    import time

    in_flight = 0
    peak = 0
    count_lock = threading.Lock()
    download = yahoo.download

    def slow_download(tickers, **kwargs):
        nonlocal in_flight, peak
        with count_lock:
            in_flight += 1
            peak = max(peak, in_flight)
        time.sleep(0.05)
        with count_lock:
            in_flight -= 1
        return download(tickers, **kwargs)

    yahoo.download = slow_download
    batches = [["AAPL"], ["SAN.MC"], ["^GSPC"], ["NOPE"]]
    results: list[dict] = [{}] * len(batches)

    def ask(i: int) -> None:
        results[i] = get_quotes(batches[i])

    threads = [threading.Thread(target=ask, args=(i,)) for i in range(len(batches))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert peak == 1
    assert results[0] == {"AAPL": Quote(price=231.5, currency="USD")}
    assert results[3] == {"NOPE": QuoteError("no_price")}
