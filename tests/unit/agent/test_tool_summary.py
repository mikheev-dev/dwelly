"""The short argument summary the case agent stores in its `tool` events."""

import pytest

from dwelly.agent.loop import tool_args_summary


@pytest.mark.unit
def test_arguments_become_short_key_value_pairs() -> None:
    summary = tool_args_summary('{"to": "a@example.com", "text": "Hello\\nthere"}')
    assert summary == "to=a@example.com, text=Hello there"


@pytest.mark.unit
def test_long_values_and_long_summaries_are_cut() -> None:
    one = tool_args_summary('{"text": "' + "x" * 500 + '", "b": 1}')
    assert one == "text=" + "x" * 59 + "…, b=1"
    many = tool_args_summary(
        "{" + ", ".join(f'"k{i}": "' + "y" * 50 + '"' for i in range(9)) + "}"
    )
    assert len(many) == 160
    assert many.endswith("…")


@pytest.mark.unit
def test_arguments_that_are_not_json_are_kept_short() -> None:
    assert tool_args_summary("not json") == "not json"
    assert tool_args_summary("") == ""
