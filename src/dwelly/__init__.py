import logging

from dwelly.config import Settings
from dwelly.log import setup_logging

logger = logging.getLogger(__name__)


def main() -> None:
    settings = Settings.load()
    setup_logging("agent", settings.state_dir, settings.log_level)
    logger.info("agent starting")
