import logging
import os
from pathlib import Path

from aiohttp import web

from .budget import Budget
from .server import application


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s"
    )
    port = int(os.getenv("MOCK_PORT", "8090"))
    logging.getLogger(__name__).info("Starting mock mailbox on loopback port %d", port)
    mode = os.getenv("MOCK_MODEL_MODE", "scripted")
    provider = None
    if mode == "claude":
        key = os.environ["ANTHROPIC_API_KEY"]
        if not key or key in (
            os.environ["MOCK_API_KEY"],
            os.environ["MOCK_CONTROL_KEY"],
        ):
            raise ValueError("Distinct provider credentials required")
        provider = (key, Budget(Path(".state/usage/claude.sqlite")))
    elif mode != "scripted":
        raise ValueError("Unknown mode")
    web.run_app(
        application(
            os.environ["MOCK_API_KEY"],
            os.environ["MOCK_CONTROL_KEY"],
            os.getenv("MOCK_WEBHOOK_URL", "http://127.0.0.1:8091/webhooks/mail"),
            os.getenv("MOCK_SCENARIO", "default"),
            provider,
        ),
        host=os.getenv("LISTEN_HOST", "127.0.0.1"),
        port=port,
        access_log=None,
        print=None,
    )
