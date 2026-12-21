"""Helpers shared by test folders (importable as `tests.support`; conftest files are not).

Mainly a temporary Postgres schema per test, used by `tests/db` and `tests/e2e`.
"""

import asyncio
import os
import secrets
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import asyncpg
import pytest

from dwelly.store import Store

DEFAULT_URL = "postgresql://dwelly:dwelly@127.0.0.1:5432/dwelly"
NOT_RUNNING = "Postgres is not running: docker compose up -d db"


@dataclass(frozen=True)
class DbSchema:
    """A temporary schema in the test database; `store()` opens a `Store` on it."""

    url: str
    schema: str

    @asynccontextmanager
    async def store(self) -> AsyncIterator[Store]:
        store = await Store.open(self.url, schema=self.schema)
        try:
            yield store
        finally:
            await store.close()


def database_url() -> str:
    """The test database: `DWELLY_TEST_DATABASE_URL`, else the compose `db` service on localhost."""
    return os.environ.get("DWELLY_TEST_DATABASE_URL", DEFAULT_URL)


async def run_ddl(url: str, statement: str) -> None:
    """Run one statement on a short-lived connection."""
    connection = await asyncpg.connect(url, timeout=5)
    try:
        await connection.execute(statement)
    finally:
        await connection.close()


def create_schema() -> tuple[str, str]:
    """Create `test_<random>`; one-line failure when Postgres is down. Returns (url, schema)."""
    url = database_url()
    schema = f"test_{secrets.token_hex(6)}"
    try:
        asyncio.run(run_ddl(url, f"CREATE SCHEMA {schema}"))
    except OSError, TimeoutError, asyncpg.CannotConnectNowError:
        pytest.fail(NOT_RUNNING, pytrace=False)
    return url, schema


def drop_schema(url: str, schema: str) -> None:
    """Drop the schema and everything in it."""
    asyncio.run(run_ddl(url, f"DROP SCHEMA IF EXISTS {schema} CASCADE"))


def schema_lifecycle() -> Iterator[DbSchema]:
    """Generator for the `db` fixture: create a schema, yield it, drop it afterwards."""
    url, schema = create_schema()
    try:
        yield DbSchema(url, schema)
    finally:
        drop_schema(url, schema)
