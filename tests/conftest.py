from pathlib import Path

import pytest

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
