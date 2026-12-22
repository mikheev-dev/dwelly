"""The Streamlit cabinet against a temporary schema, driven with `AppTest` (sync tests)."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from tests.db.test_store import make_message
from tests.support import DbSchema

APP = str(Path(__file__).parents[2] / "src/dwelly/cabinet/app.py")
T0 = datetime(2026, 4, 13, 9, 0, tzinfo=UTC)
HOSTILE = "<b>bold</b> **stars** [link](http://x) <script>alert(1)</script>"


async def seed(db: DbSchema, status: str = "needs_operator") -> int:
    async with db.store() as store:
        message = make_message(1, date=T0).model_copy(
            update={"text": HOSTILE, "subject": "Re: **Leak**"}
        )
        await store.insert_messages([message], "cur")
        case_id = await store.add_case("Flood in flat 3", "emergency", status=status)
        await store.pool.execute(
            "UPDATE cases SET waiting_for = 'gas smell reported' WHERE id = $1", case_id
        )
        await store.pool.execute(
            "INSERT INTO case_messages (case_id, message_id) VALUES ($1, 'msg_1')",
            case_id,
        )
        await store.apply_triage(
            "msg_1", [], suspicious=True, risk_reason="asks for data"
        )
        await store.add_event(case_id, "handover", "gas smell reported", sim_time=T0)
        return case_id


def run_app(db: DbSchema, monkeypatch: pytest.MonkeyPatch) -> AppTest:
    monkeypatch.setenv("DATABASE_URL", db.url)
    monkeypatch.setenv("DWELLY_SCHEMA", db.schema)
    app = AppTest.from_file(APP, default_timeout=30)
    return app.run()


def open_case(app: AppTest, case_id: int) -> AppTest:
    app.session_state["page"] = "case"
    app.session_state["case_id"] = case_id
    return app.run()


def shown(app: AppTest) -> str:
    return "\n".join(str(element.value) for element in app.text)


@pytest.mark.component
def test_overview_banner_lists_the_case_needing_a_person(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(seed(db))
    app = run_app(db, monkeypatch)
    assert not app.exception
    assert "Needs a person (1)" in [s.value for s in app.subheader]
    assert "Flood in flat 3" in shown(app)
    assert "gas smell reported" in shown(app)


@pytest.mark.component
def test_email_text_is_shown_literally(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id = asyncio.run(seed(db))
    app = open_case(run_app(db, monkeypatch), case_id)
    assert not app.exception
    assert HOSTILE in shown(app)
    assert "Re: **Leak**" in shown(app)
    assert not app.markdown or all("<script>" not in m.value for m in app.markdown)


@pytest.mark.component
def test_approve_button_writes_the_decision_event(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id = asyncio.run(seed(db))
    app = open_case(run_app(db, monkeypatch), case_id)
    app.text_area(key="decision_text").input("agreed by phone")
    app.button(key="approve").click()
    app.run()
    assert not app.exception

    async def read() -> tuple[str, list[tuple[str, str]]]:
        async with db.store() as store:
            status = (await store.case(case_id)).status  # type: ignore[union-attr]
            events = [
                (e.kind, e.text)
                for e in await store.case_events(case_id)
                if e.kind == "operator_decision"
            ]
            return status, events

    status, events = asyncio.run(read())
    assert status == "open"
    assert events == [("operator_decision", "agreed by phone")]


@pytest.mark.component
def test_take_over_and_return_buttons(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id = asyncio.run(seed(db))
    app = open_case(run_app(db, monkeypatch), case_id)
    app.button(key="take_over").click()
    app.run()

    async def status() -> str:
        async with db.store() as store:
            return (await store.case(case_id)).status  # type: ignore[union-attr]

    assert asyncio.run(status()) == "manual"
    app.button(key="return_to_agent").click()
    app.run()
    assert asyncio.run(status()) == "open"


@pytest.mark.component
def test_not_suspicious_button_clears_the_flag(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id = asyncio.run(seed(db))
    app = open_case(run_app(db, monkeypatch), case_id)
    app.button(key="not_suspicious_msg_1").click()
    app.run()

    async def flag() -> tuple[bool, str | None]:
        async with db.store() as store:
            return await store.suspicion("msg_1")

    assert asyncio.run(flag())[0] is False


@pytest.mark.component
def test_usage_page_renders(db: DbSchema, monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(seed(db))
    app = run_app(db, monkeypatch)
    app.session_state["page"] = "usage"
    app.run()
    assert not app.exception
    assert "Usage" in [s.value for s in app.subheader]


@pytest.mark.component
def test_open_button_switches_to_the_case_page(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id = asyncio.run(seed(db))
    app = run_app(db, monkeypatch)
    app.button(key=f"open_{case_id}").click()
    app.run()
    assert not app.exception
    assert "Decision" in [s.value for s in app.subheader]


@pytest.mark.component
def test_missing_tables_show_a_message_not_a_traceback(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = run_app(db, monkeypatch)  # the temporary schema is empty
    assert not app.exception
    assert any("not ready" in w.value for w in app.warning)
