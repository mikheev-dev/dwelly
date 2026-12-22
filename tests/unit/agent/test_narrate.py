"""The case agent's log lines in plain words (`agent.narrate`) and triage's (`triage.worker.triage_lines`)."""

from types import SimpleNamespace

from dwelly.agent.narrate import model_line, news_line, run_reason, tool_line
from dwelly.agent.tools import ToolResult
from dwelly.model.client import CallRecord
from dwelly.store.records import CaseAction, Party, StoredEvent
from dwelly.triage.decider import TriageDecision
from dwelly.triage.worker import triage_lines
from tests.support import T0, build_message

PARTIES = [Party("jobs@keyline.example", "contractor", "Keyline Locksmiths")]


def stored(seq: int, kind: str) -> StoredEvent:
    return StoredEvent(seq, 1, kind, "", {})


def test_run_reason_counts_run_events_after_the_last_tool_call() -> None:
    events = [stored(1, "email"), stored(2, "tool"), stored(3, "email")]
    events += [stored(4, "email"), stored(5, "operator_decision")]
    assert run_reason(events) == "2 new email, 1 operator decision"
    assert run_reason([stored(1, "email")]) == "1 new email"
    assert run_reason([stored(1, "tool")]) == "another look"


def test_model_line_has_model_tokens_time_cost_and_tool() -> None:
    record = CallRecord(
        "c1", "case_agent", "anthropic/claude-sonnet-5.5", {}, {}, 4321, 49, 800
    )
    assert model_line(record, ["list_contractors"]) == (
        "sonnet · 4.3k→49 tok · 0.8 s · $0.009 → list_contractors"
    )
    assert model_line(record, []).endswith("→ text, no tool")


def test_tool_line_words_waits_and_closes_only() -> None:
    wait = SimpleNamespace(party="jobs@keyline.example", what="price and time")
    assert tool_line("wait_for", wait, ToolResult("ok"), PARTIES) == (
        "wait",
        "for Keyline Locksmiths: price and time",
    )
    close = SimpleNamespace(summary="Lock fixed.")
    assert tool_line("close", close, ToolResult("ok"), PARTIES) == (
        "closed",
        "Lock fixed.",
    )
    assert tool_line("find_contact", None, ToolResult("ok"), PARTIES) is None
    assert tool_line("wait_for", wait, ToolResult("no", ok=False), PARTIES) is None


def test_triage_lines_for_a_new_case_a_join_and_a_flag() -> None:
    message = build_message("m1", subject="Front door")
    decision = TriageDecision(
        actions=[
            CaseAction(case_id=4, urgency="routine"),
            CaseAction(case_id=None, urgency="urgent", title="Front door lock broken"),
        ],
        suspicious=True,
        risk_reason="asks to change bank details",
    )
    sender = "aisha.rahman@example.com"
    assert triage_lines(message, decision, [5, 4], T0) == [
        ("triage", 5, 'new case "Front door lock broken" · urgent · due 13:02'),
        ("triage", 4, f"mail from {sender} filed to the case"),
        ("flagged", None, f"{sender}: asks to change bank details"),
    ]


def test_triage_lines_for_an_auto_reply() -> None:
    message = build_message("m1", subject="Out of office")
    matched = TriageDecision(
        actions=[CaseAction(case_id=2, urgency="routine", kind="note")],
        auto_reply=True,
    )
    sender = "aisha.rahman@example.com"
    assert triage_lines(message, matched, [2], T0) == [
        ("triage", 2, f"auto-reply from {sender}")
    ]
    unmatched = TriageDecision(actions=[], auto_reply=True)
    assert triage_lines(message, unmatched, [], T0) == [
        ("triage", None, f"auto-reply from {sender}, matched no case")
    ]


def test_news_line_says_which_mail_the_run_read() -> None:
    mail = [SimpleNamespace(message=build_message("m1", sender="jobs@keyline.example"))]
    assert news_line(mail, PARTIES) == "read new mail from Keyline Locksmiths"  # type: ignore[arg-type]
    assert news_line([], PARTIES) is None
