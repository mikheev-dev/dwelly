"""Text from outside people that goes into a prompt: the tags it must not close, one-line cleaning, the size limit.

Shared by `triage` and `case_prompt`, so one rule decides what "data inside tags" means.
"""

import re

BODY_LIMIT = 4000  # characters of one email shown to a model
LINE_LIMIT = (
    300  # characters of a title, summary, name or event text shown outside the tags
)
# Tags the prompts use to delimit data; an email must not be able to open or close them.
TAG = re.compile(r"<(/?\s*)(email|cases)\b", re.IGNORECASE)


def defang(text: str) -> str:
    """Make `<email`, `</email` and the `cases` tags in a text harmless, so it cannot close its own tag."""
    return TAG.sub(r"&lt;\1\2", text)


def one_line(text: str, limit: int = LINE_LIMIT) -> str:
    """Whitespace collapsed to single spaces, tags defanged, cut to `limit` characters."""
    return defang(" ".join(text.split()))[:limit]


def attribute(value: str) -> str:
    """A value for a tag attribute."""
    return value.replace('"', "'").replace("<", "").replace(">", "")
