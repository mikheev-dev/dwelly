"""Webhooks speed mail up and never replace polling: faults, bad signatures, dead URLs."""

import asyncio
import json
import logging

import pytest

from dwelly.mail.poller import PollTiming
from tests.e2e.harness import Harness, WebhookSetup
from tests.support import DbSchema

SLOW = PollTiming(interval_s=30.0, backoff_base_s=0.03, backoff_cap_s=0.1)
FORGED = json.dumps(
    {
        "id": "evt_forged",
        "type": "message.received",
        "created_at": "2026-04-13T09:00:00.000Z",
        "data": {"message_id": "msg_x", "thread_id": "thr_x"},
    }
).encode()


async def registered(h: Harness) -> None:
    """Wait until the agent holds the secret the mock issued (registration is done)."""

    async def done() -> bool:
        secret = h.subscription_secret()
        return secret is not None and h.service_receiver_secret() == secret

    await h.wait_until(done, timeout_s=5)


async def test_ping_is_delivered_and_mail_arrives_through_the_webhook(
    db: DbSchema, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    async with Harness.running(db, SLOW, webhook=WebhookSetup.working()) as h:
        await registered(h)
        assert "ping delivered" in caplog.text
        sent = await h.inject("The lock is broken")
        # Polling would wait 30 s; only the webhook can make it this fast.
        await h.wait_for_messages(1, timeout_s=2)
        assert await h.store.message_ids() == [sent.id]


@pytest.mark.parametrize(
    "faults", ["duplicate=1,reorder=1", "duplicate=0.5,drop=0.3,reorder=0.5"]
)
async def test_faults_still_store_and_handle_every_message_once(
    db: DbSchema, faults: str
) -> None:
    timing = PollTiming(interval_s=0.5, backoff_base_s=0.03, backoff_cap_s=0.1)
    async with Harness.running(db, timing, webhook=WebhookSetup.working(faults)) as h:
        await registered(h)
        sent = [await h.inject(f"mail {n}", subject=f"Subject {n}") for n in range(8)]
        await h.wait_triaged(8)
        await asyncio.sleep(0.8)
        assert sorted(await h.store.message_ids()) == sorted(m.id for m in sent)
        assert len(h.model.calls) == 8  # triaged once each


async def test_dropped_webhooks_are_covered_by_polling_within_two_seconds(
    db: DbSchema,
) -> None:
    timing = PollTiming(interval_s=1.0, backoff_base_s=0.03, backoff_cap_s=0.1)
    async with Harness.running(db, timing, webhook=WebhookSetup.working("drop=1")) as h:
        await registered(h)
        sent = await h.inject("Nobody tells you about me")
        await h.wait_for_messages(1, timeout_s=2.5)
        assert await h.store.message_ids() == [sent.id]


async def test_bad_signature_is_401_and_wakes_nothing(db: DbSchema) -> None:
    async with Harness.running(db, SLOW, webhook=WebhookSetup.working("drop=1")) as h:
        await registered(h)
        sent = await h.inject("Waiting for a wake")
        assert await h.post_webhook(FORGED, "whsec_wrong") == 401
        await asyncio.sleep(0.4)
        assert await h.store.message_ids() == []
        secret = h.subscription_secret()
        assert secret is not None
        assert await h.post_webhook(FORGED, secret) == 200  # a good signature wakes
        await h.wait_for_messages(1, timeout_s=2)
        assert await h.store.message_ids() == [sent.id]


async def test_dead_webhook_url_warns_and_polling_goes_on(
    db: DbSchema, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    async with Harness.running(db, webhook=WebhookSetup.dead()) as h:

        async def warned() -> bool:
            return "ping not delivered" in caplog.text

        await h.wait_until(warned, timeout_s=5)
        sent = await h.inject("Still polled")
        await h.wait_for_messages(1)
        assert await h.store.message_ids() == [sent.id]


async def test_no_webhook_url_means_polling_only_with_a_warning(
    db: DbSchema, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    async with Harness.running(db) as h:
        sent = await h.inject("Polled")
        await h.wait_for_messages(1)
        assert await h.store.message_ids() == [sent.id]
        assert "WEBHOOK_URL is not set" in caplog.text


async def test_a_restart_with_the_same_url_reuses_the_subscription(
    db: DbSchema, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    async with Harness.running(db, SLOW, webhook=WebhookSetup.working()) as h:
        await registered(h)
        secret = h.subscription_secret()
        await h.restart_service()
        await registered(h)
        assert "reusing the subscription" in caplog.text
        assert (
            h.subscription_secret() == secret
        )  # no new POST: the mock rotates on every one


async def test_a_new_url_after_a_restart_is_registered_anew(db: DbSchema) -> None:
    async with Harness.running(db, SLOW, webhook=WebhookSetup.working()) as h:
        await registered(h)
        secret = h.subscription_secret()
        h.webhook = WebhookSetup.working()
        await h.restart_service()
        await registered(h)
        assert h.subscription_secret() != secret


async def test_registration_is_retried_while_polling_goes_on(
    db: DbSchema, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    fast = PollTiming(interval_s=0.05, backoff_base_s=0.05, backoff_cap_s=0.1)
    async with Harness.running(db, fast, webhook=WebhookSetup.working()) as h:
        await h.stop_service()
        h.fail_mail_api(503, "unavailable")
        await h.start_service()
        await h.wait_until(lambda: logged(caplog, "registration failed"), timeout_s=5)
        h.heal_mail_api()
        await registered(h)  # the retry succeeded without a restart
        sent = await h.inject("after the outage")
        await h.wait_for_messages(1)
        assert await h.store.message_ids() == [sent.id]


async def logged(caplog: pytest.LogCaptureFixture, text: str) -> bool:
    return text in caplog.text
