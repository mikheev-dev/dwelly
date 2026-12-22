"""Dwelly: an AI agent that runs a lettings agency's mailbox over an HTTP API.

Flow: `poller` polls the mailbox and writes new mail to Postgres (`store`); `triage` links each
inbound email to a case (or opens one) and hands emergencies to the operator; the `Dispatcher` runs one
`CaseAgent` per case that needs work (a bounded tool loop over `agent.toolbox.Toolbox`), acknowledges
emergencies and notices silence.
The mock server (`dwelly.mock`) is a separate entry point that stands in for the API.

Module map:
- `core/`: `config` (settings from environment variables), `log` (logging setup, per-call context ids, the readable line format),
  `untrusted` (helpers that fence off outside text in prompts)
- `mail/`: `wire` (pydantic models of the mailbox API objects, time helpers), `api` (`MailboxApi`, the only
  HTTP client for the mailbox), `poller` (`MailPoller`, the polling loop that stores new mail), `webhook`
  (`sign`/`verify`, `WebhookReceiver` route, registration: webhooks only wake the poll)
- `model/`: `client` (`ModelClient`, the only caller of the language model), `fakes` (its test double)
- `policy`: the agency's rules (urgency, reply hours, hand-over topics, spend limit), pure
- `store/`: `records` (row dataclasses), `store` (`Store`, Postgres access), `schema.sql` (its tables)
- `triage/`: `models` (`Issue`, `TriageOutput`), `prompt` (`TriagePrompt`, hints, impersonation check),
  `decider` (`TriageDecision`, `Decider`: the pure rules), `classifier` (`TriageClassifier`: model call, no
  database), `worker` (`Triage`, `TriageTiming`: the worker over the untriaged mail)
- `agent/`: `tools` (tool argument models, `ToolResult`), `toolbox` (`Toolbox`, the case agent's tools),
  `guards` (`Guards`, the hard rules the tools enforce), `prompt` (`CasePrompt`, `KnownFacts`, `strip_quoted`),
  `loop` (`CaseAgent`, `RunState`, `RunResult`: one run top to bottom, its `gate`; diagram in its docstring),
  `staff` (`StaffDecisions`: operator `send_text` / `close` done by code), `outbox` (`Outbox`: the one
  safe send, D20), `spend` (quotes and approvals from events, pure), `narrate` (the run's log lines in plain words), `judge` (`ContractorJudge`: Haiku backstop on mail to a contractor not yet authorised), `acks` (`EmergencyAcks`: the fixed
  emergency acknowledgement), `dispatcher` (`Dispatcher`: one poll = acks, silence, claims and runs)
- `cabinet/`: the operator cabinet, a separate Streamlit service that talks only to Postgres
  (`view` pure helpers: plain-word states, reasons, event and feed rows; `queries` `CabinetQueries`
  reads, live strip, activity feed and decision writes; `app` the pages Cases / case / Live / Usage;
  `.streamlit/config.toml` the theme)
- `check`: `dwelly check`, the smoke check of a server (mail, contacts, models, one chat call, webhook)
- `service`: wires settings, store, API client, poller, webhook route, triage and the dispatcher; handles shutdown signals
- `evals/`, `scripts/eval_triage.py` (outside the package): labelled emails and the script that scores triage per model
- `mock/`: local mock of the mailbox API and the model proxy (`mailbox`, `server`, `webhooks`, `model_proxy`) plus the rehearsal:
  `cast` (personas and beats as data), `personas` (engine), `transcript`, `checks` (`dwelly-check-run`)
"""

import asyncio
import logging
import sys

from dwelly.check import parse_command, run_check
from dwelly.core.config import Settings
from dwelly.core.log import setup_logging
from dwelly.service import serve

logger = logging.getLogger(__name__)


def main() -> None:
    """Entry point `dwelly`: run the service until a signal; `dwelly check` runs the smoke check instead."""
    if parse_command(sys.argv[1:]) == "check":
        raise SystemExit(run_check())
    settings = Settings.load()
    setup_logging(
        "agent",
        settings.state_dir,
        settings.log_level,
        settings.log_format,
        settings.log_mail_body,
    )
    logger.info("agent starting")
    asyncio.run(serve(settings))
