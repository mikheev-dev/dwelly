"""Local mock of the mailbox server: entry point `dwelly-mock` (separate from the agent).

Serves the mailbox API from memory, `/_mock/*` control routes, and a model proxy that forwards to
Anthropic. Parts: `mailbox` (state and rules), `server` (HTTP routes), `model_proxy`; the rehearsal:
`cast` (personas and beats as data), `personas` (the engine), `transcript`, `checks` (`dwelly-check-run`).
"""

import logging

from aiohttp import web

from dwelly.core.config import MockSettings
from dwelly.core.log import setup_logging
from dwelly.mock.mailbox import MockMailbox, SimClock, load_scenario
from dwelly.mock.server import create_app

logger = logging.getLogger(__name__)


async def build_app(settings: MockSettings) -> web.Application:
    """Load the scenario and build the aiohttp app with a fresh mailbox and clock."""
    scenario = await load_scenario()
    clock = SimClock(settings.start, settings.time_factor)
    mailbox = MockMailbox(scenario.agency, scenario.contacts, clock)
    return create_app(settings, mailbox, clock, scenario=scenario)


def main() -> None:
    """Run the mock server; exits at start when `ANTHROPIC_API_KEY` is missing."""
    settings = MockSettings.load()
    settings.upstream_key()  # refuse to start without ANTHROPIC_API_KEY
    log_path = setup_logging(
        "mock", settings.state_dir, settings.log_level, settings.log_format
    )
    logger.info(
        "mock mailbox on http://%s:%d, simulated time x%g, log %s",
        settings.host,
        settings.port,
        settings.time_factor,
        log_path,
    )
    web.run_app(build_app(settings), host=settings.host, port=settings.port, print=None)
