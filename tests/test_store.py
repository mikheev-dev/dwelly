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


def test_staff_link_keeps_target_on_hold() -> None:
    from tests.test_agent import sample

    s = Store(":memory:", "demo")
    a, b = sample(), sample()
    b.history[0].id = "other"
    for c in (a, b):
        c.history[0].role = "tenant"
        c.pause("ambiguous")
        with s.db:
            s.save(c)
    with pytest.raises(ValueError):
        s.link(b.id, b.revision, b.hold, a.id, 99)
    s.link(b.id, b.revision, b.hold, a.id, a.revision)
    assert s.get(b.id).status == "closed"
    assert s.get(a.id).hold and len(s.get(a.id).history) == 2
