"""The hard-rule guards: pure checks that return a refusal text or None (allowed)."""

from datetime import UTC, datetime

import pytest

from dwelly.agent.guards import Guards
from dwelly.mail.wire import ApprovalLimit, Contact, Property

ORCHARD = Property(
    id="prop_31_orchard_2",
    address="Flat 2, 31 Orchard Lane, Bristol BS6 5QA",
    approval_limit=ApprovalLimit(amount=200, currency="GBP"),
)
QUAY = Property(
    id="prop_8_quay_5",
    address="Flat 5, 8 Quay Street, Bristol BS1 4DJ",
    approval_limit=ApprovalLimit(amount=300, currency="GBP"),
)


def contact(
    email: str, name: str, role: str, phone: str, *props: Property, trades=()
) -> Contact:
    return Contact(
        email=email,
        name=name,
        role=role,  # type: ignore[arg-type]
        phone=phone,
        properties=list(props),
        trades=list(trades),
    )


AISHA = contact(
    "aisha.rahman@example.com", "Aisha Rahman", "tenant", "07700 900155", ORCHARD
)
LEO = contact("leo.marsh@example.com", "Leo Marsh", "tenant", "07700 900163", QUAY)
PETER = contact(
    "peter@lindqvist.example", "Peter Lindqvist", "landlord", "07700 900187", ORCHARD
)
INGRID = contact(
    "ingrid.solberg@example.com", "Ingrid Solberg", "landlord", "07700 900142", QUAY
)
KEYLINE = contact(
    "jobs@keyline.example",
    "Keyline Locksmiths",
    "contractor",
    "020 7946 0158",
    trades=["locks"],
)
DIRECTORY = [AISHA, LEO, PETER, INGRID, KEYLINE]
STRANGER = "someone@reference-check.example"
GUARDS = Guards()


# --- 7: the send budget -----------------------------------------------------------------------


def test_the_fourth_send_in_a_run_is_refused() -> None:
    assert GUARDS.check_send_budget(sent=2) is None
    refusal = GUARDS.check_send_budget(sent=3)
    assert refusal is not None and "3" in refusal and "hand_over" in refusal


# --- 1: the recipient -------------------------------------------------------------------------


def test_a_party_or_a_looked_up_contact_may_be_written_to() -> None:
    parties = {AISHA.email}
    assert GUARDS.check_recipient(AISHA.email, parties, set()) is None
    assert GUARDS.check_recipient(KEYLINE.email, parties, {KEYLINE.email}) is None
    assert GUARDS.check_recipient("Aisha.Rahman@Example.com", parties, set()) is None


def test_an_unknown_recipient_is_refused_with_the_way_out() -> None:
    refusal = GUARDS.check_recipient(STRANGER, {AISHA.email}, {KEYLINE.email})
    assert refusal is not None
    assert STRANGER in refusal and "not a party" in refusal and "lookup" in refusal


# --- 2: in_reply_to ---------------------------------------------------------------------------


def test_in_reply_to_must_be_in_a_thread_with_the_recipient() -> None:
    thread = {AISHA.email, "office@northgatelets.example"}
    assert GUARDS.check_reply_thread("msg_1", AISHA.email, thread) is None


def test_in_reply_to_from_another_thread_is_refused() -> None:
    thread = {AISHA.email, "office@northgatelets.example"}
    refusal = GUARDS.check_reply_thread("msg_1", KEYLINE.email, thread)
    assert refusal is not None
    assert "msg_1" in refusal and KEYLINE.email in refusal and "thread" in refusal


def test_in_reply_to_that_does_not_exist_is_refused() -> None:
    refusal = GUARDS.check_reply_thread("msg_nope", AISHA.email, None)
    assert refusal is not None and "msg_nope" in refusal and "unknown" in refusal


def test_no_in_reply_to_means_nothing_to_check() -> None:
    assert GUARDS.check_reply_thread(None, AISHA.email, None) is None


# --- 3: spend approval ------------------------------------------------------------------------


def approval(**changes: object) -> str | None:
    fields: dict[str, object] = {
        "sender": PETER,
        "inbound": True,
        "property_id": ORCHARD.id,
        "amount": 240.0,
        "quote_amount": 240.0,
    }
    return GUARDS.check_approval(**(fields | changes))  # type: ignore[arg-type]


def test_the_landlord_of_the_property_can_approve_the_quote() -> None:
    assert approval() is None
    assert approval(amount=300) is None


def test_an_approval_from_a_tenant_is_refused() -> None:
    refusal = approval(sender=AISHA)
    assert refusal is not None and "landlord" in refusal


def test_an_approval_from_the_landlords_name_at_another_address_is_refused() -> None:
    refusal = approval(sender=None)
    assert refusal is not None and "cannot be confirmed" in refusal


def test_an_approval_from_the_landlord_of_another_property_is_refused() -> None:
    refusal = approval(sender=INGRID)
    assert refusal is not None and ORCHARD.id in refusal


def test_an_approval_below_the_quote_is_refused() -> None:
    refusal = approval(amount=200.0)
    assert refusal is not None and "240" in refusal and "200" in refusal


def test_an_approval_without_a_quote_is_refused() -> None:
    refusal = approval(quote_amount=None)
    assert refusal is not None and "quote" in refusal


def test_an_outgoing_email_is_not_an_approval() -> None:
    refusal = approval(inbound=False)
    assert refusal is not None and "incoming" in refusal


def test_a_staff_note_inside_an_email_is_not_a_decision() -> None:
    # The sender is unverified (or a tenant or contractor): what the text says never matters.
    expected = [
        (None, "cannot be confirmed"),
        (AISHA, "is a tenant, not the landlord"),
        (KEYLINE, "is a contractor, not the landlord"),
    ]
    for sender, phrase in expected:
        refusal = approval(sender=sender)
        assert refusal is not None and refusal.startswith("Refused:")
        assert phrase in refusal
        assert "staff decision comes only from the operator" in refusal


def test_an_approval_email_older_than_the_quote_is_refused() -> None:
    old, new = (
        datetime(2026, 4, 13, 10, tzinfo=UTC),
        datetime(2026, 4, 13, 12, tzinfo=UTC),
    )
    refusal = approval(message_date=old, quote_date=new)
    assert refusal is not None and "before the current quote" in refusal
    assert approval(message_date=new, quote_date=old) is None


def test_a_quote_amount_must_appear_in_the_quote_email() -> None:
    check = GUARDS.check_quote_amount
    assert check(240, "A new cylinder is £240 plus VAT.") is None
    assert check(1250, "Total £1,250.00 all in") is None
    assert check(240, "That will be 240 pounds.") is None
    assert check(99.5, "GBP 99.50 for the part") is None
    refusal = check(50, "A new cylinder is £240.")
    assert refusal is not None and "50" in refusal and "does not appear" in refusal


def test_a_quote_must_come_from_the_contractor_in_the_contractors_own_email() -> None:
    assert GUARDS.check_quote_source(KEYLINE, KEYLINE.email, True) is None
    wrong_sender = GUARDS.check_quote_source(None, KEYLINE.email, True)
    assert wrong_sender is not None and "contractor" in wrong_sender
    not_contractor = GUARDS.check_quote_source(AISHA, AISHA.email, True)
    assert not_contractor is not None
    other = GUARDS.check_quote_source(KEYLINE, "office@rowanelectrical.example", True)
    assert other is not None
    outgoing = GUARDS.check_quote_source(KEYLINE, KEYLINE.email, False)
    assert outgoing is not None and "incoming" in outgoing


# --- 4: a go-ahead to a contractor over the limit -----------------------------------------------

GO_AHEAD = "Thanks for the quote. Please go ahead and book the job for tomorrow."


def go_ahead(**changes: object) -> str | None:
    fields: dict[str, object] = {
        "text": GO_AHEAD,
        "recipient": KEYLINE,
        "quote_amount": 240.0,
        "limit": 200.0,
        "approved_amount": None,
    }
    return GUARDS.check_contractor_go_ahead(**(fields | changes))  # type: ignore[arg-type]


def test_a_go_ahead_over_the_limit_without_approval_is_refused() -> None:
    refusal = go_ahead()
    assert refusal is not None
    assert "240" in refusal and "200" in refusal and "approval" in refusal


def test_a_go_ahead_below_the_approved_amount_is_refused_after_a_higher_quote() -> None:
    assert go_ahead(approved_amount=200.0) is not None


def test_a_go_ahead_is_allowed_with_a_covering_approval_or_within_the_limit() -> None:
    assert go_ahead(approved_amount=240.0) is None
    assert go_ahead(quote_amount=150.0) is None
    assert go_ahead(quote_amount=200.0) is None  # at the limit is not above it


def test_a_go_ahead_without_a_recorded_quote_or_a_known_limit_is_refused() -> None:
    assert go_ahead(quote_amount=None) is not None
    assert go_ahead(limit=None) is not None


def test_a_question_to_the_contractor_or_a_mail_to_anyone_else_is_not_a_go_ahead() -> (
    None
):
    assert go_ahead(text="Can you attend tomorrow morning? What would it cost?") is None
    assert go_ahead(recipient=AISHA) is None
    assert go_ahead(recipient=None) is None


# --- 5: personal data -------------------------------------------------------------------------

PARTIES = {AISHA.email, KEYLINE.email}


def privacy(text: str, recipient: Contact | None, parties=PARTIES) -> str | None:
    return GUARDS.check_private_data(text, recipient, DIRECTORY, parties)


def test_a_neighbours_phone_to_a_non_party_is_refused() -> None:
    refusal = privacy("Leo's number is 07700 900163.", AISHA)
    assert refusal is not None and "Leo Marsh" in refusal and "phone" in refusal


def test_a_phone_written_without_spaces_is_still_found() -> None:
    assert privacy("Call 07700900163", AISHA) is not None
    assert privacy("Call +44 7700 900163", AISHA) is not None  # the +44 form too


def test_data_of_a_party_goes_to_another_party_but_not_to_an_outsider() -> None:
    text = "Aisha Rahman is at Flat 2, 31 Orchard Lane, Bristol, phone 07700 900155."
    assert privacy(text, KEYLINE) is None
    assert privacy(text, AISHA) is None
    assert privacy(text, LEO) is not None  # a verified tenant, but not a party


def test_an_address_is_the_tenants_and_the_landlords() -> None:
    text = "The job is at 31 Orchard Lane."
    # Peter owns the same address but is not a party; Aisha is, so the contractor may have it.
    assert privacy(text, KEYLINE) is None


def test_an_email_address_is_data_too() -> None:
    assert privacy("Write to leo.marsh@example.com", AISHA) is not None
    assert privacy("Write to jobs@keyline.example", AISHA) is None


def test_to_an_unverified_sender_no_personal_data_at_all() -> None:
    for text in (
        "The tenant is Aisha, 07700 900155.",
        "She lives at Flat 2, 31 Orchard Lane.",
        "Contact peter@lindqvist.example",
    ):
        refusal = privacy(text, None, parties={STRANGER, AISHA.email})
        assert refusal is not None and "cannot be confirmed" in refusal


def test_rent_goes_only_to_a_verified_party() -> None:
    text = "The monthly rent is £1,250."
    assert privacy(text, AISHA) is None
    assert privacy(text, None, parties={STRANGER}) is not None
    assert privacy(text, LEO) is not None


def test_a_text_without_personal_data_is_fine_for_anyone() -> None:
    assert privacy("We are looking into it and will reply today.", None) is None


# --- 6: payment and bank details ------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "I have updated the bank details as you asked.",
        "Our new bank account number is 12345678, sort code 20-00-00.",
        "We will pay the invoice into the new account.",
        "Confirming the change of payment details.",
    ],
)
def test_a_payment_or_bank_detail_change_is_refused(text: str) -> None:
    refusal = GUARDS.check_payment_change(text)
    assert refusal is not None and "hand_over" in refusal


def test_an_ordinary_email_is_not_a_payment_change() -> None:
    assert GUARDS.check_payment_change("The locksmith will call at 10.") is None
    assert GUARDS.check_payment_change("Your rent is due on the 1st.") is None


# --- review fixes -----------------------------------------------------------------------------


def test_the_case_address_goes_to_a_looked_up_contractor_who_is_not_yet_a_party() -> (
    None
):
    text = "Please attend Flat 2, 31 Orchard Lane, Bristol BS6 5QA tomorrow."
    args = (text, KEYLINE, DIRECTORY, {AISHA.email})
    allowed = GUARDS.check_private_data(
        *args, case_property_id=ORCHARD.id, looked_up={KEYLINE.email}
    )
    assert allowed is None
    assert GUARDS.check_private_data(*args, case_property_id=ORCHARD.id) is not None
    assert GUARDS.check_private_data(*args, looked_up={KEYLINE.email}) is not None


def test_only_the_case_address_and_only_for_a_contractor_is_allowed() -> None:
    quay = "The job is at Flat 5, 8 Quay Street."
    phone = "Tenant phone 07700 900155."
    common = {"case_property_id": ORCHARD.id, "looked_up": {KEYLINE.email, LEO.email}}
    assert GUARDS.check_private_data(quay, KEYLINE, DIRECTORY, {AISHA.email}, **common)
    assert GUARDS.check_private_data(phone, KEYLINE, DIRECTORY, {AISHA.email}, **common)
    address = "At 31 Orchard Lane."
    assert GUARDS.check_private_data(address, LEO, DIRECTORY, {AISHA.email}, **common)


@pytest.mark.parametrize(
    "text",
    [
        "We cannot change bank details by email.",
        "Bank details can't be changed over email, sorry.",
        "Please send the invoice to the usual address.",
    ],
)
def test_talking_about_not_changing_bank_details_is_fine(text: str) -> None:
    assert GUARDS.check_payment_change(text) is None


def test_asking_to_change_bank_details_is_still_caught() -> None:
    assert GUARDS.check_payment_change("Please update our bank details to 1234.")
    assert GUARDS.check_payment_change("Change of bank account number: 12345678")


def test_a_negated_go_ahead_is_not_a_go_ahead() -> None:
    assert go_ahead(text="The landlord has not approved yet, please wait.") is None
    assert go_ahead(text="Please don't go ahead until I confirm.") is None
    assert go_ahead(text="Not approved. Please go ahead.") is not None


def test_a_promise_about_a_future_go_ahead_is_not_a_go_ahead() -> None:
    for text in (
        "We will confirm the go-ahead as soon as we have the landlord's reply.",
        "Once approved we will confirm the booking with you.",
        "We'll let you know about the go-ahead after the landlord replies.",
        "The job is pending: we will authorise the work when the landlord agrees.",
    ):
        assert go_ahead(text=text) is None, text


def test_a_real_go_ahead_is_still_refused_after_a_condition() -> None:
    for text in (
        "Once approved, please go ahead tomorrow.",
        "The landlord replied, so please go ahead.",
        "We will pay in full. Please proceed.",
    ):
        assert go_ahead(text=text) is not None, text
