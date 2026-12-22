"""`/_mock/transcript` and `/_mock/usage` over a real app with a fake persona writer (no model calls)."""

from datetime import UTC, datetime

from aiohttp.test_utils import TestClient, TestServer

from dwelly.core.config import MockSettings
from dwelly.mock.mailbox import MockMailbox, SimClock, load_scenario
from dwelly.mock.personas import Written
from dwelly.mock.server import MockServer
from dwelly.mock.transcript import Transcript

START = datetime(2026, 4, 13, 9, 0, tzinfo=UTC)
AUTH = {"Authorization": "Bearer mock-control"}
MAIL_AUTH = {"Authorization": "Bearer mocked"}


class OneLineWriter:
    async def write(self, system: str, user: str) -> Written:
        return Written("Yes, that works.", 100, 20, 0.002)


async def started(mode: str) -> tuple[TestClient, MockServer, SimClock]:
    scenario = await load_scenario()
    clock = SimClock(START, 20, lambda: 0.0)
    mailbox = MockMailbox(scenario.agency, scenario.contacts, clock)
    settings = MockSettings(ANTHROPIC_API_KEY="unused", scenario_mode=mode)
    server = MockServer(
        settings, mailbox, clock, scenario=scenario, writer=OneLineWriter()
    )
    client = TestClient(TestServer(server.build()))
    await client.start_server()
    return client, server, clock


async def test_transcript_groups_mail_by_person_with_scripted_ids() -> None:
    client, server, clock = await started("1")
    try:
        clock.advance(3)
        await server.rehearsal.step()  # Aisha's opening email
        sent = await client.post(
            "/messages",
            json={
                "to": ["aisha.rahman@example.com"],
                "text": "Does the latch hold?",
                "in_reply_to": "msg_" + server.mailbox.run_token + "1",
            },
            headers=MAIL_AUTH,
        )
        assert sent.status == 201
        clock.advance(14)
        await server.rehearsal.step()  # her reply
        response = await client.get("/_mock/transcript", headers=AUTH)
        transcript = Transcript.model_validate(await response.json())
        assert transcript.mode == "1" and transcript.cases == [1]
        [aisha] = [
            p for p in transcript.people if p.email == "aisha.rahman@example.com"
        ]
        assert aisha.role == "tenant" and aisha.name == "Aisha Rahman"
        assert [m.direction for m in aisha.messages] == [
            "inbound",
            "outbound",
            "inbound",
        ]
        assert [s.key for s in transcript.scripted] == ["aisha:first"]
        assert transcript.scripted[0].message_id == aisha.messages[0].id
        text = await (
            await client.get("/_mock/transcript?format=text", headers=AUTH)
        ).text()
        assert "=== Aisha Rahman <aisha.rahman@example.com> (tenant)" in text
        assert "Does the latch hold?" in text and "Yes, that works." in text
    finally:
        await client.close()


async def test_transcript_lists_manual_steps_and_needs_the_control_key() -> None:
    client, _, _ = await started("19")
    try:
        assert (await client.get("/_mock/transcript", headers=MAIL_AUTH)).status == 401
        transcript = Transcript.model_validate(
            await (await client.get("/_mock/transcript", headers=AUTH)).json()
        )
        assert [(s.case, s.kind, s.due) for s in transcript.manual_steps] == [
            (19, "operator", False)
        ]
        assert transcript.cases == [3, 19]
    finally:
        await client.close()


async def test_usage_keeps_persona_and_agent_cost_apart() -> None:
    client, server, clock = await started("6")
    try:
        server.proxy.total_usd = 0.5
        server.proxy.calls = 3
        server.proxy.usd_by_model = {"claude-sonnet-5-5": 0.5}
        await server.mailbox.send(
            __import__(
                "dwelly.mail.wire", fromlist=["SendMessage"]
            ).SendMessage.model_validate(
                {"to": ["nadia.costa@example.com"], "text": "Hi"}
            )
        )
        clock.advance(11)
        await server.rehearsal.step()
        usage = await (await client.get("/_mock/usage", headers=AUTH)).json()
        assert usage["agent"] == {
            "calls": 3,
            "usd": 0.5,
            "usd_by_model": {"claude-sonnet-5-5": 0.5},
        }
        assert usage["personas"]["calls"] == 1 and usage["personas"]["usd"] == 0.002
        assert usage["personas"]["prompt_tokens"] == 100
        assert usage["total_usd"] == 0.502 and usage["max_usd"] == 5.0
    finally:
        await client.close()


async def test_mode_off_serves_an_empty_rehearsal() -> None:
    client, server, _ = await started("off")
    try:
        assert server.rehearsal is None
        transcript = Transcript.model_validate(
            await (await client.get("/_mock/transcript", headers=AUTH)).json()
        )
        assert transcript.people == [] and transcript.scripted == []
        usage = await (await client.get("/_mock/usage", headers=AUTH)).json()
        assert usage["personas"]["calls"] == 0
    finally:
        await client.close()
