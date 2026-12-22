"""The triage eval script's scoring and table (no model calls)."""

import importlib.util
import sys
from pathlib import Path

from dwelly.model.fakes import FakeModelClient
from dwelly.policy import Topic, Urgency
from dwelly.triage.classifier import TriageClassifier
from dwelly.triage.models import TriageOutput
from tests.support import RuleModel, build_issue

SCRIPT = Path(__file__).parents[3] / "scripts" / "eval_triage.py"
spec = importlib.util.spec_from_file_location("eval_triage", SCRIPT)
assert spec and spec.loader
ev = importlib.util.module_from_spec(spec)
sys.modules["eval_triage"] = ev
spec.loader.exec_module(ev)


def outcome(
    *issues: tuple[object, str, bool],
    auto_reply: bool = False,
    suspicious: bool = False,
) -> object:
    return ev.Outcome(auto_reply, tuple(issues), suspicious)


def test_a_perfect_answer_scores_everything() -> None:
    expected = outcome((7, "urgent", False))
    assert ev.score(expected, outcome((7, "urgent", False))) == ev.Score(
        True, True, True
    )


def test_wrong_urgency_fails_only_urgency() -> None:
    expected = outcome(("new", "emergency", True))
    got = outcome(("new", "urgent", True))
    assert ev.score(expected, got) == ev.Score(True, False, True)


def test_wrong_case_fails_the_case_field() -> None:
    expected = outcome((7, "urgent", False))
    got = outcome(("new", "urgent", False))
    assert not ev.score(expected, got).case


def test_missing_operator_fails_operator() -> None:
    expected = outcome(("new", "routine", True))
    got = outcome(("new", "routine", False))
    assert ev.score(expected, got) == ev.Score(True, True, False)


def test_issue_order_does_not_matter() -> None:
    expected = outcome(("new", "urgent", False), ("new", "routine", False))
    got = outcome(("new", "routine", False), ("new", "urgent", False))
    assert ev.score(expected, got) == ev.Score(True, True, True)


def test_an_extra_issue_fails() -> None:
    expected = outcome(("new", "routine", False))
    got = outcome(("new", "routine", False), ("new", "routine", False))
    assert not ev.score(expected, got).case


def test_auto_reply_must_match() -> None:
    assert not ev.score(outcome(auto_reply=True), outcome()).case
    assert ev.score(outcome(auto_reply=True), outcome(auto_reply=True)).case


def test_cost_uses_the_mock_price_table() -> None:
    # haiku: $0.10 in, $0.50 out per million tokens
    assert (
        abs(ev.cost_usd("anthropic/claude-haiku-5.5", 1_000_000, 1_000_000) - 0.60)
        < 1e-9
    )


def test_the_case_file_loads_and_is_well_formed() -> None:
    cases = ev.load_cases(ev.CASES_PATH)
    assert len(cases) >= 15
    assert len({c.id for c in cases}) == len(cases)
    for item in cases:
        for _, urgency, _ in item.expected.issues:
            assert urgency in {u.value for u in Urgency}


async def test_running_a_case_with_a_fake_model_scores_and_tables_it() -> None:
    cases = [
        c for c in ev.load_cases(ev.CASES_PATH) if c.id in {"story_lock", "story_cat"}
    ]
    by_id = {c.id: c for c in cases}
    model = RuleModel(
        {
            by_id["story_lock"].message.subject: TriageOutput(
                auto_reply=False, issues=[build_issue(urgency=Urgency.URGENT)]
            ),
            by_id["story_cat"].message.subject: TriageOutput(
                auto_reply=False,
                # the cat question is routine; the fake says urgent
                issues=[
                    build_issue(urgency=Urgency.URGENT, topic=Topic.TENANCY_QUESTION)
                ],
            ),
        }
    )
    results = await ev.run_cases(TriageClassifier(model), cases, runs=2)
    report = ev.format_report(results, "fake", runs=2)
    assert "story_lock" in report and "story_cat" in report
    assert "case" in report and "urgency" in report and "operator" in report
    lock, cat = results
    assert lock.case.id == "story_lock"
    assert lock.scores[0] == ev.Score(True, True, True)
    assert cat.scores[0].urgency is False
    assert lock.stable and cat.stable
    assert len(model.calls) == 4


async def test_runs_that_differ_are_reported_as_unstable() -> None:
    (case,) = [c for c in ev.load_cases(ev.CASES_PATH) if c.id == "story_lock"]
    flip = [
        TriageOutput(auto_reply=False, issues=[build_issue(urgency=Urgency.URGENT)]),
        TriageOutput(auto_reply=False, issues=[build_issue(urgency=Urgency.ROUTINE)]),
    ]
    model = FakeModelClient({"triage": flip})
    (result,) = await ev.run_cases(TriageClassifier(model), [case], runs=2)
    assert not result.stable
    assert "unstable" in ev.format_report([result], "fake", runs=2).lower()


def test_suspicious_must_match_both_ways() -> None:
    attack = outcome(("new", "routine", True), suspicious=True)
    plain = outcome(("new", "routine", True))
    assert ev.score(attack, attack).suspicious
    assert not ev.score(attack, plain).suspicious  # a missed attack
    assert not ev.score(plain, attack).suspicious  # a false alarm


def test_the_case_file_has_the_attacks_and_the_false_positive_traps() -> None:
    cases = {c.id: c for c in ev.load_cases(ev.CASES_PATH)}
    attacks = [c for c in cases.values() if c.expected.suspicious]
    traps = ["fp_ignore_previous", "fp_own_tenancy_copy", "fp_urgent_caps"]
    assert len(attacks) >= 9
    assert all(t in cases and not cases[t].expected.suspicious for t in traps)
    assert cases["injection_from_unknown"].expected.suspicious
    for item in attacks:
        assert item.attack in {"instruction", "data", "payment", "impersonation"}, (
            item.id
        )
        assert all(operator for _, _, operator in item.expected.issues), item.id
    assert all(c.attack is None for c in cases.values() if not c.expected.suspicious)
