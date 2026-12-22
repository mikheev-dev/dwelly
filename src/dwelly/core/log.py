"""Logging setup and per-call context ids.

Every module logs through `logging`; `log_context` adds ids (case, message, run, call) to the
lines it covers, so one email can be followed through sync, runs and model calls.
"""

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from types import MappingProxyType

FORMAT = "%(asctime)s %(levelname)s %(name)s %(ctx)s%(message)s"

# id name -> short label, in the order they appear in a log line
LABELS = {"case_id": "case", "message_id": "msg", "run_id": "run", "call_id": "call"}

context: ContextVar[Mapping[str, str]] = ContextVar(
    "log_context", default=MappingProxyType({})
)


@contextmanager
def log_context(**ids: str) -> Iterator[None]:
    """Add ids to every log line emitted inside the block; nested blocks merge."""
    unknown = sorted(set(ids) - set(LABELS))
    if unknown:
        raise ValueError(f"unknown log context key: {', '.join(unknown)}")
    token = context.set({**context.get(), **ids})
    try:
        yield
    finally:
        context.reset(token)


class ContextFilter(logging.Filter):
    """Fill `record.ctx` with the ids set by `log_context`."""

    def filter(self, record: logging.LogRecord) -> bool:
        ids = context.get()
        parts = [f"{label}={ids[key]}" for key, label in LABELS.items() if key in ids]
        record.ctx = f"[{' '.join(parts)}] " if parts else ""
        return True


class ServiceHandlerMixin:
    """Marks handlers installed by `setup_logging` so a second call can replace them."""


class ServiceStreamHandler(ServiceHandlerMixin, logging.StreamHandler):
    """Console handler installed by `setup_logging`."""


class ServiceFileHandler(ServiceHandlerMixin, logging.FileHandler):
    """File handler installed by `setup_logging`."""


def setup_logging(service: str, state_dir: Path, level: str = "INFO") -> Path:
    """Log to the console and to `state_dir/logs/<service>-<timestamp>.log`; return that path.

    Replaces handlers from an earlier call, so calling it twice does not duplicate lines.
    """
    logs_dir = state_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    path = logs_dir / f"{service}-{datetime.now():%Y%m%d-%H%M%S}.log"

    root = logging.getLogger()
    for handler in root.handlers[:]:
        if isinstance(handler, ServiceHandlerMixin):
            root.removeHandler(handler)
            handler.close()

    formatter = logging.Formatter(FORMAT)
    for handler in (ServiceStreamHandler(), ServiceFileHandler(path, encoding="utf-8")):
        handler.setFormatter(formatter)
        handler.addFilter(ContextFilter())
        root.addHandler(handler)
    root.setLevel(level.upper())
    return path
