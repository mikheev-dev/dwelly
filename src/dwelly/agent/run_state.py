"""What one run of the case agent keeps (`RunState`) and how it ends (`RunResult`).

`RunState` is the single object the steps of a run pass around: the case, the toolbox (send
counters, contact lookups), the conversation with the model and what the run has already seen
of the database. Nothing else is kept between steps.
"""

import logging
from dataclasses import dataclass, field
from typing import Any

from dwelly.agent.toolbox import Toolbox
from dwelly.model.client import Messages
from dwelly.store.records import CaseView
from dwelly.store.store import Store

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunResult:
    """How a run ended. `finished` False: nothing was handled, give the case back (postponed, or a person has it).

    `seen_upto` is the newest run-event the run saw; the dispatcher stores it as `handled_upto`.
    """

    finished: bool
    seen_upto: int


@dataclass
class RunState:
    """One run: its case, toolbox, conversation and what it has seen of the case's events."""

    case: CaseView
    run_id: str
    toolbox: Toolbox
    conversation: Messages
    seen_upto: (
        int  # newest run-event whose existence the run knows (becomes `handled_upto`)
    )
    shown_events: set[int]  # `seq` of every event already in the conversation
    # news queued during this step, appended after its tool results
    news_after_tools: list[str] = field(default_factory=list)
    stale_step: bool = (
        False  # news arrived in this step: no tool runs until the model has read it
    )

    @property
    def case_id(self) -> int:
        return self.case.id

    def add_user(self, text: str) -> None:
        self.conversation.append({"role": "user", "content": text})

    def add_assistant(
        self, content: str | None, tool_calls: list[Any] | None = None
    ) -> None:
        message: dict[str, Any] = {"role": "assistant", "content": content}
        if tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.function.name,
                        "arguments": call.function.arguments,
                    },
                }
                for call in tool_calls
            ]
        self.conversation.append(message)

    def add_tool_result(self, call_id: str, text: str) -> None:
        self.conversation.append(
            {"role": "tool", "tool_call_id": call_id, "content": text}
        )

    def flush_news(self) -> None:
        """Put the news queued during this step into the conversation, after the tool results."""
        for text in self.news_after_tools:
            self.add_user(text)
        self.news_after_tools.clear()


async def stop_for_operator(store: Store, case: CaseView, reason: str) -> None:
    """End the case's run by code: status `needs_operator` with this reason and a `handover` event.

    Changes nothing when the case is no longer open/waiting (a person already has it).
    """
    logger.warning("agent: handing over: %s", reason)
    await store.set_outcome(
        case.id, "needs_operator", case.summary, reason, "handover", reason
    )
