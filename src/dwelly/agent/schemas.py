"""Structured responses from triage and case model calls."""

from pydantic import BaseModel, ConfigDict, Field

from dwelly.domain.models import Urgency


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Issue(Strict):
    topic: str
    case_id: int
    urgency: Urgency
    excerpt: str
    review: bool


class Routing(Strict):
    issues: list[Issue]


class Arguments(Strict):
    source: str
    reason: str = Field(min_length=1, max_length=500)


class Action(Arguments):
    name: str
