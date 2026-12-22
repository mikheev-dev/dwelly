"""Dwelly: an AI agent that runs a lettings agency's mailbox over an HTTP API.

Flow: `sync` polls the mailbox and writes new mail to Postgres (`store`); `triage` links each
inbound email to a case (or opens one) and hands emergencies to the operator; a later phase adds
a dispatcher that runs one case agent per case that needs work (its tools exist: `agent.Toolbox`).
The mock server (`dwelly.mock`) is a separate entry point that stands in for the API.

Module map:
- `config`: settings from environment variables (`Settings`, `MockSettings`)
- `log`: logging setup and per-call context ids
- `wire`: pydantic models of the mailbox API objects, time helpers
- `api`: `MailboxApi`, the only HTTP client for the mailbox
- `model_client`: `ModelClient`, the only caller of the language model; `fakes`: its test double
- `policy`: the agency's rules (urgency, reply hours, hand-over topics, spend limit), pure
- `store`, `schema.sql`: Postgres storage (`Store`) and its tables
- `sync`: `MailboxSync`, the polling loop that stores new mail
- `triage`: `TriagePrompt`, `TriageDecision` (pure rules), `TriageClassifier` (model call, no
  database) and `Triage` (the worker over the untriaged mail)
- `guards`: `Guards`, the hard rules the case agent's tools enforce (pure checks returning a refusal text)
- `case_prompt`: `CasePrompt`, `strip_quoted`: the case agent's prompt from case data (pure)
- `agent`: `Toolbox`, the case agent's tools with their schemas (the tool loop comes with phase 5b)
- `cabinet/`: the operator cabinet, a separate Streamlit service that talks only to Postgres
  (`view` pure helpers, `queries` `CabinetQueries` reads and decision writes, `app` the page script)
- `service`: wires settings, store, API client, sync and triage; handles shutdown signals
- `evals/`, `scripts/eval_triage.py` (outside the package): labelled emails and the script that scores triage per model
- `mock/`: local mock of the mailbox API and the model proxy (`mailbox`, `server`, `model_proxy`)
"""

import asyncio
import logging

from dwelly.config import Settings
from dwelly.log import setup_logging
from dwelly.service import serve

logger = logging.getLogger(__name__)


def main() -> None:
    """Entry point `dwelly`: load settings, set up logging, run the service until a signal."""
    settings = Settings.load()
    setup_logging("agent", settings.state_dir, settings.log_level)
    logger.info("agent starting")
    asyncio.run(serve(settings))
