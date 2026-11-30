from datetime import timezone

import pytest

from config import ConfigError, load_settings, parse_max_file_size_mb


def test_minimal_settings_use_defaults():
    s = load_settings({"BOT_TOKEN": "123:abc"})
    assert s.bot_token == "123:abc"
    assert s.allowed_users == frozenset()
    assert s.max_file_size_mb == 1900
    assert s.max_file_size_bytes == 1900 * 1024 * 1024
    assert s.max_concurrent_downloads == 2
    assert str(s.display_tz) == "Asia/Riyadh"


def test_full_settings():
    s = load_settings(
        {
            "BOT_TOKEN": " 123:abc ",
            "ALLOWED_USERS": "1, 22 ,,333",
            "MAX_FILE_SIZE_MB": "500",
            "MAX_CONCURRENT_DOWNLOADS": "4",
            "LOCAL_API_URL": "http://telegram-bot-api:8081/",
            "TZ": "UTC",
        }
    )
    assert s.bot_token == "123:abc"
    assert s.allowed_users == frozenset({1, 22, 333})
    assert s.max_file_size_mb == 500
    assert s.max_concurrent_downloads == 4
    assert s.local_api_url == "http://telegram-bot-api:8081"


def test_missing_token():
    with pytest.raises(ConfigError, match="BOT_TOKEN"):
        load_settings({})


@pytest.mark.parametrize("value", ["abc", "12,x", "-5"])
def test_bad_allowed_users(value):
    with pytest.raises(ConfigError, match="ALLOWED_USERS"):
        load_settings({"BOT_TOKEN": "t", "ALLOWED_USERS": value})


@pytest.mark.parametrize("value", ["0", "2001", "lots", "1.5"])
def test_bad_max_file_size(value):
    with pytest.raises(ConfigError, match="MAX_FILE_SIZE_MB"):
        load_settings({"BOT_TOKEN": "t", "MAX_FILE_SIZE_MB": value})


def test_max_file_size_upper_bound_allowed():
    assert parse_max_file_size_mb({"MAX_FILE_SIZE_MB": "2000"}) == 2000


@pytest.mark.parametrize("value", ["0", "11", "x"])
def test_bad_concurrency(value):
    with pytest.raises(ConfigError, match="MAX_CONCURRENT_DOWNLOADS"):
        load_settings({"BOT_TOKEN": "t", "MAX_CONCURRENT_DOWNLOADS": value})


def test_bad_local_api_url():
    with pytest.raises(ConfigError, match="LOCAL_API_URL"):
        load_settings({"BOT_TOKEN": "t", "LOCAL_API_URL": "telegram-bot-api:8081"})


def test_unknown_timezone_falls_back_to_utc():
    s = load_settings({"BOT_TOKEN": "t", "TZ": "Not/AZone"})
    assert s.display_tz is timezone.utc


def test_redacting_formatter(monkeypatch):
    import logging

    from config import RedactingFormatter

    token = "123456:ABCdefGHIjklMNOpqrSTUvwxYZ012345678"
    monkeypatch.setenv("BOT_TOKEN", f" {token} ")
    record = logging.LogRecord("t", logging.ERROR, __file__, 1, f"GET /bot{token}/getMe", None, None)
    out = RedactingFormatter("%(message)s").format(record)
    assert token not in out
    assert "<BOT_TOKEN_REDACTED>" in out


def test_redacting_formatter_ignores_tiny_token(monkeypatch):
    import logging

    from config import RedactingFormatter

    monkeypatch.setenv("BOT_TOKEN", "x")
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "max xyz", None, None)
    assert RedactingFormatter("%(message)s").format(record) == "max xyz"
