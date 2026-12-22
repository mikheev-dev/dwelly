"""Logging setup, `log_context` and the readable line format."""

import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from dwelly.core.log import (
    KINDS,
    ContextFilter,
    ReadableFormatter,
    event,
    log_context,
    seen_sim_time,
    setup_logging,
    short_count,
    short_model,
    shorten,
)

SIM = datetime(2026, 4, 13, 9, 3, tzinfo=UTC)


@pytest.fixture(autouse=True)
def clean_root_logger(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # other tests move the process-wide sim clock
    monkeypatch.setattr(seen_sim_time, "now", None)
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    yield
    for handler in root.handlers[:]:
        if handler not in saved_handlers:
            handler.close()
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)


def read_log(path: Path) -> str:
    for handler in logging.getLogger().handlers:
        handler.flush()
    return path.read_text()


def test_setup_logging_writes_to_returned_file(tmp_path: Path) -> None:
    path = setup_logging("agent", tmp_path)
    logging.getLogger("t").info("hello")
    assert path.parent == tmp_path / "logs"
    assert path.name.startswith("agent-")
    assert path.suffix == ".log"
    assert "--:-- info" in read_log(path)
    assert read_log(path).rstrip().endswith("hello")


def test_setup_logging_is_idempotent(tmp_path: Path) -> None:
    setup_logging("agent", tmp_path)
    path = setup_logging("agent", tmp_path)
    logging.getLogger("t").info("once")
    assert read_log(path).count("once") == 1


def test_setup_logging_honours_level(tmp_path: Path) -> None:
    path = setup_logging("agent", tmp_path, "WARNING")
    logging.getLogger("t").info("quiet")
    logging.getLogger("t").warning("loud")
    text = read_log(path)
    assert "quiet" not in text
    assert "loud" in text


def test_debug_level_shows_ids_in_fixed_order_and_logger(tmp_path: Path) -> None:
    path = setup_logging("agent", tmp_path, "DEBUG")
    with log_context(call_id="k1", case_id="3", message_id="m1"):
        logging.getLogger("t").info("inside")
    line = read_log(path).strip()
    assert line.startswith("--:-- info")
    assert " #3   inside  [" in line
    assert line.endswith(" t case=3 msg=m1 call=k1]")


def test_info_level_hides_ids_but_shows_the_case(tmp_path: Path) -> None:
    path = setup_logging("agent", tmp_path)
    with log_context(case_id="3", run_id="r1"):
        logging.getLogger("t").info("inside")
    text = read_log(path)
    assert "#3   inside" in text
    assert "r1" not in text


def test_nested_contexts_merge_and_restore(tmp_path: Path) -> None:
    path = setup_logging("agent", tmp_path, "DEBUG")
    log = logging.getLogger("t")
    with log_context(case_id="1"):
        with log_context(run_id="r1"):
            log.info("inner")
        log.info("outer")
    log.info("after")
    lines = read_log(path).splitlines()
    assert lines[0].endswith("t case=1 run=r1]")
    assert lines[1].endswith("t case=1]")
    assert "case=" not in lines[2]


def test_chatty_library_loggers_are_quiet_at_info(tmp_path: Path) -> None:
    path = setup_logging("agent", tmp_path)
    logging.getLogger("httpx").info("HTTP Request: POST /v1/chat/completions")
    logging.getLogger("httpx2").info("HTTP Request: POST /v1/chat/completions")
    logging.getLogger("t").debug("idle poll")
    assert read_log(path) == ""


def test_log_format_setting_reaches_the_console(tmp_path: Path) -> None:
    setup_logging("agent", tmp_path, style="plain")
    console = next(
        h
        for h in logging.getLogger().handlers
        if isinstance(h.formatter, ReadableFormatter)
        and not isinstance(h, logging.FileHandler)
    )
    assert isinstance(console.formatter, ReadableFormatter)
    assert console.formatter.pretty is False


# --- the formatter ---------------------------------------------------------------------------


def record(
    message: str, level: int = logging.INFO, **extra: object
) -> logging.LogRecord:
    made = logging.LogRecord("dwelly.t", level, __file__, 1, message, None, None)
    for key, value in extra.items():
        setattr(made, key, value)
    ContextFilter().filter(made)
    return made


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_every_kind_pretty_has_icon_label_colour_and_sim_time(kind: str) -> None:
    line = ReadableFormatter("pretty").format(
        record("text", **event(kind, case=7, sim=SIM))
    )
    look = KINDS[kind]
    assert line.startswith(f"09:03 {look.icon} {look.colour}{look.label}")
    assert "\033[0m" in line
    assert line.endswith(" #7   text")


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_every_kind_plain_has_no_icon_or_colour(kind: str) -> None:
    line = ReadableFormatter("plain").format(
        record("text", **event(kind, case=7, sim=SIM))
    )
    assert line.startswith(f"09:03 {KINDS[kind].label} ")
    assert line.isascii() or "→" in line
    assert "\033" not in line
    assert line.endswith(" #7   text")


def test_labels_line_up_in_one_column() -> None:
    formatter = ReadableFormatter("plain")
    lines = [
        formatter.format(record("x", **event(kind, case=1, sim=SIM))) for kind in KINDS
    ]
    assert len({line.index("#1") for line in lines}) == 1


def test_sim_time_falls_back_to_the_seen_clock_then_dashes() -> None:
    formatter = ReadableFormatter("plain")
    assert formatter.format(record("x")).startswith("--:-- info")
    seen_sim_time.advance(SIM)
    seen_sim_time.advance(datetime(2026, 4, 13, 8, 0, tzinfo=UTC))  # never goes back
    assert formatter.format(record("x")).startswith("09:03 info")


def test_records_without_kind_are_shown_by_level() -> None:
    line = ReadableFormatter("plain").format(record("disk", logging.WARNING))
    assert "warning" in line
    assert line.endswith("disk")


def test_unknown_kind_rejected() -> None:
    with pytest.raises(ValueError, match="bogus"):
        event("bogus")


def test_wording_helpers() -> None:
    assert short_count(49) == "49"
    assert short_count(4321) == "4.3k"
    assert short_model("anthropic/claude-sonnet-5.5") == "sonnet"
    assert short_model("openai/gpt-5.6-luna") == "gpt-5.6-luna"
    assert shorten("Quote request:\n  front door lock", 20) == "Quote request: fron…"


def test_unknown_context_key_rejected() -> None:
    with pytest.raises(ValueError, match="bogus"), log_context(bogus="x"):
        pass


# --- mail bodies under `mail in` / `sent` ----------------------------------------------------


def test_body_is_indented_under_the_line() -> None:
    line = ReadableFormatter("plain").format(
        record(
            "hi",
            **event(
                "mail_in", sim=SIM, body="Hi,\nthe door is stuck.\n\nThanks, Aisha"
            ),
        )
    )
    first, *rest = line.splitlines()
    assert first.endswith("hi")
    assert rest[0].endswith("│ Hi,")
    assert rest[-1].endswith("│ Thanks, Aisha")
    assert "\033" not in line


def test_pretty_body_is_dimmed_and_can_be_switched_off() -> None:
    extra = event("sent", case=1, sim=SIM, body="Hello")
    pretty = ReadableFormatter("pretty").format(record("→ x", **extra))
    assert pretty.splitlines()[1].endswith("│ Hello\033[0m")
    quiet = ReadableFormatter("pretty", mail_body=False).format(record("→ x", **extra))
    assert "\n" not in quiet
