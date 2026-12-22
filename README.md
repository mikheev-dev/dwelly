# Dwelly mailbox agent

An AI agent that runs a lettings agency's shared mailbox over the interview server's HTTP API. It reads every incoming
email, sorts it into cases (one issue, any number of threads), decides how urgent each is, and sees each case through by
email: asks for details, finds a contractor, gets the landlord's written approval above the property's limit, answers the
tenant. Where the agency rules require a person it stops and hands the case to the operator, who decides in a web cabinet;
the agent then carries on from that decision. Hard rules (who may be written to, spending, personal data) are enforced in
code, whatever the model says.

## Start

| I want to | Read |
|---|---|
| Rehearse locally on the mock with the six morning cases | [docs/start.md, part A](docs/start.md#a-rehearsal-on-the-mock-the-morning) |
| Connect to the live server at the interview (tunnel, `.env`, `dwelly check`) | [docs/start.md, part B](docs/start.md#b-interview) |
| Change an agency rule live | [docs/architecture.md, where each rule lives](docs/architecture.md#where-each-agency-rule-lives) |

Short version: `uv sync`, put `ANTHROPIC_API_KEY=...` in `.env`, `docker compose up -d --build`, open
<http://127.0.0.1:8092>. For the interview: `docker compose -f compose.live.yaml up -d` with `BASE_URL`, `API_KEY` and
`WEBHOOK_URL` in `.env`.

## Documentation

- [docs/start.md](docs/start.md): the commands to start the rehearsal and the interview, and what to do when it breaks.
- [docs/architecture.md](docs/architecture.md): the system diagram, one email end to end, case states, where each agency rule
  lives (rule → code → test), restart and failure behaviour, concurrency.
- [docs/case-agent.md](docs/case-agent.md): how the case agent decides: the run, the prompt (with a real example), every
  tool and refusal, `authorise_work`, operator decisions, emergencies, silence, models and cost, evals, known limits.

## Tests

```sh
docker compose up -d db                  # the db, component and e2e tests need Postgres
uv run python -m pytest -q               # everything free: unit, db, component, contract, e2e (724 tests)
uv run python -m pytest -q -m unit       # pure logic only, no Docker needed (376 tests)
uv run ruff check . --fix && uv run ruff format .
```

| Level (marker) | What it tests | Needs |
|---|---|---|
| `unit` | Pure logic: `policy`, guards, spend rules, prompts, triage decisions | nothing |
| `db` | `Store` on real Postgres, one temporary schema per test | Postgres |
| `component` | Triage, case agent, dispatcher, cabinet with a fake model and a real store | Postgres |
| `contract` | Mock routes and the agent's HTTP clients against `openapi.json` | nothing (loopback) |
| `e2e` | The real mock and the real agent in one process, scripted model | Postgres |
| `smoke` (not in the default run) | `dwelly check` against a running server: `BASE_URL=... API_KEY=... uv run python -m pytest -q -m smoke tests/smoke` | a server, < $0.01 |
| live rehearsal (not pytest) | `docker compose up` with real models, then `uv run dwelly-check-run` | Anthropic key, ≈ $0.5–1 per morning (estimate) |

Model evals (paid, cents): `scripts/eval_triage.py`, `scripts/eval_agent.py` (see [case-agent.md](docs/case-agent.md#evals)).

## Project layout

| Path | Holds |
|---|---|
| `src/dwelly/__init__.py` | `main()`: entry point `dwelly` (the agent) and `dwelly check` (smoke check); the module map in its docstring |
| `src/dwelly/service.py` | Wires settings, store, mail client, poller, webhook route, triage and dispatcher |
| `src/dwelly/check.py` | `dwelly check`: messages, contacts, models, one chat call, webhook subscription and route |
| `src/dwelly/policy.py` | The agency rules (urgency, reply hours, chase intervals, hand-over topics, limits) and the rules text for prompts |
| `src/dwelly/core/` | `config` (settings from environment variables), `log` (log lines with case/message/run/call ids), `untrusted` (email text fenced off in prompts) |
| `src/dwelly/mail/` | `wire` (API models), `api` (`MailboxApi`, the only mail HTTP client), `poller` (`MailPoller`, polling), `webhook` (signature check, route, registration) |
| `src/dwelly/model/` | `client` (`ModelClient`, the only caller of a model), `fakes` (its test double) |
| `src/dwelly/store/` | `store` (`Store`, all Postgres access), `records` (row dataclasses), `schema.sql` (applied at every start) |
| `src/dwelly/triage/` | `prompt`, `classifier` (one model call), `decider` (pure rules), `worker` (`Triage`, the queue over untriaged mail) |
| `src/dwelly/agent/` | `loop` (`CaseAgent`: one run), `toolbox` + `tools` (the tools), `guards` + `spend` (hard rules), `prompt` (`CasePrompt`), `outbox` (safe send), `staff` (operator decisions done by code), `judge` (go-ahead check), `acks` (emergency acknowledgement), `dispatcher` (slots, silence, runs) |
| `src/dwelly/cabinet/` | The operator cabinet (Streamlit): `app`, `queries`, `view` |
| `src/dwelly/mock/` | The local mock server and the rehearsal: mailbox, model proxy, webhooks, personas, transcript, `dwelly-check-run` |
| `evals/`, `scripts/` | Labelled eval data and the eval scripts |
| `compose.yaml` / `compose.live.yaml` | Rehearsal (db, mock, agent, cabinet) / interview (db, agent, cabinet) |
| `tests/` | `unit/`, `db/`, `component/`, `contract/`, `e2e/`, `smoke/` |
