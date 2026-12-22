"""Logging setup, per-call context ids and the readable line format.

Every module logs through `logging`. A meaningful event passes `extra=event(kind, ...)`, so the
formatter can print it as one plain line: sim time, icon, kind, case number, message
(`09:03 ✉️  sent       #1 → Keyline Locksmiths "Quote request…"`). Routine detail (polls, API
calls) is logged at DEBUG. `log_context` adds ids (case, message, run, call) to the lines it covers;
the case id becomes the `#n` column, the rest is shown only at `LOG_LEVEL=DEBUG`.
The sim time is the latest message date the process has seen (`seen_sim_time`, fed by `MailboxApi`).
"""

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

LogFormat = Literal["pretty", "plain"]

# id name -> short label, in the order they appear in a log line
LABELS = {"case_id": "case", "message_id": "msg", "run_id": "run", "call_id": "call"}

# Loggers of libraries whose INFO lines are one per request: kept at WARNING unless LOG_LEVEL=DEBUG.
CHATTY_LOGGERS = ("httpx", "httpx2", "httpcore", "openai", "aiohttp.access")

RESET = "\033[0m"


@dataclass(frozen=True)
class Kind:
    """How one kind of event looks in a line: icon, label and ANSI colour.

    `icon` is padded to two terminal columns (one-column marks such as `▶` carry a space).
    """

    icon: str
    label: str
    colour: str


KINDS = {
    "mail_in": Kind("📩", "mail in", "\033[36m"),
    "triage": Kind("🏷", "triage", "\033[35m"),
    "flagged": Kind("🚩", "flagged", "\033[31m"),
    "run": Kind("▶ ", "run", "\033[1m"),
    "run_end": Kind("■ ", "run end", "\033[1m"),
    "model": Kind("🤖", "model", "\033[2m"),
    "sent": Kind("✉️ ", "sent", "\033[32m"),
    "wait": Kind("⏸ ", "wait", "\033[34m"),
    "refused": Kind("⛔", "refused", "\033[33m"),
    "handover": Kind("🙋", "hand-over", "\033[33m"),
    "no_reply": Kind("⏰", "no reply", "\033[34m"),
    "emergency": Kind("🚨", "emergency", "\033[31;1m"),
    "operator": Kind("👤", "operator", "\033[32m"),
    "closed": Kind("✅", "closed", "\033[32m"),
}
# Records without a kind are shown by level.
LEVEL_KINDS = {
    logging.DEBUG: Kind("· ", "debug", "\033[2m"),
    logging.INFO: Kind("· ", "info", ""),
    logging.WARNING: Kind("⚠️ ", "warning", "\033[33m"),
    logging.ERROR: Kind("❌", "error", "\033[31m"),
    logging.CRITICAL: Kind("❌", "error", "\033[31;1m"),
}
LABEL_WIDTH = max(len(k.label) for k in [*KINDS.values(), *LEVEL_KINDS.values()])

context: ContextVar[Mapping[str, str]] = ContextVar(
    "log_context", default=MappingProxyType({})
)


class SeenSimTime:
    """The latest simulated time this process has seen (newest message date); `MailboxApi` advances it.

    Process-wide on purpose: the poller sees the clock move, every task's log line shows it.
    It never goes back, like `Store.sim_now`.
    """

    def __init__(self) -> None:
        self.now: datetime | None = None

    def advance(self, moment: datetime) -> None:
        if self.now is None or moment > self.now:
            self.now = moment


seen_sim_time = SeenSimTime()


def event(
    kind: str,
    case: int | None = None,
    sim: datetime | None = None,
    body: str | None = None,
) -> dict[str, Any]:
    """The `extra` of a meaningful log line: its kind (a `KINDS` key), case and sim time when known.

    `body` is an email's new text (quoted history already cut, see `agent.prompt.strip_quoted`),
    printed under the line when the formatter has `mail_body` on.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown log kind: {kind}")
    return {"kind": kind, "case": case, "sim": sim, "body": body}


def short_count(tokens: int) -> str:
    """`4321` -> `4.3k`; below a thousand as is."""
    return str(tokens) if tokens < 1000 else f"{tokens / 1000:.1f}k"


def short_model(model_id: str) -> str:
    """`anthropic/claude-sonnet-5.5` -> `sonnet`; other ids lose only their provider."""
    name = model_id.rsplit("/", 1)[-1]
    if name.startswith("claude-"):
        return name.removeprefix("claude-").split("-")[0]
    return name


def shorten(text: str, limit: int = 60) -> str:
    """One line of at most `limit` characters, `…` when cut."""
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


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
    """Copy the ids set by `log_context` onto the record (`record.ids`) for `ReadableFormatter`."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.ids = dict(context.get())
        return True


class ReadableFormatter(logging.Formatter):
    """`<sim time> <icon> <kind> <#case> <message>`; used by the handlers of `setup_logging`.

    `pretty` adds icons and colours; `plain` is the same columns without them (for files).
    `detail` (LOG_LEVEL=DEBUG) appends wall time, logger name and the context ids.
    """

    def __init__(
        self,
        style: LogFormat = "pretty",
        detail: bool = False,
        mail_body: bool = True,
    ) -> None:
        super().__init__()
        self.pretty = style == "pretty"
        self.detail = detail
        self.mail_body = mail_body

    def format(self, record: logging.LogRecord) -> str:
        ids: dict[str, str] = getattr(record, "ids", None) or dict(context.get())
        kind = KINDS.get(getattr(record, "kind", None) or "") or LEVEL_KINDS.get(
            record.levelno, LEVEL_KINDS[logging.INFO]
        )
        case = getattr(record, "case", None) or ids.get("case_id")
        sim: datetime | None = getattr(record, "sim", None) or seen_sim_time.now
        clock = sim.astimezone(UTC).strftime("%H:%M") if sim else "--:--"
        case_text = f"#{case}" if case else ""
        label = f"{kind.label:<{LABEL_WIDTH}}"
        message = record.getMessage()
        if self.pretty:
            end = RESET if kind.colour else ""
            line = f"{clock} {kind.icon} {kind.colour}{label}{end} {case_text:<4} {message}"
        else:
            line = f"{clock} {label} {case_text:<4} {message}"
        if self.detail:
            extra = " ".join(
                f"{short}={ids[key]}" for key, short in LABELS.items() if key in ids
            )
            wall = datetime.fromtimestamp(record.created).strftime("%H:%M:%S")
            line += f"  [{wall} {record.name}{' ' + extra if extra else ''}]"
        body = getattr(record, "body", None)
        if body and self.mail_body:
            line += self.body_text(body)
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        return line

    def body_text(self, body: str) -> str:
        """The email text under its line: every line behind `│`, dim in colour mode."""
        dim, end = ("\033[2m", RESET) if self.pretty else ("", "")
        return "".join(f"\n{' ' * 9}{dim}│ {text}{end}" for text in body.splitlines())


class ServiceHandlerMixin:
    """Marks handlers installed by `setup_logging` so a second call can replace them."""


class ServiceStreamHandler(ServiceHandlerMixin, logging.StreamHandler):
    """Console handler installed by `setup_logging`."""


class ServiceFileHandler(ServiceHandlerMixin, logging.FileHandler):
    """File handler installed by `setup_logging`."""


def setup_logging(
    service: str,
    state_dir: Path,
    level: str = "INFO",
    style: LogFormat = "pretty",
    mail_body: bool = True,
) -> Path:
    """Log to the console (`style`) and to `state_dir/logs/<service>-<timestamp>.log` (plain); return that path.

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

    detail = level.upper() == "DEBUG"
    console = ServiceStreamHandler()
    console.setFormatter(ReadableFormatter(style, detail, mail_body))
    file = ServiceFileHandler(path, encoding="utf-8")
    file.setFormatter(ReadableFormatter("plain", detail, mail_body))
    for handler in (console, file):
        handler.addFilter(ContextFilter())
        root.addHandler(handler)
    root.setLevel(level.upper())
    for name in CHATTY_LOGGERS:
        logging.getLogger(name).setLevel(logging.DEBUG if detail else logging.WARNING)
    return path
