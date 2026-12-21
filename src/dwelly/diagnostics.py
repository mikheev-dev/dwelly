"""Log traceback locations without exception values, source text or locals."""

from pathlib import Path
from traceback import extract_tb


def failure_location(exc: BaseException) -> str:
    frames = extract_tb(exc.__traceback__)
    locations = " → ".join(
        f"{Path(frame.filename).name}:{frame.lineno} in {frame.name}"
        for frame in frames
    )
    return f"{type(exc).__name__} at {locations}" if locations else type(exc).__name__
