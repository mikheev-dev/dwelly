"""The Streamlit cabinet against a temporary schema, driven with `AppTest` (sync tests)."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from dwelly.cabinet.view import md
from tests.db.store.test_store import make_message
from tests.support import DbSchema

APP = str(Path(__file__).parents[3] / "src/dwelly/cabinet/app.py")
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
        await store.pool.execute(
            "INSERT INTO case_parties (case_id, email, role) "
            "VALUES ($1, 'aisha@example.com', 'tenant')",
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
    """Plain text elements (where email and model text must appear literally)."""
    return "\n".join(str(element.value) for element in app.text)


def everything(app: AppTest) -> str:
    """Every text-like element, markdown escapes removed (for our own words and notices)."""
    parts = [
        *app.text,
        *app.markdown,
        *app.caption,
        *app.success,
        *app.error,
        *app.warning,
        *app.info,
    ]
    return "\n".join(str(e.value) for e in parts).replace("\\", "")


@pytest.mark.component
def test_overview_banner_lists_the_case_needing_a_person(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(seed(db))
    app = run_app(db, monkeypatch)
    assert not app.exception
    assert "Needs a person (1)" in [s.value for s in app.subheader]
    assert "Flood in flat 3" in everything(app)
    assert "Gas smell reported" in everything(app)  # the reason, in plain words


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
    app.text_input(key="text_approve").input("agreed by phone")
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


def keys(app: AppTest) -> set[str]:
    return {button.key for button in app.button}


async def events_of(db: DbSchema, case_id: int) -> list[tuple[str, str, dict]]:
    async with db.store() as store:
        return [(e.kind, e.text, e.data) for e in await store.case_events(case_id)]


async def status_of(db: DbSchema, case_id: int) -> str:
    async with db.store() as store:
        return (await store.case(case_id)).status  # type: ignore[union-attr]


async def set_status(db: DbSchema, case_id: int, status: str) -> None:
    async with db.store() as store:
        await store.pool.execute(
            "UPDATE cases SET status = $2 WHERE id = $1", case_id, status
        )


@pytest.mark.component
@pytest.mark.parametrize(
    ("button", "text", "data"),
    [
        ("decline", "too dear", {"kind": "decline"}),
        ("close", "", {"kind": "close"}),
        (
            "send_text",
            "Hello Aisha",
            {"kind": "send_text", "to": "aisha@example.com"},
        ),
        ("instruction", "Ask for photos", {"kind": "instruction"}),
    ],
)
def test_each_decision_button_writes_its_event(
    db: DbSchema,
    monkeypatch: pytest.MonkeyPatch,
    button: str,
    text: str,
    data: dict,
) -> None:
    case_id = asyncio.run(seed(db))
    app = open_case(run_app(db, monkeypatch), case_id)
    field = f"text_{button}"
    if button in ("send_text", "instruction"):
        app.text_area(key=field).input(text)
    else:
        app.text_input(key=field).input(text)
    app.button(key=button).click()
    app.run()
    assert not app.exception
    decisions = [
        e for e in asyncio.run(events_of(db, case_id)) if e[0] == "operator_decision"
    ]
    assert decisions == [("operator_decision", text, data)]


@pytest.mark.component
@pytest.mark.parametrize("status", ["open", "waiting"])
def test_decision_on_an_agent_case_keeps_its_status(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    case_id = asyncio.run(seed(db, status=status))
    app = open_case(run_app(db, monkeypatch), case_id)
    app.text_area(key="text_instruction").input("go on")
    app.button(key="instruction").click()
    app.run()
    assert asyncio.run(status_of(db, case_id)) == status
    assert any(e[0] == "operator_decision" for e in asyncio.run(events_of(db, case_id)))


@pytest.mark.component
def test_empty_text_decision_shows_a_notice_and_writes_nothing(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id = asyncio.run(seed(db))
    app = open_case(run_app(db, monkeypatch), case_id)
    app.button(key="send_text").click()
    app.run()
    assert not app.exception
    assert "needs text" in everything(app)
    assert not any(
        e[0] == "operator_decision" for e in asyncio.run(events_of(db, case_id))
    )


@pytest.mark.component
def test_manual_case_offers_only_return_and_close(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id = asyncio.run(seed(db, status="manual"))
    app = open_case(run_app(db, monkeypatch), case_id)
    assert {"return_to_agent", "close"} <= keys(app)
    assert not keys(app) & {
        "approve",
        "decline",
        "send_text",
        "instruction",
        "take_over",
    }
    app.text_input(key="text_close_manual").input("solved by phone")
    app.button(key="close").click()
    app.run()
    assert not app.exception
    assert asyncio.run(status_of(db, case_id)) == "closed"
    kinds = [e[0] for e in asyncio.run(events_of(db, case_id))]
    assert "operator_closed" in kinds
    assert "operator_decision" not in kinds


@pytest.mark.component
def test_closed_case_has_no_decision_buttons(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id = asyncio.run(seed(db, status="closed"))
    app = open_case(run_app(db, monkeypatch), case_id)
    assert not app.exception
    assert not keys(app) & {
        "approve",
        "decline",
        "send_text",
        "instruction",
        "close",
        "take_over",
        "return_to_agent",
    }


@pytest.mark.component
def test_a_failed_callback_is_a_notice_not_a_traceback(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id = asyncio.run(seed(db))
    app = open_case(run_app(db, monkeypatch), case_id)
    asyncio.run(set_status(db, case_id, "closed"))  # closed behind the operator's back
    app.button(key="take_over").click()
    app.run()
    assert not app.exception
    assert "closed" in everything(app)


@pytest.mark.component
def test_decision_text_is_cleared_when_another_case_is_opened(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = asyncio.run(seed(db))
    app = open_case(run_app(db, monkeypatch), first)
    app.text_area(key="text_instruction").input("meant for the first case")
    app.run()
    app.button(key="back").click()
    app.run()
    app.button(key=f"open_{first}").click()
    app.run()
    assert app.text_area(key="text_instruction").value == ""


@pytest.mark.component
def test_model_calls_load_on_demand_and_are_shown_literally(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dwelly.model.client import CallRecord

    case_id = asyncio.run(seed(db))

    async def add_call() -> None:
        async with db.store() as store:
            record = CallRecord(
                "c1",
                "case",
                "anthropic/claude-sonnet-5.5",
                {"q": HOSTILE},
                {"a": HOSTILE},
                5,
                2,
                9,
            )
            await store.record_model_call(record, case_id)
            await store.add_event(case_id, "note", HOSTILE, {"x": HOSTILE})

    asyncio.run(add_call())
    app = open_case(run_app(db, monkeypatch), case_id)
    assert "anthropic" not in everything(app)
    assert md(HOSTILE) in "\n".join(c.value for c in app.caption)  # event text, escaped
    app.toggle(key="show_calls").set_value(True)
    app.run()
    assert not app.exception
    assert "anthropic/claude-sonnet-5.5" in everything(app)
    assert all("<script>" not in m.value for m in [*app.markdown, *app.caption])
    assert any("alert(1)" in c.value for c in app.code)


@pytest.mark.component
def test_pending_quote_shows_as_approval_state(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id = asyncio.run(seed(db, status="waiting"))

    async def quote() -> None:
        async with db.store() as store:
            await store.record_quote(case_id, "msg_1", "c@example.com", 290.0)

    asyncio.run(quote())
    app = run_app(db, monkeypatch)
    assert "Approval of £290" in everything(app)


@pytest.mark.component
def test_live_page_shows_the_strip_and_the_feed_and_opens_a_prompt(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dwelly.model.client import CallRecord

    case_id = asyncio.run(seed(db))

    async def activity() -> None:
        async with db.store() as store:
            request = {"messages": [{"role": "user", "content": HOSTILE}]}
            await store.record_model_call(
                CallRecord("c1", "case_agent", "m", request, {}, 5, 2, 9),
                case_id,
                run_id="run_1",
            )
            await store.record_tool_call(
                case_id, "send_email", "to=a", False, "Refused: x"
            )

    asyncio.run(activity())
    app = run_app(db, monkeypatch)
    app.session_state["page"] = "live"
    app.run()
    assert not app.exception
    labels = [m.label for m in app.metric]
    assert "Mail waiting for triage" in labels
    assert "Refused: send email" in everything(app)
    (prompt,) = [b for b in app.button if b.key and b.key.startswith("call_")]
    prompt.click()
    app.run()
    assert not app.exception
    assert any(HOSTILE in c.value for c in app.code)  # the prompt, literal
