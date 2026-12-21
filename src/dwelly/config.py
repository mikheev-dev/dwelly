"""Settings read from environment variables.

Error messages name the variable and the problem, never the value.
"""

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


class ConfigError(Exception):
    """An environment variable is missing or invalid."""


def required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name)
    if not value:
        raise ConfigError(f"missing environment variable {name}")
    return value


def parse_port(env: Mapping[str, str], name: str, default: int) -> int:
    try:
        return int(env.get(name, default))
    except ValueError:
        raise ConfigError(f"{name} must be an integer") from None


def parse_positive_float(env: Mapping[str, str], name: str, default: float) -> float:
    try:
        value = float(env.get(name, default))
    except ValueError:
        raise ConfigError(f"{name} must be a positive number") from None
    if not math.isfinite(value) or value <= 0:
        raise ConfigError(f"{name} must be a positive number")
    return value


def parse_aware_datetime(env: Mapping[str, str], name: str, default: str) -> datetime:
    try:
        value = datetime.fromisoformat(env.get(name, default))
    except ValueError:
        raise ConfigError(f"{name} must be an ISO 8601 timestamp") from None
    if value.tzinfo is None:
        raise ConfigError(f"{name} must include a timezone")
    return value


@dataclass(frozen=True)
class Settings:
    """Settings of the agent."""

    base_url: str
    api_key: str = field(repr=False)
    state_dir: Path
    log_level: str

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Settings:
        return cls(
            base_url=required(env, "BASE_URL").rstrip("/"),
            api_key=required(env, "API_KEY"),
            state_dir=Path(env.get("DWELLY_STATE_DIR", ".state")),
            log_level=env.get("LOG_LEVEL", "INFO"),
        )


@dataclass(frozen=True)
class MockSettings:
    """Settings of the local mock mailbox server."""

    host: str
    port: int
    api_key: str = field(repr=False)
    control_key: str = field(repr=False)
    time_factor: float
    start: datetime
    state_dir: Path
    log_level: str

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> MockSettings:
        return cls(
            host=env.get("MOCK_HOST", "127.0.0.1"),
            port=parse_port(env, "MOCK_PORT", 8090),
            api_key=env.get("MOCK_API_KEY", "mocked"),
            control_key=env.get("MOCK_CONTROL_KEY", "mock-control"),
            time_factor=parse_positive_float(env, "MOCK_TIME_FACTOR", 20),
            start=parse_aware_datetime(env, "MOCK_START", "2026-04-13T09:00:00Z"),
            state_dir=Path(env.get("DWELLY_STATE_DIR", ".state")),
            log_level=env.get("LOG_LEVEL", "INFO"),
        )
