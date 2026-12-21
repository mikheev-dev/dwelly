from datetime import UTC, datetime
from pathlib import Path

import pytest

from dwelly.config import ConfigError, MockSettings, Settings


def test_settings_requires_base_url() -> None:
    with pytest.raises(ConfigError, match="BASE_URL"):
        Settings.from_env({"API_KEY": "k"})


def test_settings_requires_api_key() -> None:
    with pytest.raises(ConfigError, match="API_KEY"):
        Settings.from_env({"BASE_URL": "http://x"})


def test_settings_defaults_and_trailing_slash_stripped() -> None:
    settings = Settings.from_env({"BASE_URL": "http://x/api/", "API_KEY": "k"})
    assert settings.base_url == "http://x/api"
    assert settings.api_key == "k"
    assert settings.state_dir == Path(".state")
    assert settings.log_level == "INFO"


def test_settings_overrides() -> None:
    settings = Settings.from_env(
        {
            "BASE_URL": "http://x",
            "API_KEY": "k",
            "DWELLY_STATE_DIR": "/tmp/s",
            "LOG_LEVEL": "DEBUG",
        }
    )
    assert settings.state_dir == Path("/tmp/s")
    assert settings.log_level == "DEBUG"


def test_settings_repr_hides_api_key() -> None:
    settings = Settings.from_env({"BASE_URL": "http://x", "API_KEY": "secret-key"})
    assert "secret-key" not in repr(settings)


def test_mock_settings_defaults() -> None:
    settings = MockSettings.from_env({})
    assert settings.host == "127.0.0.1"
    assert settings.port == 8090
    assert settings.api_key == "mocked"
    assert settings.control_key == "mock-control"
    assert settings.time_factor == 20.0
    assert settings.start == datetime(2026, 4, 13, 9, 0, tzinfo=UTC)
    assert settings.state_dir == Path(".state")
    assert settings.log_level == "INFO"


def test_mock_settings_repr_hides_keys() -> None:
    settings = MockSettings.from_env(
        {"MOCK_API_KEY": "key-one", "MOCK_CONTROL_KEY": "key-two"}
    )
    text = repr(settings)
    assert "key-one" not in text
    assert "key-two" not in text


@pytest.mark.parametrize("value", ["abc", "0", "-3", "nan", "inf"])
def test_bad_time_factor_rejected_without_value(value: str) -> None:
    with pytest.raises(
        ConfigError, match="MOCK_TIME_FACTOR must be a positive number"
    ) as info:
        MockSettings.from_env({"MOCK_TIME_FACTOR": value})
    assert value not in str(info.value).replace("MOCK_TIME_FACTOR", "")


def test_bad_port_rejected() -> None:
    with pytest.raises(ConfigError, match="MOCK_PORT"):
        MockSettings.from_env({"MOCK_PORT": "http"})


def test_start_must_be_timezone_aware() -> None:
    with pytest.raises(ConfigError, match="MOCK_START"):
        MockSettings.from_env({"MOCK_START": "2026-04-13T09:00:00"})


def test_start_unparseable_rejected() -> None:
    with pytest.raises(ConfigError, match="MOCK_START"):
        MockSettings.from_env({"MOCK_START": "tomorrow"})
