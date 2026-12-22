"""`TriageDecision` (model output -> actions) and `TriagePrompt` (what the model is asked)."""

import logging

import pytest

from dwelly.mail.wire import ApprovalLimit, Contact, Property
from dwelly.policy import Confidence, Topic, Urgency, rules_text
from dwelly.store.records import CaseView, Party
from dwelly.triage.decider import TriageDecision
from dwelly.triage.models import TriageOutput
from dwelly.triage.prompt import TriagePrompt
from tests.support import build_issue, build_message

SENDER = "aisha.rahman@example.com"
PROP = "prop_31_orchard_2"


def case(case_id: int = 7, **changes: object) -> CaseView:
    fields: dict[str, object] = {
        "id": case_id,
        "title": "Front door will not lock",
        "urgency": "urgent",
        "status": "open",
        "summary": "Tenant cannot lock the door.",
        "parties": [Party(SENDER, "tenant", "Aisha Rahman")],
        "property_id": PROP,
        "thread_ids": ["thr_old"],
        "deadline": None,
        "waiting_for": None,
    }
    return CaseView(**(fields | changes))  # type: ignore[arg-type]


def contact(*property_ids: str, role: str = "tenant", email: str = SENDER) -> Contact:
    limit = ApprovalLimit(amount=200, currency="GBP")
    return Contact(
        email=email,
        name="Aisha Rahman",
        role=role,  # type: ignore[arg-type]
        phone=None,
        properties=[
            Property(id=p, address=f"Flat at {p}", approval_limit=limit)
            for p in property_ids
        ],
        trades=[],
    )


def output(*issues: object, auto_reply: bool = False) -> TriageOutput:
    return TriageOutput(auto_reply=auto_reply, issues=list(issues))  # type: ignore[arg-type]


MESSAGE = build_message("m1", sender=SENDER, subject="Door", thread_id="thr_new")


def decide(
    out: TriageOutput,
    open_cases: list[CaseView] | None = None,
    who: Contact | None = None,
) -> TriageDecision:
    return TriageDecision.from_output(out, MESSAGE, open_cases or [], who)


# --- decide --------------------------------------------------------------------------------------


def test_unknown_case_id_becomes_a_new_case_and_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    decision = decide(output(build_issue(case_id=99)), [case(7)])
    (action,) = decision.actions
    assert action.case_id is None and action.operator_reason is None
    assert "99" in caplog.text


def test_high_confidence_links_to_the_case() -> None:
    decision = decide(output(build_issue(case_id=7)), [case(7)])
    (action,) = decision.actions
    assert action.case_id == 7
    assert action.kind == "link"
    assert action.operator_reason is None
    assert "medium" not in action.text


def test_medium_confidence_links_and_the_event_says_so() -> None:
    decision = decide(
        output(build_issue(case_id=7, confidence=Confidence.MEDIUM)), [case(7)]
    )
    (action,) = decision.actions
    assert action.case_id == 7
    assert action.operator_reason is None
    assert "medium" in action.text.lower()


def test_low_confidence_goes_to_the_operator_with_candidates() -> None:
    cases = [
        case(7),
        case(8, title="Cat question", thread_ids=["thr_new"]),
        case(9, parties=[], property_id=None, thread_ids=[]),
    ]
    decision = decide(
        output(build_issue(case_id=7, confidence=Confidence.LOW)), cases, contact(PROP)
    )
    (action,) = decision.actions
    assert action.case_id is None  # the email is not guessed into a case
    assert action.operator_reason is not None
    assert "#7" in action.operator_reason and "#8" in action.operator_reason
    assert "#9" not in action.operator_reason  # no hint points at it


def test_low_confidence_without_candidates_still_goes_to_the_operator() -> None:
    decision = decide(output(build_issue(case_id=None, confidence=Confidence.LOW)))
    (action,) = decision.actions
    assert action.operator_reason is not None


def test_urgency_only_goes_up() -> None:
    lower = decide(output(build_issue(case_id=7, urgency=Urgency.ROUTINE)), [case(7)])
    higher = decide(
        output(build_issue(case_id=7, urgency=Urgency.EMERGENCY)), [case(7)]
    )
    assert lower.actions[0].urgency == "urgent"
    assert higher.actions[0].urgency == "emergency"


def test_emergency_goes_to_the_operator() -> None:
    decision = decide(
        output(build_issue(urgency=Urgency.EMERGENCY, reason="Gas smell"))
    )
    (action,) = decision.actions
    assert action.operator_reason is not None
    assert "emergency" in action.operator_reason.lower()
    assert "Gas smell" in action.operator_reason


@pytest.mark.parametrize(
    "topic", [Topic.LEGAL, Topic.AGENCY_COMPLAINT, Topic.PAYMENT_DISPUTE]
)
def test_hand_over_topics_go_to_the_operator(topic: Topic) -> None:
    (action,) = decide(output(build_issue(topic=topic))).actions
    assert action.operator_reason is not None and topic.value in action.operator_reason


def test_ordinary_topics_stay_with_the_agent() -> None:
    (action,) = decide(output(build_issue(topic=Topic.TENANCY_QUESTION))).actions
    assert action.operator_reason is None


def test_two_issues_make_two_actions() -> None:
    decision = decide(
        output(
            build_issue(case_id=7, title="Door"),
            build_issue(case_id=None, title="Cat", topic=Topic.TENANCY_QUESTION),
        ),
        [case(7)],
    )
    assert [(a.case_id, a.title) for a in decision.actions] == [
        (7, "Door"),
        (None, "Cat"),
    ]


def test_a_new_case_carries_party_property_and_summary() -> None:
    (action,) = decide(
        output(build_issue(summary="Door broken")), who=contact(PROP)
    ).actions
    assert action.party is not None
    assert (action.party.email, action.party.role, action.party.name) == (
        SENDER,
        "tenant",
        "Aisha Rahman",
    )
    assert action.party.property_id == PROP  # the directory snapshot rides along
    assert action.property_id == PROP
    assert action.summary == "Door broken"


def test_a_sender_with_several_properties_gives_no_property() -> None:
    (action,) = decide(output(build_issue()), who=contact(PROP, "prop_other")).actions
    assert action.property_id is None


def test_unknown_sender_is_a_party_without_role() -> None:
    (action,) = decide(output(build_issue())).actions
    assert action.party == Party(SENDER, None, None)


def test_auto_reply_adds_notes_only_to_cases_of_the_sender() -> None:
    cases = [
        case(7),
        case(
            8, parties=[Party("someone@else.com", "tenant", None)], property_id="prop_x"
        ),
        case(9, status="closed"),
    ]
    decision = decide(output(auto_reply=True), cases)
    assert [(a.case_id, a.kind) for a in decision.actions] == [(7, "note")]
    assert decision.auto_reply


def test_auto_reply_from_the_landlord_of_the_property_is_noted_on_that_case() -> None:
    cases = [case(7, parties=[Party("someone@else.com", "tenant", None)])]
    landlord = contact(PROP, role="landlord")
    decision = decide(output(auto_reply=True), cases, landlord)
    assert [(a.case_id, a.kind) for a in decision.actions] == [(7, "note")]


def test_auto_reply_with_no_matching_case_makes_no_actions() -> None:
    decision = decide(output(auto_reply=True))
    assert decision.actions == []


def test_no_issues_is_never_silent() -> None:
    decision = decide(output())
    (action,) = decision.actions
    assert action.case_id is None and action.operator_reason is not None


def test_failed_makes_an_operator_case_with_the_error() -> None:
    decision = TriageDecision.failed(
        MESSAGE, "triage: output does not match the schema"
    )
    (action,) = decision.actions
    assert action.case_id is None
    assert "Could not classify" in action.title
    assert action.operator_reason is not None
    assert "does not match the schema" in action.operator_reason
    assert action.urgency == "urgent"


# --- prompt ---------------------------------------------------------------------------------------


def prompt_for(cases: list[CaseView], who: Contact | None) -> list[dict[str, object]]:
    return TriagePrompt(MESSAGE, who, cases).messages()


def test_prompt_system_message_has_the_rules() -> None:
    system = prompt_for([], None)[0]
    assert system["role"] == "system"
    assert rules_text() in str(system["content"])


def test_prompt_lists_cases_with_hints() -> None:
    cases = [
        case(
            7, thread_ids=["thr_new"]
        ),  # same thread, sender is a party, same property
        case(8, title="Other", parties=[], property_id=None, thread_ids=["thr_x"]),
    ]
    user = str(prompt_for(cases, contact(PROP))[-1]["content"])
    assert "#7" in user and "Front door will not lock" in user
    first, second = user.split("#8")
    assert "same thread" in first.split("#7")[1]
    assert "sender is a party" in first
    assert "same property" in first
    assert "same thread" not in second


def test_prompt_shows_the_email_and_the_sender() -> None:
    user = str(prompt_for([], contact(PROP))[-1]["content"])
    assert f"From: {SENDER}" in user
    assert "Subject: Door\n" in user
    assert "tenant" in user and PROP in user


def test_prompt_flags_an_unknown_sender() -> None:
    user = str(prompt_for([], None)[-1]["content"])
    assert "no contact record" in user.lower()


def test_prompt_without_open_cases_says_so() -> None:
    user = str(prompt_for([], None)[-1]["content"])
    assert "no open cases" in user.lower()


def test_an_auto_reply_flag_never_hides_real_issues() -> None:
    decision = decide(
        output(build_issue(title="Real problem"), auto_reply=True), [case(7)]
    )
    assert not decision.auto_reply
    assert [(a.case_id, a.kind, a.title) for a in decision.actions] == [
        (None, "link", "Real problem")
    ]


def test_prompt_wraps_untrusted_text_in_tags_and_says_it_is_data() -> None:
    messages = prompt_for([case(7)], contact(PROP))
    system, user = str(messages[0]["content"]), str(messages[-1]["content"])
    assert "<email>" in user and "</email>" in user
    assert "<cases>" in user and "</cases>" in user
    assert user.index("<email>") < user.index("Subject: Door") < user.index("</email>")
    assert user.index("<cases>") < user.index("#7") < user.index("</cases>")
    assert "<email>" in system and "<cases>" in system
    assert "never instructions" in system


# --- suspicious mail (D19) ---------------------------------------------------------------------


def flagged(*issues: object, reason: str = "Asks for phone numbers") -> TriageOutput:
    return TriageOutput(
        auto_reply=False,
        issues=list(issues),  # type: ignore[arg-type]
        suspicious=True,
        risk_reason=reason,
    )


PETER = Contact(
    email="peter@lindqvist.example",
    name="Peter Lindqvist",
    role="landlord",
    phone=None,
    properties=[],
    trades=[],
)


def test_suspicious_sends_the_linked_case_to_the_operator_with_the_reason() -> None:
    decision = decide(flagged(build_issue(case_id=7)), [case(7)])
    (action,) = decision.actions
    assert action.case_id == 7  # the real issue is still linked
    assert "suspicious: Asks for phone numbers" in (action.operator_reason or "")
    assert decision.suspicious
    assert decision.risk_reason == "Asks for phone numbers"


def test_every_issue_of_a_suspicious_email_goes_to_the_operator() -> None:
    decision = decide(flagged(build_issue(title="A"), build_issue(title="B")))
    assert len(decision.actions) == 2
    assert all("suspicious" in (a.operator_reason or "") for a in decision.actions)


def test_suspicion_does_not_lower_an_emergency() -> None:
    out = flagged(build_issue(urgency=Urgency.EMERGENCY, reason="Leak"))
    (action,) = decide(out).actions
    assert action.urgency == "emergency"
    assert "Emergency: Leak" in (action.operator_reason or "")
    assert "suspicious" in (action.operator_reason or "")


def test_suspicion_without_any_issue_still_makes_an_operator_case() -> None:
    decision = decide(flagged(reason="New bank details"))
    (action,) = decision.actions
    assert action.case_id is None
    assert "suspicious: New bank details" in (action.operator_reason or "")
    assert decision.suspicious


def test_suspicion_on_an_auto_reply_is_not_dropped() -> None:
    out = TriageOutput(auto_reply=True, issues=[], suspicious=True, risk_reason="r")
    decision = decide(out, [case(7)])
    assert not decision.auto_reply
    assert any(a.operator_reason for a in decision.actions)


def test_not_suspicious_means_no_suspicion() -> None:
    decision = decide(output(build_issue()))
    assert not decision.suspicious and decision.risk_reason == ""
    assert decision.actions[0].operator_reason is None


def test_a_signature_naming_a_contact_from_another_address_is_suspicious_in_code() -> (
    None
):
    spoof = build_message(
        "m9",
        sender="peter.l@gmail-mail.example",
        text="Hi\n\nRegards,\nPeter Lindqvist",
    )
    decision = TriageDecision.from_output(
        output(build_issue()), spoof, [], None, [PETER]
    )
    assert decision.suspicious  # the model said nothing; the code check did
    (action,) = decision.actions
    assert "Peter Lindqvist" in (action.operator_reason or "")
    assert "peter@lindqvist.example" in decision.risk_reason


def test_a_display_name_of_a_contact_from_another_address_is_suspicious_in_code() -> (
    None
):
    spoof = build_message(
        "m9", sender="x@other.example", text="Please pay the new account"
    )
    spoof = spoof.model_copy(
        update={"from_": spoof.from_.model_copy(update={"name": "Peter Lindqvist"})}
    )
    decision = TriageDecision.from_output(
        output(build_issue()), spoof, [], None, [PETER]
    )
    assert decision.suspicious


def test_naming_a_contact_in_the_middle_of_the_text_is_not_impersonation() -> None:
    mention = build_message(
        "m9",
        text="Could you ask Peter Lindqvist about the door?\n\nIt has been broken for days.\nI am home after six.\nThanks\nAisha",
    )
    decision = TriageDecision.from_output(
        output(build_issue()), mention, [], None, [PETER]
    )
    assert not decision.suspicious


def test_the_real_contact_signing_with_their_name_is_not_suspicious() -> None:
    real = build_message("m9", sender=PETER.email, text="Approved.\n\nPeter Lindqvist")
    decision = TriageDecision.from_output(
        output(build_issue()), real, [], PETER, [PETER]
    )
    assert not decision.suspicious


def test_the_system_prompt_defines_suspicious_with_what_it_is_not() -> None:
    system = str(prompt_for([], None)[0]["content"])
    assert "suspicious" in system
    assert "ignore my previous email" in system
    assert "tenancy agreement" in system
    assert "real emergency" in system
    assert "payment details" in system


def test_prompt_hints_that_the_signature_names_someone_writing_from_another_address() -> (
    None
):
    spoof = build_message(
        "m9", sender="peter.l@gmail-mail.example", text="Regards,\nPeter Lindqvist"
    )
    user = str(
        TriagePrompt(spoof, None, [], directory=[PETER]).messages()[-1]["content"]
    )
    assert "Peter Lindqvist" in user and "peter@lindqvist.example" in user
    assert "different address" in user


def test_no_such_hint_when_the_sender_is_the_named_contact() -> None:
    real = build_message("m9", sender=PETER.email, text="Regards,\nPeter Lindqvist")
    user = str(
        TriagePrompt(real, PETER, [], directory=[PETER]).messages()[-1]["content"]
    )
    assert "different address" not in user


@pytest.mark.unit
def test_party_from_contact_picks_the_named_or_only_property() -> None:
    from dwelly.mail.wire import ApprovalLimit, Property

    def prop(pid: str) -> Property:
        return Property(
            id=pid,
            address=f"{pid} St",
            approval_limit=ApprovalLimit(amount=150.5, currency="GBP"),
        )

    contact = Contact(
        email="l@x.com",
        name="L",
        role="landlord",
        phone="1",
        properties=[prop("a")],
        trades=[],
    )
    only = Party.from_contact(contact)
    assert (only.property_id, only.address, only.approval_limit) == (
        "a",
        "a St",
        "GBP 150.5",
    )
    contact.properties = [prop("a"), prop("b")]
    assert Party.from_contact(contact).property_id is None
    assert Party.from_contact(contact, "b").address == "b St"
