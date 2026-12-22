"""Mail reaches Postgres exactly once, across pages, restarts and failures."""

import asyncio
import logging
from datetime import datetime

import asyncpg
import pytest

from dwelly.mail.wire import Message
from tests.e2e.harness import Harness
from tests.support import DbSchema


async def settle() -> None:
    """Let a few polls pass (the harness polls every 30 ms)."""
    await asyncio.sleep(0.3)


async def test_injected_email_is_stored_once(db: DbSchema) -> None:
    async with Harness.running(db) as h:
        sent = await h.inject("The lock is broken")
        await h.wait_for_messages(1)
        await settle()
        assert await h.store.message_ids() == [sent.id]
        stored = await h.store.message(sent.id)
        assert stored == sent


async def test_many_pages_are_all_stored(db: DbSchema) -> None:
    async with Harness.running(db) as h:
        sent = [await h.inject(f"mail {n}") for n in range(120)]  # pages of 50
        await h.wait_for_messages(120)
        await settle()
        assert sorted(await h.store.message_ids()) == sorted(m.id for m in sent)


async def test_service_restart_keeps_cursor_and_messages(db: DbSchema) -> None:
    async with Harness.running(db) as h:
        first = await h.inject("one")
        await h.wait_for_messages(1)
        cursor = await h.store.cursor()
        assert cursor is not None
        await h.stop_service()
        assert await h.store.cursor() == cursor
        second = await h.inject("two while the agent is down")
        await h.start_service()
        await h.wait_for_messages(2)
        await settle()
        assert sorted(await h.store.message_ids()) == sorted([first.id, second.id])
        assert await h.store.cursor() != cursor  # moved on from the saved one


async def test_no_message_is_lost_while_the_mock_fails(db: DbSchema) -> None:
    async with Harness.running(db) as h:
        h.fail_mail_api(503, "unavailable")
        sent = [await h.inject(f"during the outage {n}") for n in range(3)]
        await settle()
        assert await h.store.message_ids() == []
        h.heal_mail_api()
        await h.wait_for_messages(3)
        await settle()
        assert sorted(await h.store.message_ids()) == sorted(m.id for m in sent)


async def test_mock_restart_resyncs_from_the_start_without_duplicates(
    db: DbSchema, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    async with Harness.running(db) as h:
        before = await h.inject("before the restart")
        await h.wait_for_messages(1)
        await h.restart_mock()
        after = await h.inject("after the restart")
        await h.wait_for_messages(2)
        await settle()
        assert sorted(await h.store.message_ids()) == sorted([before.id, after.id])
        assert "re-syncing from the start" in caplog.text


async def test_unauthorized_stops_polling_with_one_error_line(
    db: DbSchema, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    async with Harness.running(db) as h:
        h.fail_mail_api(401, "unauthorized")
        await h.wait_until(lambda: has_stopped_polling(h))
        requests = h.mail_requests
        await settle()
        assert h.mail_requests == requests  # polling really stopped
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errors) == 1
        assert "rejected the API key" in errors[0].getMessage()


async def has_stopped_polling(h: Harness) -> bool:
    sync = h.service.sync if h.service else None
    return sync is not None and sync.fatal is not None


async def test_database_errors_are_backed_off_not_fatal(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    async with Harness.running(db) as h:
        await h.wait_until(lambda: sync_ready(h))
        assert h.service is not None and h.service.sync is not None
        store = h.service.sync.store
        real = store.insert_messages
        failures = [OSError("connection reset"), asyncpg.PostgresError("deadlock")]

        async def flaky(
            page: list[Message], cursor: str, polled_at: datetime | None = None
        ) -> list[str]:
            if failures:
                raise failures.pop(0)
            return await real(page, cursor, polled_at)

        monkeypatch.setattr(store, "insert_messages", flaky)
        sent = await h.inject("while the database hiccups")
        await h.wait_for_messages(1)
        assert await h.store.message_ids() == [sent.id]
        assert not failures
        assert "database error" in caplog.text


async def test_bad_response_is_logged_with_the_raw_body_and_retried(
    db: DbSchema, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    async with Harness.running(db) as h:
        h.fail_mail_api_with_body({"unexpected": "shape"})
        await h.wait_until(lambda: logged(caplog, "bad response"))
        assert "unexpected" in caplog.text  # the raw body
        h.heal_mail_api()
        sent = await h.inject("after the bad page")
        await h.wait_for_messages(1)
        assert await h.store.message_ids() == [sent.id]


async def logged(caplog: pytest.LogCaptureFixture, text: str) -> bool:
    return text in caplog.text


async def sync_ready(h: Harness) -> bool:
    return h.service is not None and h.service.sync is not None


async def test_service_start_releases_claims_left_by_a_dead_process(
    db: DbSchema, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    async with Harness.running(db) as h:
        await h.stop_service()
        case_id = await h.store.add_case("left behind")
        await h.store.add_event(case_id, "email")
        assert await h.store.claim_case("dead-run")
        assert await h.store.claim_case("other") is None
        await h.start_service()

        async def freed() -> bool:
            claim = await h.store.claim_case("fresh")
            return claim is not None and claim.id == case_id

        await h.wait_until(freed)
        assert "released 1 claim" in caplog.text
