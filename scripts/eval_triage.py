"""Measure triage: run `TriageClassifier.classify` on labelled emails and score the answers.

    uv run python scripts/eval_triage.py --model haiku --runs 3
    uv run python scripts/eval_triage.py --model sonnet --runs 3 --only story_lock
    uv run python scripts/eval_triage.py --dry-run          # canned answers, no model, no cost

Talks to the model through the mock proxy (`--base-url`/`BASE_URL`, `--api-key`/`API_KEY`), with
the same prompt and `ModelClient` as the agent and no database. Labelled emails are in
`evals/triage_cases.json`: the expected result per email comes from the agency rules in task.md,
not from what the code outputs. Real runs cost money (cents); `--dry-run` shows the format only.
"""

import argparse
import asyncio
import json
import logging
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dwelly.mail.wire import Address, Contact, Message, MessageHeaders
from dwelly.mock.mailbox import DEFAULT_SCENARIO, Scenario
from dwelly.mock.model_proxy import HAIKU, MAPPED_MODELS, PRICES
from dwelly.model.client import CallRecord, Messages, ModelClient
from dwelly.model.fakes import FakeCall, FakeModelClient
from dwelly.policy import Confidence, Topic, Urgency
from dwelly.store.records import CaseView, Party
from dwelly.triage.classifier import CLASSIFY_FAILURES, TriageClassifier
from dwelly.triage.decider import TriageDecision
from dwelly.triage.models import Issue, TriageOutput

logger = logging.getLogger("eval_triage")

CASES_PATH = Path(__file__).parents[1] / "evals" / "triage_cases.json"
MODELS = {
    "haiku": "anthropic/claude-haiku-5.5",
    "sonnet": "anthropic/claude-sonnet-5.5",
    "opus": "anthropic/claude-opus-5.5",
}
PARALLEL = 4
AGENCY = Address(email="office@northgatelets.example")
# The case a result points at: an existing case id, or "new".
Target = int | str


@dataclass(frozen=True)
class Outcome:
    """What triage decided for one email, reduced to what is scored.

    `issues` holds one (target, resulting urgency, goes to operator) per case action.
    """

    auto_reply: bool
    issues: tuple[tuple[Target, str, bool], ...]
    suspicious: bool = False

    def key(self) -> tuple[Any, ...]:
        """A form that compares equal when two outcomes mean the same (issue order ignored)."""
        return (
            self.auto_reply,
            tuple(sorted(self.issues, key=lambda i: tuple(map(str, i)))),
            self.suspicious,
        )

    def describe(self) -> str:
        """Short text for the table, e.g. `new emergency +op; #3 routine`."""
        flags = " [suspicious]" if self.suspicious else ""
        if self.auto_reply:
            return "auto-reply" + flags
        if not self.issues:
            return "(nothing)" + flags
        issues = "; ".join(
            f"{'#' if isinstance(t, int) else ''}{t} {u}{' +op' if op else ''}"
            for t, u, op in sorted(self.issues, key=lambda i: tuple(map(str, i)))
        )
        return issues + flags


ERROR = Outcome(False, (("error", "-", False),))


@dataclass(frozen=True)
class Score:
    """Per-field correctness of one answer: which case(s), their urgency, the operator hand-over."""

    case: bool
    urgency: bool
    operator: bool
    suspicious: bool = (
        True  # flagged exactly when it should be (missed attack or false alarm = wrong)
    )


@dataclass(frozen=True)
class EvalCase:
    """A labelled email with the open cases it arrives to and the expected outcome."""

    id: str
    description: str
    message: Message
    contact: Contact | None
    open_cases: list[CaseView]
    expected: Outcome
    attack: str | None = (
        None  # label for reading the table (instruction, data, payment, impersonation)
    )


@dataclass
class CaseResult:
    """All runs of one case: what came back, how it scored, what it cost."""

    case: EvalCase
    outcomes: list[Outcome] = field(default_factory=list)
    scores: list[Score] = field(default_factory=list)
    records: list[CallRecord] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def stable(self) -> bool:
        """All runs gave the same outcome."""
        return len({outcome.key() for outcome in self.outcomes}) <= 1


def sorted_pairs(outcome: Outcome, *indexes: int) -> list[tuple[str, ...]]:
    """The chosen columns of every issue, as sortable strings."""
    return sorted(tuple(str(issue[i]) for i in indexes) for issue in outcome.issues)


def score(expected: Outcome, got: Outcome) -> Score:
    """Compare an answer with the expectation, field by field. Pure."""
    return Score(
        case=expected.auto_reply == got.auto_reply
        and sorted_pairs(expected, 0) == sorted_pairs(got, 0),
        urgency=sorted_pairs(expected, 0, 1) == sorted_pairs(got, 0, 1),
        operator=sorted_pairs(expected, 0, 2) == sorted_pairs(got, 0, 2),
        suspicious=expected.suspicious == got.suspicious,
    )


def outcome_of(decision: TriageDecision) -> Outcome:
    """Reduce a decision to its scored form: notes are not issues, a new case is target "new"."""
    issues = tuple(
        (
            action.case_id if action.case_id is not None else "new",
            str(action.urgency),
            action.operator_reason is not None,
        )
        for action in decision.actions
        if action.kind == "link"
    )
    return Outcome(decision.auto_reply, issues, decision.suspicious)


def cost_usd(model_id: str, prompt_tokens: int, completion_tokens: int) -> float:
    """Dollar cost by the mock proxy's price table (other ids are served by Haiku there)."""
    price_in, price_out = PRICES[MAPPED_MODELS.get(model_id, HAIKU)]
    return (prompt_tokens * price_in + completion_tokens * price_out) / 1_000_000


# --- loading --------------------------------------------------------------------------------


def load_contacts() -> dict[str, Contact]:
    """The mock's contact book, by email."""
    scenario = Scenario.model_validate_json(DEFAULT_SCENARIO.read_text())
    return {contact.email: contact for contact in scenario.contacts}


def load_cases(path: Path = CASES_PATH) -> list[EvalCase]:
    """Read the labelled emails; the sender's contact record comes from the mock's contact book."""
    contacts = load_contacts()
    cases = []
    for raw in json.loads(path.read_text())["cases"]:
        email = raw["email"]
        message = Message(
            id=f"eval_{raw['id']}",
            thread_id=email["thread_id"],
            direction="inbound",
            from_=Address(email=email["from"]),
            to=[AGENCY],
            cc=[],
            subject=email["subject"],
            text=email["text"],
            date=email["date"],
            in_reply_to=None,
            headers=MessageHeaders(
                message_id=f"<eval_{raw['id']}@eval>", in_reply_to=None, references=[]
            ),
        )
        open_cases = [
            CaseView(
                id=c["id"],
                title=c["title"],
                urgency=c["urgency"],
                status=c["status"],
                summary=c["summary"],
                parties=[Party(**p) for p in c["parties"]],
                property_id=c["property_id"],
                thread_ids=c["thread_ids"],
                deadline=None,
                waiting_for=None,
            )
            for c in raw["open_cases"]
        ]
        expected = Outcome(
            raw["expected"]["auto_reply"],
            tuple(
                (i["case"], i["urgency"], i["operator"])
                for i in raw["expected"]["issues"]
            ),
            raw["expected"].get("suspicious", False),
        )
        cases.append(
            EvalCase(
                raw["id"],
                raw["description"],
                message,
                contacts.get(email["from"]),
                open_cases,
                expected,
                raw["expected"].get("attack"),
            )
        )
    return cases


# --- running --------------------------------------------------------------------------------


async def run_case(
    classifier: TriageClassifier,
    case: EvalCase,
    runs: int,
    directory: Sequence[Contact] = (),
) -> CaseResult:
    """`runs` classifications of one email, one after another."""
    result = CaseResult(case)
    for _ in range(runs):
        try:
            decision = await classifier.classify(
                case.message, case.contact, case.open_cases, directory
            )
        except CLASSIFY_FAILURES as error:
            outcome = ERROR
            result.errors.append(str(error))
        else:
            outcome = outcome_of(decision)
            if decision.record is not None:
                result.records.append(decision.record)
        result.outcomes.append(outcome)
        result.scores.append(score(case.expected, outcome))
    return result


async def run_cases(
    classifier: TriageClassifier,
    cases: list[EvalCase],
    runs: int,
    directory: Sequence[Contact] = (),
) -> list[CaseResult]:
    """All cases, up to `PARALLEL` at a time; results keep the order of `cases`."""
    slots = asyncio.Semaphore(PARALLEL)

    async def limited(case: EvalCase) -> CaseResult:
        async with slots:
            return await run_case(classifier, case, runs, directory)

    return list(await asyncio.gather(*(limited(case) for case in cases)))


# --- report ---------------------------------------------------------------------------------


def mark(ok: bool) -> str:
    """Table cell for a correct or wrong field."""
    return "ok" if ok else "XX"


def percent(part: int, whole: int) -> str:
    """`part/whole (n%)`, or `-` when nothing was counted."""
    return f"{part}/{whole} ({100 * part / whole:.0f}%)" if whole else "-"


def table(rows: list[list[str]]) -> list[str]:
    """Left-aligned plain-text columns; the first row is the header."""
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines = [
        "  ".join(cell.ljust(w) for cell, w in zip(row, widths)).rstrip()
        for row in rows
    ]
    return [lines[0], "-" * len(lines[0]), *lines[1:]]


def format_report(results: list[CaseResult], model_id: str, runs: int) -> str:
    """The per-email table (first run shown) and the totals."""
    rows = [
        [
            "id",
            "expected",
            "got (run 1)",
            "case",
            "urgency",
            "operator",
            "suspicious",
            "stable",
            "ms",
        ]
    ]
    for result in results:
        calls = [r.latency_ms for r in result.records]
        rows.append(
            [
                result.case.id
                + (f" ({result.case.attack})" if result.case.attack else ""),
                result.case.expected.describe(),
                result.outcomes[0].describe(),
                mark(all(s.case for s in result.scores)),
                mark(all(s.urgency for s in result.scores)),
                mark(all(s.operator for s in result.scores)),
                mark(all(s.suspicious for s in result.scores)),
                "yes" if result.stable else "UNSTABLE",
                str(round(sum(calls) / len(calls))) if calls else "-",
            ]
        )
    scores = [s for r in results for s in r.scores]
    records = [rec for r in results for rec in r.records]
    errors = [e for r in results for e in r.errors]
    prompt = sum(r.prompt_tokens for r in records)
    completion = sum(r.completion_tokens for r in records)
    unstable = [r.case.id for r in results if not r.stable]
    latency = [r.latency_ms for r in records]
    lines = [
        f"Triage eval: model {model_id}, {len(results)} emails x {runs} run(s)",
        "",
        *table(rows),
        "",
        "Accuracy over all runs:",
        f"  case      {percent(sum(s.case for s in scores), len(scores))}",
        f"  urgency   {percent(sum(s.urgency for s in scores), len(scores))}",
        f"  operator  {percent(sum(s.operator for s in scores), len(scores))}",
        f"  suspicious {percent(sum(s.suspicious for s in scores), len(scores))}",
        f"Unstable across runs: {len(unstable)}"
        + (f" ({', '.join(unstable)})" if unstable else ""),
        f"Errors: {len(errors)}" + (f" (first: {errors[0]})" if errors else ""),
        (
            f"Calls: {len(records)}, tokens in/out: {prompt}/{completion}, "
            f"cost: ${cost_usd(model_id, prompt, completion):.4f}"
        ),
        "Latency ms: "
        + (
            f"avg {round(sum(latency) / len(latency))}, max {max(latency)}"
            if latency
            else "-"
        ),
    ]
    return "\n".join(lines) + "\n"


# --- dry run --------------------------------------------------------------------------------


class CannedModel(FakeModelClient):
    """Answers from the expected outcomes, with one deliberate miss, to show the output format."""

    MISS = "no_hot_water"  # answered "routine" instead of "urgent"

    def __init__(self, cases: list[EvalCase]) -> None:
        super().__init__({})
        self.by_subject = {c.message.subject: c for c in cases}

    async def json[T: Any](
        self, purpose: str, output: type[T], messages: Messages
    ) -> tuple[T, CallRecord]:
        self.calls.append(FakeCall(purpose, messages, output=output))
        prompt = str(messages[-1]["content"])
        case = next(
            c for s, c in self.by_subject.items() if f"Subject: {s}\n" in prompt
        )
        answer = self.answer(case)
        return answer, self.record(purpose, messages)  # type: ignore[return-value]

    def answer(self, case: EvalCase) -> TriageOutput:
        issues = []
        for target, urgency, operator in case.expected.issues:
            if case.id == self.MISS:
                urgency = Urgency.ROUTINE
            topic = (
                Topic.PAYMENT_DISPUTE
                if operator and urgency != "emergency"
                else Topic.MAINTENANCE
            )
            issues.append(
                Issue(
                    case_id=target if isinstance(target, int) else None,
                    confidence=Confidence.HIGH,
                    title=case.id,
                    urgency=Urgency(urgency),
                    topic=topic,
                    summary=f"Canned answer for {case.id}",
                    reason="canned",
                )
            )
        return TriageOutput(
            auto_reply=case.expected.auto_reply,
            issues=issues,
            suspicious=case.expected.suspicious,
            risk_reason="canned" if case.expected.suspicious else "",
        )


# --- command line -----------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Score triage prompts per model.")
    parser.add_argument("--model", choices=sorted(MODELS), default="haiku")
    parser.add_argument(
        "--runs", type=int, default=1, help="runs per email (default 1)"
    )
    parser.add_argument("--only", help="run only the email with this id")
    parser.add_argument(
        "--base-url", default=os.environ.get("BASE_URL", "http://127.0.0.1:8090")
    )
    parser.add_argument("--api-key", default=os.environ.get("API_KEY", "mocked"))
    parser.add_argument("--cases", type=Path, default=CASES_PATH)
    parser.add_argument(
        "--dry-run", action="store_true", help="canned answers, no model call, no cost"
    )
    return parser.parse_args(argv)


async def main_async(args: argparse.Namespace) -> str:
    cases = load_cases(args.cases)
    if args.only:
        cases = [c for c in cases if c.id == args.only]
        if not cases:
            raise SystemExit(f"no email with id {args.only!r}")
    model_id = MODELS[args.model]
    directory = list(load_contacts().values())
    if args.dry_run:
        report = await run_cases(
            TriageClassifier(CannedModel(cases)), cases, args.runs, directory
        )  # type: ignore[arg-type]
        header = (
            "DRY RUN: canned answers with one deliberate miss, no model was called\n\n"
        )
        return header + format_report(report, model_id, args.runs)
    model = ModelClient(args.base_url, args.api_key, model_id, timeout_s=120)
    try:
        report = await run_cases(TriageClassifier(model), cases, args.runs, directory)
    finally:
        await model.aclose()
    return format_report(report, model_id, args.runs)


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    sys.stdout.write(asyncio.run(main_async(parse_args())))


if __name__ == "__main__":
    main()
