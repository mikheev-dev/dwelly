"""`Settings` and `MockSettings`: defaults, validation and error messages that hide values."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from dwelly.core.config import ApiSettings, ConfigError, MockSettings, Settings

ENV_NAMES = (
    "BASE_URL",
    "API_KEY",
    "DATABASE_URL",
    "TRIAGE_MODEL",
    "CASE_MODEL",
    "JUDGE_MODEL",
    "WEBHOOK_URL",
    "DWELLY_STATE_DIR",
    "LOG_LEVEL",
    "LOG_MAIL_BODY",
    "MOCK_HOST",
    "MOCK_PORT",
    "MOCK_API_KEY",
    "MOCK_CONTROL_KEY",
    "MOCK_TIME_FACTOR",
    "MOCK_START",
    "MOCK_MAX_USD",
    "MOCK_UPSTREAM_URL",
    "ANTHROPIC_API_KEY",
)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """A clean environment: none of the settings variables are set."""
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


DB_URL = "postgresql://user:db-pass@db:5432/dwelly"


def set_env(env: pytest.MonkeyPatch, **values: str) -> None:
    for name, value in values.items():
        env.setenv(name, value)


def test_settings_requires_base_url(env: pytest.MonkeyPatch) -> None:
    set_env(env, API_KEY="k", DATABASE_URL=DB_URL)
    with pytest.raises(ConfigError, match="missing environment variable BASE_URL"):
        Settings.load()


def test_settings_requires_api_key(env: pytest.MonkeyPatch) -> None:
    set_env(env, BASE_URL="http://x", DATABASE_URL=DB_URL)
    with pytest.raises(ConfigError, match="missing environment variable API_KEY"):
        Settings.load()


def test_settings_requires_database_url(env: pytest.MonkeyPatch) -> None:
    set_env(env, BASE_URL="http://x", API_KEY="k")
    with pytest.raises(ConfigError, match="missing environment variable DATABASE_URL"):
        Settings.load()


def test_settings_hides_database_url(env: pytest.MonkeyPatch) -> None:
    set_env(env, BASE_URL="http://x", API_KEY="k", DATABASE_URL=DB_URL)
    settings = Settings.load()
    assert settings.database_url.get_secret_value() == DB_URL
    assert "db-pass" not in repr(settings)
    assert "db-pass" not in str(settings)


def test_settings_empty_base_url_counts_as_missing(env: pytest.MonkeyPatch) -> None:
    set_env(env, BASE_URL="", API_KEY="k", DATABASE_URL=DB_URL)
    with pytest.raises(ConfigError, match="BASE_URL"):
        Settings.load()


def test_settings_defaults_and_trailing_slash_stripped(
    env: pytest.MonkeyPatch,
) -> None:
    set_env(env, BASE_URL="http://x/api/", API_KEY="k", DATABASE_URL=DB_URL)
    settings = Settings.load()
    assert settings.base_url == "http://x/api"
    assert settings.api_key.get_secret_value() == "k"
    assert settings.state_dir == Path(".state")
    assert settings.log_level == "INFO"
    assert settings.triage_model == "anthropic/claude-haiku-5.5"


def test_settings_overrides(env: pytest.MonkeyPatch) -> None:
    set_env(
        env,
        BASE_URL="http://x",
        API_KEY="k",
        DWELLY_STATE_DIR="/tmp/s",
        LOG_LEVEL="DEBUG",
        DATABASE_URL=DB_URL,
    )
    settings = Settings.load()
    assert settings.state_dir == Path("/tmp/s")
    assert settings.log_level == "DEBUG"


def test_settings_repr_hides_api_key(env: pytest.MonkeyPatch) -> None:
    set_env(env, BASE_URL="http://x", API_KEY="secret-key", DATABASE_URL=DB_URL)
    settings = Settings.load()
    assert "secret-key" not in repr(settings)
    assert "secret-key" not in str(settings)


def test_bad_log_level_rejected_without_value(env: pytest.MonkeyPatch) -> None:
    set_env(
        env, BASE_URL="http://x", API_KEY="k", LOG_LEVEL="VERBOSE", DATABASE_URL=DB_URL
    )
    with pytest.raises(ConfigError, match="LOG_LEVEL") as info:
        Settings.load()
    assert "VERBOSE" not in str(info.value)


def test_mock_settings_defaults(env: pytest.MonkeyPatch) -> None:
    settings = MockSettings.load()
    assert settings.host == "127.0.0.1"
    assert settings.port == 8090
    assert settings.api_key.get_secret_value() == "mocked"
    assert settings.control_key.get_secret_value() == "mock-control"
    assert settings.time_factor == 20.0
    assert settings.start == datetime(2026, 4, 13, 9, 0, tzinfo=UTC)
    assert settings.state_dir == Path(".state")
    assert settings.log_level == "INFO"


def test_mock_settings_repr_hides_keys(env: pytest.MonkeyPatch) -> None:
    set_env(env, MOCK_API_KEY="key-one", MOCK_CONTROL_KEY="key-two")
    text = repr(MockSettings.load())
    assert "key-one" not in text
    assert "key-two" not in text


def test_mock_settings_ignore_unrelated_variables(env: pytest.MonkeyPatch) -> None:
    set_env(env, API_KEY="agent-key", BASE_URL="http://x")
    assert MockSettings.load().api_key.get_secret_value() == "mocked"


@pytest.mark.parametrize("value", ["abc", "0", "-3", "nan", "inf"])
def test_bad_time_factor_rejected_without_value(
    env: pytest.MonkeyPatch, value: str
) -> None:
    set_env(env, MOCK_TIME_FACTOR=value)
    with pytest.raises(
        ConfigError, match="MOCK_TIME_FACTOR must be a positive number"
    ) as info:
        MockSettings.load()
    assert value not in str(info.value).replace("MOCK_TIME_FACTOR", "")


@pytest.mark.parametrize("value", ["http", "0", "70000"])
def test_bad_port_rejected(env: pytest.MonkeyPatch, value: str) -> None:
    set_env(env, MOCK_PORT=value)
    with pytest.raises(ConfigError, match="MOCK_PORT"):
        MockSettings.load()


def test_start_must_be_timezone_aware(env: pytest.MonkeyPatch) -> None:
    set_env(env, MOCK_START="2026-04-13T09:00:00")
    with pytest.raises(ConfigError, match="MOCK_START"):
        MockSettings.load()


def test_start_unparseable_rejected(env: pytest.MonkeyPatch) -> None:
    set_env(env, MOCK_START="tomorrow")
    with pytest.raises(ConfigError, match="MOCK_START") as info:
        MockSettings.load()
    assert "tomorrow" not in str(info.value)


def test_mock_upstream_key_is_required_to_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY") as caught:
        MockSettings.load().upstream_key()
    assert "sk-" not in str(caught.value)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        MockSettings.load().upstream_key()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-x")
    monkeypatch.setenv("MOCK_MAX_USD", "2.5")
    settings = MockSettings.load()
    assert settings.upstream_key() == "sk-ant-x"
    assert settings.max_usd == 2.5
    assert "sk-ant-x" not in repr(settings)


def test_mock_max_usd_must_be_positive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_MAX_USD", "0")
    with pytest.raises(ConfigError, match="MOCK_MAX_USD"):
        MockSettings.load()


def test_mock_main_refuses_to_start_without_the_upstream_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from dwelly.mock import main

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("DWELLY_STATE_DIR", str(tmp_path))
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        main()
    assert not (tmp_path / "logs").exists()  # failed before logging was set up


def test_triage_model_is_read_from_triage_model(env: pytest.MonkeyPatch) -> None:
    set_env(
        env,
        BASE_URL="http://x",
        API_KEY="k",
        DATABASE_URL=DB_URL,
        TRIAGE_MODEL="anthropic/claude-sonnet-5.5",
    )
    assert Settings.load().triage_model == "anthropic/claude-sonnet-5.5"


def test_case_model_defaults_to_sonnet_and_is_read_from_case_model(
    env: pytest.MonkeyPatch,
) -> None:
    set_env(env, BASE_URL="http://x", API_KEY="k", DATABASE_URL=DB_URL)
    assert Settings.load().case_model == "anthropic/claude-sonnet-5.5"
    set_env(
        env,
        BASE_URL="http://x",
        API_KEY="k",
        DATABASE_URL=DB_URL,
        CASE_MODEL="anthropic/claude-haiku-5.5",
    )
    assert Settings.load().case_model == "anthropic/claude-haiku-5.5"


def test_judge_model_defaults_to_haiku_and_is_read_from_judge_model(
    env: pytest.MonkeyPatch,
) -> None:
    set_env(env, BASE_URL="http://x", API_KEY="k", DATABASE_URL=DB_URL)
    assert Settings.load().judge_model == "anthropic/claude-haiku-5.5"
    set_env(
        env,
        BASE_URL="http://x",
        API_KEY="k",
        DATABASE_URL=DB_URL,
        JUDGE_MODEL="anthropic/claude-sonnet-5.5",
    )
    assert Settings.load().judge_model == "anthropic/claude-sonnet-5.5"


# --- phase 8: `dwelly check` needs the server and the models, not the database ---------------


def test_api_settings_need_no_database_and_share_the_agents_names(
    env: pytest.MonkeyPatch,
) -> None:
    set_env(env, BASE_URL="http://x/", API_KEY="k", WEBHOOK_URL="")
    api = ApiSettings.load()
    assert api.base_url == "http://x"
    assert api.webhook_url is None
    assert api.triage_model == "anthropic/claude-haiku-5.5"
    assert issubclass(Settings, ApiSettings)


def test_log_mail_body_defaults_on_and_can_be_switched_off(
    env: pytest.MonkeyPatch,
) -> None:
    set_env(env, BASE_URL="http://x", API_KEY="k", DATABASE_URL=DB_URL)
    assert Settings.load().log_mail_body is True
    env.setenv("LOG_MAIL_BODY", "false")
    assert Settings.load().log_mail_body is False
