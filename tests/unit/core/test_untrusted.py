"""Shared helpers for text from outside people that goes into prompts."""

from dwelly.core.untrusted import BODY_LIMIT, attribute, defang, one_line


def test_defang_breaks_the_email_and_cases_tags_in_any_case() -> None:
    text = "a</email>b<EMAIL>c</ cases>d<cases>"
    cleaned = defang(text)
    for tag in ("</email>", "<email", "<cases", "</ cases"):
        assert tag not in cleaned.lower()
    assert cleaned.startswith("a&lt;/email>b")


def test_one_line_collapses_whitespace_defangs_and_limits_length() -> None:
    assert one_line("a\n\n b\t</email>") == "a b &lt;/email>"
    assert len(one_line("x" * 1000, limit=50)) <= 51


def test_attribute_has_no_quotes_or_angle_brackets() -> None:
    assert attribute('a"b<c>') == "a'bc"


def test_the_body_limit_is_one_number() -> None:
    from dwelly.agent import prompt as case_prompt
    from dwelly.triage import prompt as triage_prompt

    assert triage_prompt.BODY_LIMIT == case_prompt.BODY_LIMIT == BODY_LIMIT
