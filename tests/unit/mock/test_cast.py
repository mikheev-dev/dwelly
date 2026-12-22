"""Scenario data: the shipped `scenario.json` is valid, modes select the right cases, beats validate."""

import pytest
from pydantic import ValidationError

from dwelly.core.config import MockSettings
from dwelly.mock.cast import Beat, CaseInfo, beats_for, select_cases
from dwelly.mock.mailbox import load_scenario


async def test_shipped_scenario_has_every_case_and_beat_keys() -> None:
    scenario = await load_scenario()
    assert [c.id for c in scenario.cases] == list(range(1, 21))
    ids = {p.email for p in scenario.personas}
    contacts = {c.email for c in scenario.contacts}
    # personas that are real contacts match them; quickref stays unknown to the contact book
    assert "lettings@quickref.example" in ids - contacts
    assert {"aisha.rahman@example.com", "peter@lindqvist.example"} <= ids & contacts
    assert len({b.id for b in scenario.beats}) == len(scenario.beats)
    covered = {b.case for b in scenario.beats} | {
        p.first_email.case for p in scenario.personas if p.first_email
    }
    assert covered == set(range(1, 21))


async def test_every_persona_prompt_formats() -> None:
    scenario = await load_scenario()
    for persona in scenario.personas:
        text = scenario.persona_rules.format(
            name=persona.name,
            email=persona.email,
            role=persona.role,
            goal=persona.goal,
            facts="-",
            style="x",
        )
        assert persona.name in text


async def test_modes_select_cases() -> None:
    cases = (await load_scenario()).cases
    assert select_cases("off", cases) == set()
    assert select_cases("morning", cases) == {1, 2, 3, 4, 5, 6}
    assert select_cases("stress", cases) == set(range(1, 21))
    assert select_cases("7", cases) == {1, 7}  # 7 requires the lock case
    assert select_cases("10,11", cases) == {1, 10, 11}
    assert select_cases("12", cases) == {12}


async def test_bad_mode_is_refused() -> None:
    cases = (await load_scenario()).cases
    for mode in ("evening", "99", "1,x"):
        with pytest.raises(ValueError, match="unknown"):
            select_cases(mode, cases)


def test_requires_are_followed_transitively() -> None:
    cases = [
        CaseInfo(id=1, title="a"),
        CaseInfo(id=2, title="b", requires=[1]),
        CaseInfo(id=3, title="c", requires=[2]),
    ]
    assert select_cases("3", cases) == {1, 2, 3}


async def test_beats_for_a_mode_include_persona_first_emails() -> None:
    scenario = await load_scenario()
    morning = beats_for(scenario, select_cases("morning", scenario.cases))
    assert {b.id for b in morning} == {
        "aisha:first",
        "leo:first",
        "ingrid:first",
        "quickref:first",
        "peter:first",
        "nadia:first",
    }
    assert not any(b.id.isdigit() and int(b.id) > 6 for b in morning)
    assert {b.id for b in beats_for(scenario, {7})} == {"7"}


def test_beat_needs_exactly_one_trigger() -> None:
    sender = {"email": "a@example.com"}
    with pytest.raises(ValidationError):
        Beat(id="x", case=1, sender=sender, subject="s")
    with pytest.raises(ValidationError):
        Beat(
            id="x",
            case=1,
            at="09:00",
            after={"kind": "beat", "ref": "y"},
            sender=sender,
            subject="s",
        )
    with pytest.raises(ValidationError):
        Beat(id="x", case=1, at="09:00")  # an email beat needs a sender


def test_mock_mode_defaults_to_off() -> None:
    assert MockSettings(ANTHROPIC_API_KEY="unused").scenario_mode == "off"
    assert (
        MockSettings(ANTHROPIC_API_KEY="unused", scenario_mode="stress").scenario_mode
        == "stress"
    )


async def test_the_keyline_persona_answers_scope_and_price_questions_concretely() -> (
    None
):
    scenario = await load_scenario()
    keyline = next(p for p in scenario.personas if p.id == "keyline")
    facts = " ".join(keyline.facts).lower()
    assert "cylinder only" in facts and "gbp" in facts
    assert "answer" in keyline.goal.lower() and "question" in keyline.goal.lower()
