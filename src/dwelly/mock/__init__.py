"""Local mock of the mailbox server."""

import logging

from aiohttp import web

from dwelly.config import MockSettings
from dwelly.log import setup_logging
from dwelly.mock.mailbox import MockMailbox, SimClock, load_scenario
from dwelly.mock.server import create_app

logger = logging.getLogger(__name__)


async def build_app(settings: MockSettings) -> web.Application:
    scenario = await load_scenario()
    clock = SimClock(settings.start, settings.time_factor)
    mailbox = MockMailbox(scenario.agency, scenario.contacts, clock)
    return create_app(settings, mailbox, clock)


def main() -> None:
    settings = MockSettings.load()
    settings.upstream_key()  # refuse to start without ANTHROPIC_API_KEY
    log_path = setup_logging("mock", settings.state_dir, settings.log_level)
    logger.info(
        "mock mailbox on http://%s:%d, simulated time x%g, log %s",
        settings.host,
        settings.port,
        settings.time_factor,
        log_path,
    )
    web.run_app(build_app(settings), host=settings.host, port=settings.port, print=None)
