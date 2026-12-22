"""`policy`: reply hours, deadlines, the spend rule and the rules text for prompts."""

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

from dwelly import policy
from dwelly.policy import (
    HANDOVER_TOPICS,
    REPLY_HOURS,
    Mail,
    Topic,
    Urgency,
    case_deadline,
    deadline,
    more_urgent,
    rules_text,
    spend_needs_approval,
)
from dwelly.store.store import URGENCIES

T0 = datetime(2026, 4, 13, 9, 2, tzinfo=UTC)
A = "aisha@example.com"
B = "peter@example.com"
# The pinned value is in `test_reply_hours_per_urgency`; the deadline tests follow it.
URGENT_HOURS = REPLY_HOURS[Urgency.URGENT]


def inbound(party: str, minutes: int) -> Mail:
    return Mail(T0 + timedelta(minutes=minutes), "inbound", (party,))


def outbound(party: str, minutes: int) -> Mail:
    return Mail(T0 + timedelta(minutes=minutes), "outbound", (party,))


def test_urgency_values_equal_the_store_list_in_claim_order() -> None:
    assert tuple(urgency.value for urgency in Urgency) == URGENCIES


def test_reply_hours_per_urgency() -> None:
    assert REPLY_HOURS[Urgency.URGENT] == 4
    assert REPLY_HOURS[Urgency.ROUTINE] == 24
    assert REPLY_HOURS[Urgency.EMERGENCY] == 0


def test_deadline_is_received_plus_reply_hours() -> None:
    assert deadline(T0, Urgency.URGENT) == datetime(2026, 4, 13, 13, 2, tzinfo=UTC)
    assert deadline(T0, Urgency.ROUTINE) == T0 + timedelta(hours=24)


def test_more_urgent_picks_the_higher_urgency() -> None:
    assert more_urgent(Urgency.ROUTINE, Urgency.URGENT) == Urgency.URGENT
    assert more_urgent("emergency", "urgent") == Urgency.EMERGENCY
    assert more_urgent("routine", "routine") == Urgency.ROUTINE


def test_case_deadline_uses_the_oldest_unanswered_mail_of_the_case() -> None:
    mails = [inbound(A, 30), inbound(B, 0)]
    assert case_deadline(mails, Urgency.URGENT) == T0 + timedelta(hours=URGENT_HOURS)


def test_case_deadline_oldest_unanswered_message_of_one_party_counts() -> None:
    mails = [inbound(A, 0), inbound(A, 60)]
    assert case_deadline(mails, Urgency.URGENT) == T0 + timedelta(hours=URGENT_HOURS)


def test_a_reply_resets_only_that_partys_clock() -> None:
    mails = [inbound(A, 0), inbound(B, 30), outbound(A, 60)]
    assert case_deadline(mails, Urgency.URGENT) == T0 + timedelta(
        minutes=30, hours=URGENT_HOURS
    )


def test_a_new_mail_after_a_reply_starts_a_new_clock() -> None:
    mails = [inbound(A, 0), outbound(A, 60), inbound(A, 120)]
    assert case_deadline(mails, Urgency.ROUTINE) == T0 + timedelta(hours=26)


def test_nothing_unanswered_means_no_deadline() -> None:
    assert case_deadline([inbound(A, 0), outbound(A, 5)], Urgency.URGENT) is None
    assert case_deadline([], Urgency.URGENT) is None


def test_one_reply_to_several_recipients_answers_all_of_them() -> None:
    mails = [
        inbound(A, 0),
        inbound(B, 10),
        Mail(T0 + timedelta(hours=1), "outbound", (A, B)),
    ]
    assert case_deadline(mails, Urgency.URGENT) is None


def test_order_of_the_list_does_not_matter() -> None:
    mails = [outbound(A, 60), inbound(A, 0)]
    assert case_deadline(mails, Urgency.URGENT) is None


def test_spend_at_the_limit_needs_no_approval_above_it_does() -> None:
    assert not spend_needs_approval(199.99, 200)
    assert not spend_needs_approval(200, 200)
    assert spend_needs_approval(200.01, 200)
    assert spend_needs_approval(290, 200)


def test_handover_topics_are_legal_complaint_and_payment() -> None:
    assert HANDOVER_TOPICS == {
        Topic.LEGAL,
        Topic.AGENCY_COMPLAINT,
        Topic.PAYMENT_DISPUTE,
    }


def test_rules_text_contains_every_rule() -> None:
    text = rules_text()
    for urgency in Urgency:
        assert urgency.value in text
    assert f"Reply within {URGENT_HOURS} hours" in text
    assert f"Reply within {REPLY_HOURS[Urgency.ROUTINE]} hours" in text
    for topic in HANDOVER_TOPICS:
        assert topic.value in text
    assert "personal data" in text.lower()
    assert "not sure" in text.lower()
    assert "limit" in text.lower()


def test_policy_imports_only_pure_standard_library_modules() -> None:
    tree = ast.parse(Path(policy.__file__).read_text())
    imported = {
        (node.module if isinstance(node, ast.ImportFrom) else alias.name).split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in (node.names if isinstance(node, ast.Import) else [node])
        if not (isinstance(node, ast.ImportFrom) and node.module is None)
    }
    assert imported <= {"collections", "dataclasses", "datetime", "enum", "typing"}


def test_rules_text_has_one_suspicious_rule_and_no_categories() -> None:
    text = rules_text()
    assert "suspicious" in text
    assert "pressure" not in text.lower()
    assert not hasattr(policy, "RiskFlag")


def test_rules_text_makes_an_explicit_legal_threat_a_legal_topic() -> None:
    text = rules_text()
    assert "threat of legal action" in text
    assert "lawyer" in text and "court" in text


def test_rules_text_says_a_party_writing_on_the_same_subject_continues_the_case() -> (
    None
):
    text = rules_text().lower()
    assert "party of an open case" in text
    assert "continues that case" in text


# --- phase 5a: send budget, approval cover, the case agent's rules text ---------------------


def test_the_send_budget_per_run_is_three() -> None:
    assert policy.MAX_SENDS_PER_RUN == 3


def test_an_approval_covers_a_quote_up_to_and_including_its_amount() -> None:
    assert policy.approval_covers(approved=240, quote=240)
    assert policy.approval_covers(approved=300, quote=240)
    assert not policy.approval_covers(approved=239.99, quote=240)


def test_agent_rules_text_adds_the_tool_rules_to_the_agency_rules() -> None:
    text = policy.agent_rules_text()
    assert rules_text() in text
    assert str(policy.MAX_SENDS_PER_RUN) in text
    assert "hand_over" in text
    assert "bank" in text
    assert "do not ask the landlord again" in text
    assert "flagged suspicious" in text
    assert "only through authorise_work" in text
    assert "ask the contractor for the price" in text
    assert "new email with a subject" in text


# --- phase 5b: the emergency acknowledgement -------------------------------------------------------


def test_the_emergency_acknowledgement_is_a_fixed_text_with_safety_advice() -> None:
    text = policy.emergency_ack_text("Leo Marsh")
    assert text.startswith("Dear Leo Marsh,")
    assert "member of staff" in text and "999" in text
    assert policy.emergency_ack_text(None).startswith("Hello,")
    assert policy.emergency_ack_text("Leo") == policy.emergency_ack_text("Leo")


def test_chase_after_is_shorter_for_more_urgent_cases() -> None:
    hours = policy.CHASE_AFTER
    assert set(hours) == set(policy.Urgency)
    assert 0 < hours[policy.Urgency.EMERGENCY] <= hours[policy.Urgency.URGENT]
    assert hours[policy.Urgency.URGENT] < hours[policy.Urgency.ROUTINE]
