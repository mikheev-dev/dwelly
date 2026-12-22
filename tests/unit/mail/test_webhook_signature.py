"""The webhook signature, checked against the vector in the spec, and the settings around it."""

import pytest

from dwelly.core.config import MockSettings, Settings
from dwelly.mail.webhook import sign, verify
from dwelly.mock.webhooks import WebhookFaults

BODY = b'{"id":"evt_1","type":"ping","created_at":"2026-03-02T09:00:00.000Z","data":{}}'
EXPECTED = "sha256=8ada7f6581a9190c96e0e106fb7d70233bc4d0ff899052477d0ab832b32c6859"


def test_spec_vector() -> None:
    assert sign("whsec_test", "1767225600", BODY) == EXPECTED
    assert verify("whsec_test", "1767225600", BODY, EXPECTED)


def test_changed_body_timestamp_or_secret_fails() -> None:
    assert not verify("whsec_test", "1767225600", BODY + b" ", EXPECTED)
    assert not verify("whsec_test", "1767225601", BODY, EXPECTED)
    assert not verify("whsec_other", "1767225600", BODY, EXPECTED)
    assert not verify("whsec_test", "1767225600", BODY, "")
    assert not verify("whsec_test", "1767225600", BODY, EXPECTED.upper())


def test_fault_rates_parse() -> None:
    faults = WebhookFaults.parse("duplicate=0.3, drop=0.2,reorder=1")
    assert (faults.duplicate, faults.drop, faults.reorder) == (0.3, 0.2, 1.0)
    assert WebhookFaults.parse("") == WebhookFaults()


@pytest.mark.parametrize("text", ["drop=2", "lose=0.1", "drop=x"])
def test_bad_fault_rates_are_refused(text: str) -> None:
    with pytest.raises(ValueError):
        WebhookFaults.parse(text)


def test_empty_webhook_url_means_no_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    env = {"BASE_URL": "http://x", "API_KEY": "k", "DATABASE_URL": "postgresql://x"}
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("WEBHOOK_URL", "")
    assert Settings.load().webhook_url is None
    monkeypatch.setenv("WEBHOOK_URL", "https://t.example/webhooks/mail")
    assert Settings.load().webhook_url == "https://t.example/webhooks/mail"
    monkeypatch.delenv("WEBHOOK_URL")
    assert Settings.load().webhook_url is None
    assert MockSettings(ANTHROPIC_API_KEY="x").webhook_faults == ""
