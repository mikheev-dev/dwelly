"""Settings read from environment variables with `pydantic-settings`.

Error messages name the variable and the problem, never the value.
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Shared by agent and mock; an alias is read as is, without the class's env prefix.
StateDir = Annotated[
    Path, Field(validation_alias="DWELLY_STATE_DIR", description="a directory path")
]
LogLevel = Annotated[
    Literal["DEBUG", "INFO", "WARNING", "ERROR"],
    Field(
        validation_alias="LOG_LEVEL", description="one of DEBUG, INFO, WARNING, ERROR"
    ),
]


LogFormat = Annotated[
    Literal["pretty", "plain"],
    Field(validation_alias="LOG_FORMAT", description="pretty or plain"),
]


class ConfigError(Exception):
    """An environment variable is missing or invalid."""


class EnvSettings(BaseSettings):
    """Base for settings classes: environment only (Compose provides it), no `.env` file."""

    model_config = SettingsConfigDict(
        frozen=True, hide_input_in_errors=True, extra="ignore"
    )

    @classmethod
    def load(cls) -> Self:
        """Read the environment; raise `ConfigError` (variable names only) when it is wrong."""
        try:
            return cls()
        except ValidationError as error:
            raise ConfigError(cls.describe(error)) from None

    @classmethod
    def env_name(cls, field_name: str) -> str:
        """The environment variable a field is read from (alias, or prefix plus field name)."""
        alias = cls.model_fields[field_name].validation_alias
        if isinstance(alias, str):
            return alias
        return (cls.model_config.get("env_prefix", "") + field_name).upper()

    @classmethod
    def field_for(cls, location: str) -> str:
        """Errors name an aliased field by its alias; map it back to the field."""
        for field_name, field_info in cls.model_fields.items():
            if field_info.validation_alias == location:
                return field_name
        return location

    @classmethod
    def describe(cls, error: ValidationError) -> str:
        """One line naming each bad variable and what it must be; no values."""
        problems = []
        for detail in error.errors(include_input=False):
            field_name = cls.field_for(str(detail["loc"][0]))
            name = cls.env_name(field_name)
            description = cls.model_fields[field_name].description
            if detail["type"] == "missing":
                problems.append(f"missing environment variable {name}")
            elif description:
                problems.append(f"{name} must be {description}")
            else:
                problems.append(f"{name} is invalid")
        return "; ".join(problems)


class ApiSettings(EnvSettings):
    """The mailbox server, the models and the webhook URL (names from the brief).

    Enough for `dwelly check`, which needs no database; `Settings` (the agent) adds the rest.
    """

    base_url: Annotated[str, Field(min_length=1, description="a URL")]
    api_key: Annotated[SecretStr, Field(min_length=1, description="a non-empty key")]
    # The model for `Triage`; any id the model server accepts (the mock lists them).
    triage_model: Annotated[str, Field(min_length=1, description="a model id")] = (
        "anthropic/claude-haiku-5.5"
    )
    # The model for `CaseAgent` (tools, long prompts); chosen on the agent eval (phase 5c).
    case_model: Annotated[str, Field(min_length=1, description="a model id")] = (
        "anthropic/claude-sonnet-5.5"
    )
    # The model for `ContractorJudge` (is this email to a contractor a go-ahead?): small and cheap.
    judge_model: Annotated[str, Field(min_length=1, description="a model id")] = (
        "anthropic/claude-haiku-5.5"
    )
    # Where the mailbox server reaches this agent, e.g. `https://<tunnel>/webhooks/mail`.
    # Unset or empty: no webhook, polling only.
    webhook_url: Annotated[str | None, Field(description="a URL")] = None

    @field_validator("webhook_url")
    @classmethod
    def empty_url_is_none(cls, value: str | None) -> str | None:
        """Compose passes `WEBHOOK_URL=` when `.env` does not set it: that means "not set"."""
        return value.strip() or None if value else None

    @field_validator("base_url")
    @classmethod
    def strip_trailing_slash(cls, value: str) -> str:
        """Paths are appended to `base_url`, so it must not end with `/`."""
        return value.rstrip("/")

    def models(self) -> dict[str, str]:
        """The configured model ids by their environment variable."""
        return {
            "TRIAGE_MODEL": self.triage_model,
            "CASE_MODEL": self.case_model,
            "JUDGE_MODEL": self.judge_model,
        }


class Settings(ApiSettings):
    """Settings of the agent; built by `Settings.load()` in `main()`."""

    # Holds the database password, hence a secret.
    database_url: Annotated[
        SecretStr, Field(min_length=1, description="a PostgreSQL URL")
    ]
    # The port the agent's own HTTP server (the webhook route) listens on.
    webhook_port: Annotated[
        int, Field(ge=0, le=65535, description="an integer from 0 to 65535")
    ] = 8091
    state_dir: StateDir = Path(".state")
    log_level: LogLevel = "INFO"
    log_format: LogFormat = "pretty"
    # Print each email's text under its `mail in` / `sent` log line.
    log_mail_body: Annotated[
        bool, Field(validation_alias="LOG_MAIL_BODY", description="true or false")
    ] = True


class MockSettings(EnvSettings):
    """Settings of the local mock server (`MOCK_` prefix, except the shared and Anthropic names)."""

    model_config = SettingsConfigDict(env_prefix="MOCK_")

    host: str = "127.0.0.1"
    port: Annotated[
        int, Field(ge=1, le=65535, description="an integer from 1 to 65535")
    ] = 8090
    api_key: SecretStr = SecretStr("mocked")
    control_key: SecretStr = SecretStr("mock-control")
    time_factor: Annotated[
        float, Field(gt=0, allow_inf_nan=False, description="a positive number")
    ] = 20.0
    start: Annotated[
        AwareDatetime,
        Field(description="an ISO 8601 timestamp with a timezone"),
    ] = datetime(2026, 4, 13, 9, 0, tzinfo=UTC)
    state_dir: StateDir = Path(".state")
    log_level: LogLevel = "INFO"
    log_format: LogFormat = "pretty"
    max_usd: Annotated[
        float, Field(gt=0, allow_inf_nan=False, description="a positive number")
    ] = 5.0
    upstream_url: str = "https://api.anthropic.com/v1/chat/completions"
    # `off` (no personas or beats), `morning` (cases 1-6), `stress` (all) or case ids like `7,10`
    scenario_mode: str = "off"
    # Webhook misbehaviour for tests: `duplicate=0.3,drop=0.2,reorder=0.3` (rates 0..1); empty = none.
    webhook_faults: str = ""
    anthropic_api_key: Annotated[
        SecretStr | None, Field(validation_alias="ANTHROPIC_API_KEY")
    ] = None

    def upstream_key(self) -> str:
        """The key for Anthropic; the mock refuses to start without it."""
        key = self.anthropic_api_key
        if key is None or not key.get_secret_value():
            raise ConfigError("missing environment variable ANTHROPIC_API_KEY")
        return key.get_secret_value()


class CabinetSettings(EnvSettings):
    """Settings of the operator cabinet: only the database (it never calls the mail API)."""

    database_url: Annotated[
        SecretStr, Field(min_length=1, description="a PostgreSQL URL")
    ]
    # Tests point the cabinet at a temporary schema; unset means the default `public`.
    schema_name: Annotated[
        str | None, Field(validation_alias="DWELLY_SCHEMA", description="a schema name")
    ] = None
