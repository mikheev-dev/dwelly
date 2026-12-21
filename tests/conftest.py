"""Pytest hooks and fixtures: folder markers, the async test runner and the `db` fixture."""

import asyncio
import inspect
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.support import DbSchema, schema_lifecycle

TESTS_ROOT = Path(__file__).parent


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark each test with the name of its first folder under tests/."""
    for item in items:
        relative = Path(item.path).relative_to(TESTS_ROOT)
        if len(relative.parts) < 2:
            raise pytest.UsageError(
                f"{relative} must live in a marker folder under tests/ (unit, component, ...)"
            )
        item.add_marker(relative.parts[0])


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function) -> bool | None:
    """Run `async def` tests in a fresh event loop (sync fixtures only)."""
    if not inspect.iscoroutinefunction(pyfuncitem.obj):
        return None
    names = pyfuncitem._fixtureinfo.argnames
    asyncio.run(pyfuncitem.obj(**{name: pyfuncitem.funcargs[name] for name in names}))
    return True


@pytest.fixture
def db() -> Iterator[DbSchema]:
    """A fresh temporary schema in the test database (sync: the async hook has no async fixtures)."""
    yield from schema_lifecycle()
