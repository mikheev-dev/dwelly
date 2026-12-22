"""`TriageClassifier`: one model call per email, then the rules. No database (the eval script uses it too)."""

import dataclasses
from collections.abc import Sequence

import openai

from dwelly.mail.api import ApiError
from dwelly.mail.wire import Contact, Message
from dwelly.model.client import ModelClient, ModelError
from dwelly.store.records import CaseView
from dwelly.triage.decider import TriageDecision
from dwelly.triage.models import TriageOutput
from dwelly.triage.prompt import TriagePrompt

PURPOSE = "triage"
# What a failed classification usually raises (the eval script counts these as misses). `Triage`
# itself catches any exception per email, see `Triage.triage_one`.
CLASSIFY_FAILURES = (ModelError, openai.OpenAIError, ApiError)


class TriageClassifier:
    """Asks the model about one email. No database: the eval script calls this too."""

    def __init__(self, model: ModelClient) -> None:
        self.model = model

    async def classify(
        self,
        message: Message,
        contact: Contact | None,
        open_cases: list[CaseView],
        directory: Sequence[Contact] = (),
    ) -> TriageDecision:
        """One model call (`purpose="triage"`) and the rules applied to its answer.

        `directory` is the contact book, used only to hint at a known name written from another address.
        Raises `ModelError` or an `openai` error when the model gives nothing usable.
        """
        prompt = TriagePrompt(message, contact, open_cases, directory)
        output, record = await self.model.json(PURPOSE, TriageOutput, prompt.messages())
        decision = TriageDecision.from_output(
            output, message, open_cases, contact, directory
        )
        return dataclasses.replace(decision, record=record)
