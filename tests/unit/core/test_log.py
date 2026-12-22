"""Logging setup and `log_context`."""

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from dwelly.core.log import log_context, setup_logging


@pytest.fixture(autouse=True)
def clean_root_logger() -> Iterator[None]:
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
    assert "INFO t hello" in read_log(path)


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


def test_context_ids_in_fixed_order(tmp_path: Path) -> None:
    path = setup_logging("agent", tmp_path)
    with log_context(call_id="k1", case_id="c1", message_id="m1"):
        logging.getLogger("t").info("inside")
    assert "[case=c1 msg=m1 call=k1] inside" in read_log(path)


def test_no_context_means_no_brackets(tmp_path: Path) -> None:
    path = setup_logging("agent", tmp_path)
    logging.getLogger("t").info("plain")
    assert " t plain" in read_log(path)


def test_nested_contexts_merge_and_restore(tmp_path: Path) -> None:
    path = setup_logging("agent", tmp_path)
    log = logging.getLogger("t")
    with log_context(case_id="c1"):
        with log_context(run_id="r1"):
            log.info("inner")
        log.info("outer")
    log.info("after")
    text = read_log(path)
    assert "[case=c1 run=r1] inner" in text
    assert "[case=c1] outer" in text
    assert " t after" in text


def test_unknown_context_key_rejected() -> None:
    with pytest.raises(ValueError, match="bogus"), log_context(bogus="x"):
        pass
