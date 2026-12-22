"""The Streamlit script of the operator cabinet (run: `streamlit run src/dwelly/cabinet/app.py`).

Pages (kept in `st.session_state["page"]`): cases (the list), case, live, usage. Layout only:
the texts come from `view`, the data from `queries`. Text that came from emails or models is shown
with `st.text` / `st.code`, or through `view.md` (every markdown character escaped) inside styled
markdown, never as live markdown or HTML. The parts that change refresh themselves through
`st.fragment(run_every=...)`; decision forms stay outside the fragments, so typed text is never lost.
"""

import asyncio
import json
import logging
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Any

import asyncpg
import streamlit as st
from streamlit.delta_generator import DeltaGenerator

from dwelly.agent.prompt import strip_quoted
from dwelly.cabinet.queries import (
    CabinetQueries,
    CallRow,
    CaseDetail,
    Overview,
    TimelineItem,
)
from dwelly.cabinet.view import (
    FEED_GROUPS,
    PURPOSE_LABELS,
    URGENCY_BADGES,
    CaseCard,
    FeedRow,
    MailText,
    call_detail,
    deadline_badge,
    deadline_text,
    event_view,
    humanize,
    is_overdue,
    md,
    order_cards,
    overdue_banner,
    property_text,
    state_text,
    stop_reason,
)
from dwelly.core.config import CabinetSettings, ConfigError
from dwelly.store.records import Party

logger = logging.getLogger("dwelly.cabinet")

REFRESH = "3s"
LIVE_REFRESH = "2s"
FEED_LIMIT = 60
PAGES = {
    "overview": (":material/inbox:", "Cases"),
    "live": (":material/monitoring:", "Live"),
    "usage": (":material/payments:", "Usage"),
}
# Every decision form's text box; all are cleared when another case is opened.
TEXT_KEYS = (
    "text_send_text",
    "text_instruction",
    "text_approve",
    "text_decline",
    "text_close",
    "text_return",
    "text_close_manual",
)
GROUP_COLORS = {
    "mail": "blue",
    "triage": "violet",
    "agent": "green",
    "model": "orange",
    "tool": "gray",
    "operator": "primary",
}
ALERT_ICONS = {":material/block:", ":material/error:"}
# Events that change the case are shown full size; the rest are small grey lines.
KEY_KINDS = {
    "handover",
    "operator_decision",
    "take_over",
    "operator_closed",
    "quote",
    "approval",
    "authorised",
    "close",
}
ROW = [1.1, 0.5, 5.2, 1.8, 3.2, 1.5, 0.9]  # the case list's columns


def run[T](coroutine: Coroutine[Any, Any, T]) -> T:
    """Streamlit is sync: each database call gets its own short event loop.

    A database that is not ready yet (down, or the agent has not created the tables) shows a
    message and stops this run; the page tries again at the next refresh.
    """
    try:
        return asyncio.run(coroutine)
    except (OSError, TimeoutError, asyncpg.PostgresError) as error:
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


def when_text(when: datetime | None) -> str:
    """A sim time as the pages show it."""
    return when.strftime("%d %b %H:%M") if when else "time unknown"


def urgency_badge(urgency: str) -> None:
    """The coloured urgency pill."""
    label, color = URGENCY_BADGES[urgency]
    st.badge(label, color=color)  # type: ignore[arg-type]


# --- navigation -------------------------------------------------------------------------------------


def open_case(case_id: int) -> None:
    """Go to the case page with clean forms (text typed for another case must not carry over)."""
    st.session_state["page"] = "case"
    st.session_state["case_id"] = case_id
    for key in TEXT_KEYS:
        st.session_state[key] = ""
    st.session_state.pop("send_to", None)  # another case has other parties
    st.session_state.pop("notice", None)
    st.session_state["show_calls"] = False


def go(page: str) -> None:
    """Button callback: go to a page."""
    st.session_state["page"] = page


def sidebar() -> None:
    """The app name and the page buttons (the current page is highlighted)."""
    current = st.session_state["page"]
    with st.sidebar:
        st.markdown("## :material/apartment: Dwelly")
        st.caption("Operator cabinet")
        for page, (icon, label) in PAGES.items():
            active = current == page or (current == "case" and page == "overview")
            st.button(
                label,
                key=f"nav_{page}",
                icon=icon,
                type="primary" if active else "tertiary",
                on_click=go,
                args=(page,),
                width="stretch",
            )


# --- the case list ----------------------------------------------------------------------------------


def list_header() -> None:
    """Column titles of the case list."""
    titles = ["Urgency", "#", "Case", "From", "State", "Due", ""]
    for column, title in zip(st.columns(ROW), titles, strict=True):
        column.caption(title)


def render_row(card: CaseCard, overview: Overview, with_reason: bool) -> None:
    """One case on one line: urgency, number, title (and why it stopped), who, state, timing."""
    overdue = is_overdue(card, overview.now)
    columns = st.columns(ROW, vertical_alignment="center")
    with columns[0]:
        if overdue:  # a red bar left of the row; the markdown renders inside this cell
            st.markdown(":red[▌]")
        urgency_badge(card.urgency)
    columns[1].markdown(f"**{card.id}**")
    with columns[2]:
        st.markdown(f"**{md(card.title)}**")
        reason = stop_reason(card, overview.addresses) if with_reason else None
        if reason:
            st.caption(md(reason))
    columns[3].markdown(md(card.author or "—"))
    columns[4].markdown(md(state_text(card, overview.now)))
    badge = deadline_badge(card, overview.now)
    if badge:
        columns[5].badge(badge[0], color=badge[1])  # type: ignore[arg-type]
    if columns[6].button("Open", key=f"open_{card.id}"):
        open_case(card.id)
        st.rerun()  # a button in a fragment reruns only the fragment; the page must change


def case_section(cards: list[CaseCard], overview: Overview, with_reason: bool) -> None:
    """A bordered table of cases."""
    with st.container(border=True):
        list_header()
        for card in cards:
            render_row(card, overview, with_reason)


@st.fragment(run_every=REFRESH)
def overview_page() -> None:
    """Cases that need a person first, then the agent's, then the closed ones (folded)."""
    overview = run(queries().overview())
    cards = order_cards(overview.cards, overview.now)
    needs = [c for c in cards if c.status == "needs_operator"]
    closed = [c for c in cards if c.status == "closed"]
    others = [c for c in cards if c.status not in ("needs_operator", "closed")]
    st.title("Cases")
    late = sum(is_overdue(c, overview.now) for c in cards)
    st.caption(
        f"Simulated time {when_text(overview.now)} · {len(needs)} need a person · "
        f"{len(others)} with the agent or taken over · {len(closed)} closed"
    )
    if late:
        st.error(f"{late} overdue", icon=":material/alarm:")
    st.subheader(f"Needs a person ({len(needs)})")
    if needs:
        case_section(needs, overview, with_reason=True)
    else:
        st.caption("Nothing needs you right now.")
    st.subheader(f"With the agent ({len(others)})")
    if others:
        case_section(others, overview, with_reason=False)
    else:
        st.caption("No open cases.")
    if closed:
        with st.expander(f"Closed ({len(closed)})"):
            case_section(closed, overview, with_reason=False)


# --- the case page ----------------------------------------------------------------------------------


def people_line(parties: list[Party]) -> str:
    """The case's people, escaped for markdown: `name (role) · ...`."""
    return " · ".join(
        f"{md(p.name or p.email)} :gray[({md(p.role or 'role unknown')}"
        f"{', ' + md(p.phone) if p.phone else ''}"
        f"{', limit ' + md(p.approval_limit) if p.approval_limit else ''})]"
        for p in parties
    )


def case_header(detail: CaseDetail) -> None:
    """Title, pills, address, people and, when the agent stopped, why."""
    card = detail.card
    st.markdown(f"## {md(card.title)}")
    with st.container(horizontal=True, vertical_alignment="center"):
        urgency_badge(card.urgency)
        st.badge(f"Case {card.id}", color="gray")
        st.badge(md(state_text(card, detail.now)), color="blue")
        due = deadline_text(card, detail.now)
        if due:
            st.badge(md(due), color="gray", icon=":material/schedule:")
    banner = overdue_banner(card, detail.now)
    if banner:
        st.error(md(banner), icon=":material/alarm:")
    address = property_text(card.property_id, detail.addresses)
    if address:
        st.markdown(f":material/home: {md(address)}")
    if detail.parties:
        st.markdown(f":material/group: {people_line(detail.parties)}")
    reason = stop_reason(card, detail.addresses)
    if reason:
        box = st.error if card.urgency == "emergency" else st.warning
        box(f"**Why the agent stopped:** {md(reason)}", icon=":material/front_hand:")
    if card.summary:
        st.caption(f"Summary: {md(humanize(card.summary, detail.addresses))}")


def party_label(address: str | None, parties: list[Party]) -> str:
    """`Name (role)` for an address of the case, else the address."""
    for party in parties:
        if address and party.email.lower() == address.lower():
            role = f" ({party.role})" if party.role else ""
            return f"{party.name or party.email}{role}"
    return address or "someone"


def render_email(item: TimelineItem, detail: CaseDetail) -> None:
    """An email as a chat message: people with a person avatar, the agency with its own."""
    if item.kind == "inbound":
        who = party_label(item.sender, detail.parties)
        if item.sender_name and who == item.sender:
            who = item.sender_name
        bubble = st.chat_message("user", avatar=":material/person:")
        head = f"**{md(who)}**"
    else:
        names = ", ".join(party_label(a, detail.parties) for a in item.recipients or [])
        bubble = st.chat_message("assistant", avatar=":material/support_agent:")
        head = f"**Agency** → {md(names)}"
    with bubble:
        st.markdown(f"{head} :gray[· {md(when_text(item.when))}]")
        st.text(f"Subject: {item.title}")
        body = strip_quoted(item.text) or item.text
        st.text(body)
        if body != item.text:
            with st.expander("Full email with the quoted history"):
                st.text(item.text)
        if item.suspicious:
            st.error(
                f"Flagged as suspicious: {md(item.risk_reason or 'no reason given')}",
                icon=":material/gpp_maybe:",
            )
            st.button(
                "Not suspicious",
                key=f"not_suspicious_{item.message_id}",
                on_click=mark_not_suspicious,
                args=(detail.card.id, item.message_id),
            )


def render_event(item: TimelineItem, detail: CaseDetail) -> None:
    """An agent or operator event on one line: full size when it changes the case."""
    view = event_view(item.kind, item.text, item.data, detail.addresses)
    if view is None:
        return
    text = f" — {md(view.detail)}" if view.detail else ""
    line = f"{view.icon} **{md(view.title)}**{text} :gray[· {md(when_text(item.when))}]"
    if item.kind in KEY_KINDS:
        st.markdown(line)
    elif view.icon in ALERT_ICONS:
        st.caption(f":red[{line}]")
    else:
        st.caption(line)


@st.fragment(run_every=REFRESH)
def case_body(case_id: int) -> None:
    """The refreshing part of the case page: the header, then the conversation and events."""
    detail = run(queries().case_detail(case_id))
    if detail is None:
        st.error("This case does not exist.")
        return
    case_header(detail)
    st.subheader("Conversation")
    with st.container(height=560, border=True, autoscroll=True):
        if not detail.timeline:
            st.caption("Nothing yet.")
        for item in detail.timeline:
            if item.message_id is not None:
                render_email(item, detail)
            else:
                render_event(item, detail)


def render_call(call: CallRow, number: int | None = None) -> None:
    """One model call: what it was, the prompt message by message, the response."""
    title = PURPOSE_LABELS.get(call.purpose, call.purpose)
    prefix = f"{number}. " if number is not None else ""
    stats = call_detail(
        call.prompt_tokens,
        call.completion_tokens,
        call.latency_ms,
        call.cost,
        call.error,
    )
    st.markdown(f"{prefix}**{md(title)}** · {md(call.model)} :gray[· {md(stats)}]")
    messages = call.request.get("messages") or []
    with st.expander(f"Prompt ({len(messages)} messages)"):
        for message in messages:
            st.caption(md(str(message.get("role", "?"))))
            content = str(message.get("content") or "")
            if message.get("tool_calls"):
                content += "\n" + json.dumps(message["tool_calls"], indent=2)
            st.code(content, language=None, wrap_lines=True)
        st.caption("Raw request")
        st.code(json.dumps(call.request, indent=2, default=str), language="json")
    with st.expander("Response"):
        st.code(json.dumps(call.response, indent=2, default=str), language="json")


def render_calls(case_id: int) -> None:
    """Model calls of the case, loaded only while the toggle is on (they are heavy)."""
    if not st.toggle("Show the model calls of this case", key="show_calls"):
        return
    for number, call in enumerate(run(queries().case_calls(case_id)), start=1):
        render_call(call, number)


def act(action: Coroutine[Any, Any, None], done: str) -> bool:
    """Run a write for a button callback; a refusal becomes a notice, never a traceback."""
    try:
        run(action)
    except (ValueError, LookupError) as error:
        st.session_state["notice"] = (False, str(error))
        return False
    st.session_state["notice"] = (True, done)
    return True


def mark_not_suspicious(case_id: int, message_id: str) -> None:
    """Button callback: clear the flag."""
    act(queries().not_suspicious(case_id, message_id), "Marked as not suspicious.")


def decide(case_id: int, kind: str) -> None:
    """Button callback: write the decision with the text typed in its own form."""
    key = f"text_{kind}"
    text = st.session_state.get(key, "")
    to = st.session_state.get("send_to") if kind == "send_text" else None
    done = f"Recorded: {kind.replace('_', ' ')}. The agent acts on it next."
    if act(queries().decide(case_id, kind, text, to=to), done):
        st.session_state[key] = ""


def take_over(case_id: int) -> None:
    """Button callback: the operator takes the case."""
    act(queries().take_over(case_id), "Taken over; the agent will not touch this case.")


def return_to_agent(case_id: int) -> None:
    """Button callback: give the case back to the agent with the typed text as an instruction."""
    text = st.session_state.get("text_return", "")
    if act(queries().return_to_agent(case_id, text), "Returned to the agent."):
        st.session_state["text_return"] = ""


def close_manual(case_id: int) -> None:
    """Button callback: close a case the operator handled themselves."""
    text = st.session_state.get("text_close_manual", "")
    if act(queries().close_manual(case_id, text), "Closed."):
        st.session_state["text_close_manual"] = ""


def action_button(
    label: str, key: str, callback: Callable[..., None], *args: object
) -> None:
    """A form's main button."""
    st.button(label, key=key, type="primary", on_click=callback, args=args)


def agent_case_forms(case_id: int) -> None:
    """The decisions for a case the agent owns: one tab per action, each with its own fields."""
    reply, instruct, approve, decline, close, take = st.tabs(
        [
            "Reply to a person",
            "Instruct the agent",
            "Approve",
            "Decline",
            "Close",
            "Take over",
        ]
    )
    with reply:
        st.caption(
            "The agent sends exactly this text, unchanged, to the person you pick."
        )
        targets, default = run(queries().send_targets(case_id))
        if targets:
            st.selectbox(
                "To",
                targets,
                index=targets.index(default) if default in targets else 0,
                key="send_to",
            )
        st.text_area("Text of the email", key="text_send_text", height=110)
        action_button("Send this reply", "send_text", decide, case_id, "send_text")
    with instruct:
        st.caption(
            "The agent reads this as a staff instruction and decides the next step."
        )
        st.text_area("Instruction", key="text_instruction", height=110)
        action_button(
            "Give the instruction", "instruction", decide, case_id, "instruction"
        )
    with approve:
        st.caption(
            "Counts as the landlord's approval of the current quote; the agent books the work."
        )
        st.text_input("Note (optional)", key="text_approve")
        action_button("Approve the spend", "approve", decide, case_id, "approve")
    with decline:
        st.caption("The spend is not approved; the agent tells the people involved.")
        st.text_input("Why (optional)", key="text_decline")
        action_button("Decline the spend", "decline", decide, case_id, "decline")
    with close:
        st.caption("Nothing is left to do. A new email from a party reopens the case.")
        st.text_input("Note (optional)", key="text_close")
        action_button("Close the case", "close", decide, case_id, "close")
    with take:
        st.caption(
            "You handle it yourself; the agent does not touch it until you return it."
        )
        action_button("Take over", "take_over", take_over, case_id)


def manual_case_forms(case_id: int) -> None:
    """The decisions for a case the operator took: give it back, or close it."""
    back, close = st.tabs(["Return to the agent", "Close"])
    with back:
        st.caption(
            "The agent takes the case again and reads your text as an instruction."
        )
        st.text_area("Instruction for the agent", key="text_return", height=110)
        action_button(
            "Return to the agent", "return_to_agent", return_to_agent, case_id
        )
    with close:
        st.caption("You solved it yourself; the case is closed without an agent run.")
        st.text_input("Note (optional)", key="text_close_manual")
        action_button("Close the case", "close", close_manual, case_id)


def decision_panel(case_id: int) -> None:
    """The decision forms for the case's status (see `CabinetQueries`) and the last notice."""
    status = run(queries().case_status(case_id))
    notice = st.session_state.pop("notice", None)
    st.subheader("Decision")
    with st.container(border=True):
        if status == "closed":
            st.info("Closed. A new email from a party reopens the case.")
        elif status == "manual":
            manual_case_forms(case_id)
        elif status is not None:
            agent_case_forms(case_id)
    if notice:
        ok, text = notice
        (st.success if ok else st.error)(md(text))


def case_page() -> None:
    """One case top-down: the live header and conversation, the model calls, the decision."""
    st.button(
        "All cases",
        key="back",
        icon=":material/arrow_back:",
        type="tertiary",
        on_click=go,
        args=("overview",),
    )
    case_id = st.session_state.get("case_id")
    if case_id is None:
        st.error("No case selected.")
        return
    case_body(case_id)
    render_calls(case_id)  # outside the fragment: heavy, not reloaded every tick
    decision_panel(case_id)


# --- the live page ----------------------------------------------------------------------------------


@st.fragment(run_every=LIVE_REFRESH)
def live_strip() -> None:
    """What the system is doing right now, as metric tiles."""
    strip = run(queries().live_strip())
    columns = st.columns(6)
    columns[0].metric("Simulated time", when_text(strip.sim_now), border=True)
    columns[1].metric("Mail waiting for triage", strip.untriaged, border=True)
    columns[2].metric("Cases queued for the agent", strip.queued, border=True)
    running = ", ".join(f"#{case_id}" for case_id in strip.running) or "none"
    columns[3].metric("Agent working on", running, border=True)
    costs = " · ".join(
        f"{PURPOSE_LABELS.get(purpose, purpose)} ${cost:.3f}"
        for purpose, cost in sorted(strip.cost.items())
    )
    columns[4].metric(
        "Model cost so far", f"${sum(strip.cost.values()):.3f}", border=True
    )
    columns[5].metric("Overdue", strip.overdue, border=True)
    if costs:
        st.caption(f"Cost per component: {md(costs)}")


def feed_line(row: FeedRow) -> None:
    """One feed row: time, case, coloured icon, what happened; a model call opens its prompt."""
    columns = st.columns([0.8, 0.6, 8.0, 1.5], vertical_alignment="center")
    columns[0].caption(row.at.strftime("%H:%M:%S"))
    if row.case_id is not None:
        columns[1].markdown(f"**#{row.case_id}**")
    color = "red" if row.icon in ALERT_ICONS else GROUP_COLORS[row.group]
    detail = f" :gray[{md(row.detail)}]" if row.detail else ""
    columns[2].markdown(f":{color}[{row.icon}] **{md(row.title)}**{detail}")
    if row.call_id is not None and columns[3].button(
        "Prompt", key=f"call_{row.call_id}", type="tertiary"
    ):
        st.session_state["live_call"] = row.call_id
        st.rerun()  # the inspector sits outside this fragment
    if row.mail is not None:
        mail_arrow(row.mail, columns[3])


def mail_arrow(mail: MailText, column: DeltaGenerator) -> None:
    """An arrow that opens an email's header and full text under its feed row.

    The open emails are kept in `st.session_state` (not in a Streamlit expander, whose open
    state would jump to another row when new rows push the list down every 2 seconds).
    """
    opened: set[str] = st.session_state.setdefault("open_mails", set())
    if column.button(
        "Hide text" if mail.key in opened else "Show text",
        key=f"mail_{mail.key}",
        type="secondary",
        icon=":material/expand_less:"
        if mail.key in opened
        else ":material/expand_more:",
    ):
        opened.symmetric_difference_update({mail.key})
        st.rerun(scope="fragment")
    if mail.key in opened:
        with st.container(border=True):
            st.caption(
                f"From {mail.sender} · To {mail.recipients} · Subject: {mail.subject}"
            )
            st.text(mail.text)


@st.fragment(run_every=LIVE_REFRESH)
def live_feed(case_id: int | None, groups: list[str]) -> None:
    """Everything that happened, newest first."""
    rows = run(queries().feed(FEED_LIMIT, case_id, groups))
    with st.container(border=True):
        if not rows:
            st.caption("Nothing yet.")
        for row in rows:
            feed_line(row)


def call_inspector() -> None:
    """The full prompt and response of the model call picked in the feed."""
    call_id = st.session_state.get("live_call")
    if call_id is None:
        return
    call = run(queries().call(call_id))
    with st.container(border=True):
        left, right = st.columns([9, 1])
        case = f" for case #{call.case_id}" if call and call.case_id else ""
        left.markdown(f"**Model call{case}**")
        if right.button("Close", key="close_call", type="tertiary"):
            st.session_state.pop("live_call", None)
            st.rerun()
        if call is None:
            st.caption("This call is gone.")
        else:
            render_call(call)


def live_page() -> None:
    """The "now" strip, the filters, the picked model call and the feed."""
    st.title("Live")
    st.caption(
        "Refreshes every 2 seconds. Feed times are real (UTC), not simulated. "
        "Press Prompt on a model call to read its full prompt and response."
    )
    live_strip()
    cards = run(queries().overview()).cards
    titles = {c.id: c.title for c in cards}
    left, right = st.columns([1, 3])
    case_id = left.selectbox(
        "Case",
        [None, *sorted(titles)],
        format_func=lambda i: "All cases" if i is None else f"#{i} {titles[i]}",
        key="live_case",
    )
    groups = right.pills(
        "Show",
        list(FEED_GROUPS),
        selection_mode="multi",
        default=list(FEED_GROUPS),
        format_func=FEED_GROUPS.get,
        key="live_groups",
    )
    call_inspector()
    live_feed(case_id, list(groups))


# --- usage ------------------------------------------------------------------------------------------


@st.fragment(run_every=REFRESH)
def usage_page() -> None:
    """Calls, tokens and estimated cost per component and model."""
    st.subheader("Usage")
    rows = run(queries().usage())
    by_purpose: dict[str, float] = {}
    for r in rows:
        by_purpose[r.purpose] = by_purpose.get(r.purpose, 0.0) + r.cost
    columns = st.columns(len(by_purpose) + 1)
    columns[0].metric(
        "Estimated total, USD", f"{sum(by_purpose.values()):.4f}", border=True
    )
    for column, (purpose, cost) in zip(
        columns[1:], sorted(by_purpose.items()), strict=True
    ):
        column.metric(PURPOSE_LABELS.get(purpose, purpose), f"${cost:.4f}", border=True)
    st.dataframe(
        [
            {
                "component": PURPOSE_LABELS.get(r.purpose, r.purpose),
                "model": r.model,
                "calls": r.calls,
                "prompt tokens": r.prompt_tokens,
                "completion tokens": r.completion_tokens,
                "cost, USD": round(r.cost, 4),
            }
            for r in rows
        ],
        hide_index=True,
    )


def main() -> None:
    """Entry of the script: the sidebar and the selected page."""
    st.set_page_config(
        page_title="Dwelly cabinet", page_icon=":material/apartment:", layout="wide"
    )
    st.session_state.setdefault("page", "overview")
    sidebar()
    page = st.session_state["page"]
    if page == "case":
        case_page()
    elif page == "live":
        live_page()
    elif page == "usage":
        usage_page()
    else:
        overview_page()


main()
