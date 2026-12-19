"""TradingView's symbol search provider (tickbase#24): the resolve logic and
its handling of the live endpoint's quirks (`<em>` highlights, the mandatory
Origin header, 429s), against the stubbed endpoint in `tests/fake_web.py`."""

import httpx
import pytest

from tests.fake_web import FakeWeb
from tickbase import tradingview_search
from tickbase.tradingview_search import ProviderError


@pytest.fixture
def web():
    return FakeWeb()


def tv_client(web):
    return tradingview_search.client(transport=httpx.MockTransport(web.handle))


def resolve(web, symbol, listing_country, currency, instrument_type, exchange_hint):
    with tv_client(web) as client:
        return tradingview_search.resolve(
            client, symbol, listing_country, currency, instrument_type, exchange_hint
        )


def test_search_strips_em_tags_and_reads_fields(web):
    with tv_client(web) as client:
        hits = tradingview_search.search(client, "SAN", exchange="BME")
    assert [h.symbol for h in hits] == ["SAN"]
    hit = hits[0]
    assert hit.source_id == "BME"
    assert hit.country == "ES"
    assert hit.currency == "EUR"
    assert hit.type == "stock"
    assert hit.isin == "ES0113900J37"


def test_search_strips_em_tags_from_the_isin(web):
    # Searching by an ISIN highlights it in the hit's `isin`; the stored ISIN
    # must be the bare code, not `<em>FR0000120321</em>`.
    code, isin = resolve(web, "FR0000120321", "FR", "EUR", "stock", "EURONEXT")
    assert code == "EURONEXT:OR"
    assert isin == "FR0000120321"


def test_search_requires_origin_header(web):
    # The fake handler asserts Origin is present, as the live one requires it
    # (403 otherwise); a bare client without the provider's headers has none.
    with httpx.Client(transport=httpx.MockTransport(FakeWeb().handle)) as client:
        with pytest.raises(Exception):
            tradingview_search.search(client, "SAN")


def test_resolve_picks_the_listing_by_country_and_currency(web):
    # SAN.MC: Spain, EUR, on BME. The search returns SAN on BME/FR/US; country
    # + currency + the BME hint pick the Madrid listing.
    code, isin = resolve(web, "SAN.MC", "ES", "EUR", "stock", "BME")
    assert code == "BME:SAN"
    assert isin == "ES0113900J37"


def test_resolve_uses_us_exchange_hint_for_a_suffixless_symbol(web):
    code, isin = resolve(web, "AAPL", "US", "USD", "stock", "NASDAQ")
    assert code == "NASDAQ:AAPL"
    assert isin == "US0378331005"


def test_resolve_uses_the_hint_to_narrow_to_the_right_venue(web):
    # ASML.AS: the EURONEXT hint narrows the search, and country NL keeps it on
    # the Amsterdam listing even though the ticker also trades on Nasdaq.
    code, isin = resolve(web, "ASML.AS", "NL", "EUR", "stock", "EURONEXT")
    assert code == "EURONEXT:ASML"
    assert isin == "NL0010273215"


def test_resolve_falls_back_to_open_search_when_the_hint_is_wrong(web):
    # A wrong hint pointing at a venue the listing isn't on: the narrowed
    # search has the right country empty, so the open search recovers the
    # Amsterdam listing.
    code, isin = resolve(web, "ASML.AS", "NL", "EUR", "stock", "NASDAQ")
    assert code == "EURONEXT:ASML"
    assert isin == "NL0010273215"


def test_resolve_returns_none_when_no_confident_match(web):
    # SAN on an unknown venue: country filter leaves nothing.
    assert resolve(web, "SAN.MC", "JP", "JPY", "stock", "BME") is None
    # A ticker TradingView has never heard of.
    assert resolve(web, "SANT.MC", "ES", "EUR", "stock", "BME") is None


def test_resolve_returns_none_for_an_ambiguous_country(web):
    # Two ES-listed SANs on the same venue (e.g. share classes) would be
    # ambiguous; add a second BME hit to force the tie and confirm it refuses
    # to guess, leaving the stored value alone.
    web.tv["SAN"].append(FakeWeb._tv_hit("SAN", "BME", "ES", "EUR", "stock", "ES9999999999"))
    assert resolve(web, "SAN.MC", "ES", "EUR", "stock", "BME") is None


def test_resolve_treats_gbp_and_gbx_as_one_currency(web):
    # A pence listing: Yahoo writes GBp, TradingView GBX; the currency tie
    # must still match. Build an LSE hit carrying GBX.
    web.tv["SHEL"] = [FakeWeb._tv_hit("SHEL", "LSE", "GB", "GBX", "stock", "GB00BP6MXD84")]
    code, isin = resolve(web, "SHEL.L", "GB", "GBp", "stock", "LSE")
    assert code == "LSE:SHEL"
    assert isin == "GB00BP6MXD84"


def test_search_retries_on_a_non_2xx_answer(web):
    web.tv_statuses.append(429)
    with tv_client(web) as client:
        with pytest.raises(ProviderError):
            tradingview_search.search(client, "SAN", exchange="BME")


def test_resolve_lets_a_failed_call_propagate(web):
    web.tv_statuses.append(503)
    with pytest.raises(ProviderError):
        resolve(web, "SAN.MC", "ES", "EUR", "stock", "BME")


def test_resolve_finds_a_us_adr_when_the_home_venue_hint_is_wrong(web):
    # A US-listed ADR of a Spanish name: the home-venue hint (BME) narrows to
    # the Madrid listing, but country US has none there; the open search
    # recovers the NYSE ADR.
    code, isin = resolve(web, "SAN", "US", "USD", "stock", "BME")
    assert code == "NYSE:SAN"
    assert isin == "US05964H1059"

def test_resolve_prefers_the_exact_ticker_over_prefix_matches(web):
    # The search matches by prefix: "AMD" also returns other NASDAQ stocks and
    # funds. Only AMD itself counts, so the match is no longer a tie.
    web.tv["AMD"] = [
        FakeWeb._tv_hit("AMD", "NASDAQ", "US", "USD", "stock", "US0079031078"),
        FakeWeb._tv_hit("DOX", "NASDAQ", "US", "USD", "stock", "GB0022569080"),
        FakeWeb._tv_hit("AMDL", "NASDAQ", "US", "USD", "fund", "US38747R7513"),
    ]
    assert resolve(web, "AMD", "US", "USD", "stock", "NASDAQ") == ("NASDAQ:AMD", "US0079031078")


@pytest.mark.parametrize(
    "symbol, tv_symbol, source, country, currency",
    [
        ("BA.L", "BA.", "LSE", "GB", "GBX"),  # TradingView's trailing dot
        ("INVE-B.ST", "INVE_B", "OMXSTO", "SE", "SEK"),  # share-class separator
        ("0857.HK", "857", "HKEX", "HK", "HKD"),  # Hong Kong drops leading zeros
    ],
)
def test_the_exact_ticker_ignores_separators_and_padding(web, symbol, tv_symbol, source, country, currency):
    text = tradingview_search._base(symbol)
    web.tv[text] = [
        FakeWeb._tv_hit(tv_symbol, source, country, currency, "stock", "XX0000000001"),
        FakeWeb._tv_hit(tv_symbol + "X", source, country, currency, "stock", "XX0000000002"),
    ]
    code, isin = resolve(web, symbol, country, currency, "stock", source)
    assert code == f"{source}:{tv_symbol}"
    assert isin == "XX0000000001"


def test_hong_kong_is_searched_without_leading_zeros():
    assert tradingview_search._base("0857.HK") == "857"
    assert tradingview_search._base("000660.KS") == "000660"


def test_without_an_exact_ticker_the_old_tie_rule_still_refuses(web):
    # Two prefix-only hits that score alike: still ambiguous.
    web.tv["BITC"] = [
        FakeWeb._tv_hit("BITC_XAMS", "EURONEXT", "NL", "EUR", "fund", "GB00BLD4ZL17"),
        FakeWeb._tv_hit("BITC-XAMS", "EURONEXT", "NL", "EUR", "fund", "GB00BLD4ZL17"),
    ]
    assert resolve(web, "BITC.AS", "NL", "EUR", "etf", "EURONEXT") is None


def test_an_etf_matches_tradingviews_fund_type(web):
    web.tv["G2X"] = [
        FakeWeb._tv_hit("G2X", "XETR", "DE", "EUR", "fund", "IE00BQQP9F84"),
        FakeWeb._tv_hit("G2XJ", "XETR", "DE", "EUR", "fund", "IE00BQQP9G91"),
    ]
    assert resolve(web, "G2X.DE", "DE", "EUR", "etf", "XETR") == ("XETR:G2X", "IE00BQQP9F84")
