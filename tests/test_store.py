from pathlib import Path

import pytest

from dwelly.models import Case
from dwelly.store import Store


def test_store(tmp_path: Path) -> None:
    path = str(tmp_path / "db")
    s = Store(path, "a")
    c = Case(topic="lock")
    c.pause("reason")
    with s.db:
        s.save(c)
    s.db.close()
    s = Store(path, "a")
    assert s.get(1) == c
    s.decide(1, 1, c.hold, "answer")
    with pytest.raises(ValueError):
        s.decide(1, 1, c.hold, "again")
    assert s.get(1).instruction == "answer"
    with pytest.raises(ValueError):
        Store(path, "b")
