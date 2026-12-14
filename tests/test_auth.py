import pytest

from tickbase.auth import AppKeysConfigError, hash_key, identify_app, parse_app_keys


def test_parse_and_identify():
    apps = parse_app_keys(f"asistrader:{hash_key('k1')}, portfolio:{hash_key('k2')}")
    assert identify_app("k1", apps) == "asistrader"
    assert identify_app("k2", apps) == "portfolio"
    assert identify_app("k3", apps) is None
    assert identify_app(None, apps) is None
    assert identify_app("", apps) is None


def test_empty_config_accepts_no_key():
    assert parse_app_keys("") == {}
    assert identify_app("anything", parse_app_keys("")) is None


def test_digest_is_case_insensitive():
    apps = parse_app_keys(f"asistrader:{hash_key('k1').upper()}")
    assert identify_app("k1", apps) == "asistrader"


@pytest.mark.parametrize(
    "raw",
    [
        "asistrader",  # no digest
        ":" + "a" * 64,  # no name
        "asistrader:plain-text-key",  # key instead of hash
        "asistrader:" + "g" * 64,  # not hex
        f"a:{'b' * 64},c:{'b' * 64}",  # same key twice
    ],
)
def test_malformed_config_is_rejected(raw):
    with pytest.raises(AppKeysConfigError):
        parse_app_keys(raw)
