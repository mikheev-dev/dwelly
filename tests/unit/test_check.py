"""`dwelly check`: the pure verdicts and the report (no network)."""

from dwelly.check import (
    CheckResult,
    exit_code,
    models_result,
    parse_command,
    route_result,
    subscription_result,
)
from dwelly.mail.wire import Subscription

URL = "https://abc.trycloudflare.com/webhooks/mail"
WANTED = {
    "TRIAGE_MODEL": "anthropic/claude-haiku-5.5",
    "CASE_MODEL": "anthropic/claude-sonnet-5.5",
}


def subscription(url: str) -> Subscription:
    return Subscription(id="sub_1", url=url, secret="whsec_x", created_at="now")


def test_a_result_is_one_line_with_status_name_and_detail() -> None:
    line = CheckResult("messages", "PASS", "3 messages on the first page").line()
    assert line == "PASS  messages: 3 messages on the first page"


def test_the_exit_code_is_1_when_any_check_failed_and_skips_do_not_count() -> None:
    passed = CheckResult("a", "PASS", "")
    skipped = CheckResult("b", "SKIP", "")
    failed = CheckResult("c", "FAIL", "")
    assert exit_code([passed, skipped]) == 0
    assert exit_code([passed, failed, skipped]) == 1


def test_models_pass_when_every_configured_model_is_offered() -> None:
    result = models_result(list(WANTED.values()) + ["z-ai/glm-5.4"], WANTED)
    assert result.status == "PASS"
    assert "3 models" in result.detail


def test_models_fail_and_name_the_variable_of_a_missing_model() -> None:
    result = models_result(["anthropic/claude-haiku-5.5"], WANTED)
    assert result.status == "FAIL"
    assert "CASE_MODEL=anthropic/claude-sonnet-5.5" in result.detail


def test_no_webhook_url_is_a_skip_that_shows_the_current_subscription() -> None:
    result = subscription_result(None, subscription(URL))
    assert result.status == "SKIP"
    assert URL in result.detail
    assert subscription_result(None, None).detail.endswith("none")


def test_the_subscription_passes_when_it_points_at_the_webhook_url() -> None:
    assert subscription_result(URL, subscription(URL)).status == "PASS"


def test_a_missing_or_different_subscription_fails_and_says_who_registers_it() -> None:
    other = subscription_result(URL, subscription("https://old.example/webhooks/mail"))
    missing = subscription_result(URL, None)
    for result in (other, missing):
        assert result.status == "FAIL"
        assert "ping delivered" in result.detail
    assert "old.example" in other.detail


def test_the_secret_is_never_shown() -> None:
    for result in (
        subscription_result(URL, subscription(URL)),
        subscription_result(None, subscription(URL)),
    ):
        assert "whsec_x" not in result.line()


def test_the_route_passes_only_when_an_unsigned_event_is_refused_with_401() -> None:
    assert route_result(URL, 401, None).status == "PASS"
    early = route_result(URL, 503, None)
    assert early.status == "FAIL" and "registration" in early.detail
    assert route_result(URL, 200, None).status == "FAIL"
    tunnel = route_result(URL, 530, None)
    assert tunnel.status == "FAIL" and "530" in tunnel.detail
    down = route_result(URL, None, "ClientConnectorError")
    assert down.status == "FAIL" and "ClientConnectorError" in down.detail


def test_the_route_is_skipped_without_a_webhook_url() -> None:
    assert route_result(None, None, None).status == "SKIP"


def test_the_command_line_has_an_optional_check_subcommand() -> None:
    assert parse_command([]) is None
    assert parse_command(["check"]) == "check"
