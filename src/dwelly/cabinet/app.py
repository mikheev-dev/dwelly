"""The Streamlit script of the operator cabinet (run: `streamlit run src/dwelly/cabinet/app.py`).

Pages (kept in `st.session_state["page"]`): overview, case, usage. Everything that comes from
emails or models is shown with `st.text` / `st.code`, never as markdown or HTML. The pages that
change refresh themselves every few seconds through `st.fragment(run_every=...)`.
"""

import asyncio
import json
import logging
from collections.abc import Coroutine
from typing import Any

import asyncpg
import streamlit as st

from dwelly.cabinet.queries import CabinetQueries, CaseDetail, Overview
from dwelly.cabinet.view import (
    CaseCard,
    ago_text,
    deadline_text,
    event_label,
    order_cards,
    state_label,
    waiting_text,
)
from dwelly.config import CabinetSettings, ConfigError

logger = logging.getLogger("dwelly.cabinet")

REFRESH = "3s"
URGENCY_BADGES = {"emergency": "EMERGENCY", "urgent": "URGENT", "routine": "routine"}


def run[T](coroutine: Coroutine[Any, Any, T]) -> T:
    """Streamlit is sync: each database call gets its own short event loop.

    A database that is not ready yet (down, or the agent has not created the tables) shows a
    message and stops this run; the page tries again at the next refresh.
    """
    try:
        return asyncio.run(coroutine)
    except (OSError, TimeoutError, asyncpg.UndefinedTableError) as error:
        logger.warning("database not ready: %s", type(error).__name__)
        st.warning(
            "The database is not ready yet (the agent creates the tables at start)."
        )
        st.stop()


def queries() -> CabinetQueries:
    """The database access, built from the environment; a bad setting stops the page with a message."""
    try:
        settings = CabinetSettings.load()
    except ConfigError as error:
        st.error(str(error))
        st.stop()
    return CabinetQueries(
        settings.database_url.get_secret_value(), settings.schema_name
    )


def open_case(case_id: int) -> None:
    """Button callback: go to the case page."""
    st.session_state["page"] = "case"
    st.session_state["case_id"] = case_id


def go(page: str) -> None:
    """Button callback: go to a page."""
    st.session_state["page"] = page


def render_card(card: CaseCard, overview: Overview) -> None:
    """One case row: urgency, title, state, waiting, deadline and a button to open it."""
    parts = [
        URGENCY_BADGES[card.urgency],
        state_label(card),
        waiting_text(card, overview.now),
        deadline_text(card, overview.now),
    ]
    with st.container(border=True):
        st.text(f"#{card.id}  {card.title}")
        st.text("  |  ".join(part for part in parts if part))
        if st.button("Open", key=f"open_{card.id}"):
            open_case(card.id)
            st.rerun()  # a button in a fragment reruns only the fragment; the page must change


@st.fragment(run_every=REFRESH)
def overview_page() -> None:
    """The banner for cases that need a person, then every other case in order."""
    overview = run(queries().overview())
    cards = order_cards(overview.cards)
    needs = [card for card in cards if card.status == "needs_operator"]
    st.subheader(f"Needs a person ({len(needs)})")
    for card in needs:
        reason = card.waiting_for or "no reason recorded"
        ago = ago_text(overview.now, card.last_activity)
        st.text(f"The agent stopped: {reason}" + (f", {ago}" if ago else ""))
        render_card(card, overview)
    st.subheader("All cases")
    for card in cards:
        if card.status != "needs_operator":
            render_card(card, overview)


def render_timeline(detail: CaseDetail) -> None:
    """Emails (all threads, labelled) and events in one list, oldest first."""
    for item in detail.timeline:
        when = item.when.strftime("%d %b %H:%M") if item.when else "?"
        with st.container(border=True):
            if item.message_id is not None:
                arrow = "from" if item.kind == "inbound" else "to"
                who = (
                    item.sender
                    if item.kind == "inbound"
                    else ", ".join(item.recipients or [])
                )
                st.text(
                    f"{when}  EMAIL {item.kind}  {arrow} {who}  [thread {item.thread_id}]"
                )
                st.text(f"Subject: {item.title}")
                st.text(item.text)
                if item.suspicious:
                    st.text(f"FLAGGED: {item.risk_reason or 'suspicious'}")
                    st.button(
                        "Not suspicious",
                        key=f"not_suspicious_{item.message_id}",
                        on_click=mark_not_suspicious,
                        args=(detail.card.id, item.message_id),
                    )
            else:
                st.text(f"{when}  {event_label(item.kind)}")
                if item.text:
                    st.text(item.text)
                if item.data:
                    st.code(
                        json.dumps(item.data, indent=2, default=str), language="json"
                    )


def mark_not_suspicious(case_id: int, message_id: str) -> None:
    """Button callback: clear the flag."""
    run(queries().not_suspicious(case_id, message_id))


def render_calls(detail: CaseDetail) -> None:
    """Model calls of the case; the request and response open on demand."""
    st.subheader("Model calls")
    for number, call in enumerate(detail.calls, start=1):
        tokens = f"{call.prompt_tokens} in / {call.completion_tokens} out"
        error = f"  ERROR: {call.error}" if call.error else ""
        st.text(
            f"{number}. {call.purpose}  {call.model}  {tokens}  {call.latency_ms} ms  "
            f"${call.cost:.4f}{error}"
        )
        with st.expander(f"Request and response of call {number}"):
            st.code(json.dumps(call.request, indent=2, default=str), language="json")
            st.code(json.dumps(call.response, indent=2, default=str), language="json")


@st.fragment(run_every=REFRESH)
def case_body(case_id: int) -> None:
    """The refreshing part of the case page: header, people, timeline, calls."""
    detail = run(queries().case_detail(case_id))
    if detail is None:
        st.error("This case does not exist.")
        return
    card = detail.card
    st.text(f"#{card.id}  {card.title}")
    st.text(f"{URGENCY_BADGES[card.urgency]}  |  {state_label(card)}  |  {card.status}")
    reason = card.waiting_for
    if card.status == "needs_operator" and reason:
        st.text(f"Why the agent stopped: {reason}")
    for line in (waiting_text(card, detail.now), deadline_text(card, detail.now)):
        if line:
            st.text(line)
    if card.quote_amount is not None:
        st.text(f"Quote: £{card.quote_amount:g}")
    if card.summary:
        st.text(f"Summary: {card.summary}")
    st.subheader("People")
    for party in detail.parties:
        st.text(f"{party.role or 'unknown role'}: {party.name or ''} <{party.email}>")
    st.subheader("Timeline")
    render_timeline(detail)
    render_calls(detail)


def decide(case_id: int, kind: str) -> None:
    """Button callback: write the decision with the typed text; a failure is shown, not raised."""
    text = st.session_state.get("decision_text", "")
    try:
        run(queries().decide(case_id, kind, text))
    except ValueError as error:
        st.session_state["notice"] = str(error)
        return
    st.session_state["decision_text"] = ""
    st.session_state["notice"] = f"Recorded: {kind}"


def take_over(case_id: int) -> None:
    """Button callback: the operator takes the case."""
    run(queries().take_over(case_id))
    st.session_state["notice"] = "Taken over; the agent will not touch this case."


def return_to_agent(case_id: int) -> None:
    """Button callback: give the case back to the agent with the typed text as an instruction."""
    try:
        run(
            queries().return_to_agent(
                case_id, st.session_state.get("decision_text", "")
            )
        )
    except ValueError as error:
        st.session_state["notice"] = str(error)
        return
    st.session_state["decision_text"] = ""
    st.session_state["notice"] = "Returned to the agent."


def decision_panel(case_id: int) -> None:
    """Free text and the buttons; each button writes one decision (see `CabinetQueries`)."""
    st.subheader("Decision")
    st.text_area("Text for the agent or the person", key="decision_text", height=100)
    labels = [
        ("approve", "Approve"),
        ("decline", "Decline"),
        ("send_text", "Reply to the person with this text"),
        ("instruction", "Instruct the agent"),
        ("close", "Close"),
    ]
    columns = st.columns(len(labels))
    for column, (kind, label) in zip(columns, labels, strict=True):
        column.button(label, key=kind, on_click=decide, args=(case_id, kind))
    left, right = st.columns(2)
    left.button("Take over", key="take_over", on_click=take_over, args=(case_id,))
    right.button(
        "Return to agent",
        key="return_to_agent",
        on_click=return_to_agent,
        args=(case_id,),
    )
    notice = st.session_state.pop("notice", None)
    if notice:
        st.text(notice)


def case_page() -> None:
    """One case: the live body, then the decision panel."""
    st.button("Back to all cases", on_click=go, args=("overview",))
    case_id = st.session_state.get("case_id")
    if case_id is None:
        st.error("No case selected.")
        return
    decision_panel(case_id)
    case_body(case_id)


@st.fragment(run_every=REFRESH)
def usage_page() -> None:
    """Calls, tokens and estimated cost per model and purpose."""
    st.subheader("Usage")
    rows = run(queries().usage())
    st.dataframe(
        [
            {
                "model": r.model,
                "purpose": r.purpose,
                "calls": r.calls,
                "prompt tokens": r.prompt_tokens,
                "completion tokens": r.completion_tokens,
                "cost, USD": round(r.cost, 4),
            }
            for r in rows
        ],
        hide_index=True,
    )
    st.metric("Estimated total, USD", f"{sum(r.cost for r in rows):.4f}")


def main() -> None:
    """Entry of the script: a sidebar and the selected page."""
    st.set_page_config(page_title="Dwelly cabinet", layout="wide")
    st.session_state.setdefault("page", "overview")
    with st.sidebar:
        st.title("Dwelly cabinet")
        st.button("Cases", on_click=go, args=("overview",))
        st.button("Usage", on_click=go, args=("usage",))
    page = st.session_state["page"]
    if page == "case":
        case_page()
    elif page == "usage":
        usage_page()
    else:
        overview_page()


main()
