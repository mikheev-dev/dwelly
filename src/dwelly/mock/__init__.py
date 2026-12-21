"""Local mock of the mailbox server."""

import logging

from aiohttp import web

from dwelly.config import MockSettings
from dwelly.log import setup_logging
from dwelly.mock.mailbox import MockMailbox, SimClock, load_scenario
from dwelly.mock.server import create_app

logger = logging.getLogger(__name__)


def main() -> None:
    settings = MockSettings.from_env()
    log_path = setup_logging("mock", settings.state_dir, settings.log_level)
    scenario = load_scenario()
    clock = SimClock(settings.start, settings.time_factor)
    mailbox = MockMailbox(scenario.agency, scenario.contacts, clock)
    logger.info(
        "mock mailbox on http://%s:%d, simulated time x%g, log %s",
        settings.host,
        settings.port,
        settings.time_factor,
        log_path,
    )
    web.run_app(
        create_app(settings, mailbox, clock),
        host=settings.host,
        port=settings.port,
        print=None,
    )
