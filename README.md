# Dwelly mailbox

Install with `uv sync` (Python 3.14). The loopback mock stores synthetic mail in memory. Restarting it clears mail. Use a fresh agent database for a fresh mailbox. No actual email is delivered.

```sh
MOCK_API_KEY=local-mail MOCK_CONTROL_KEY=local-control uv run dwelly-mock
```

From another terminal, inject a message and read sent mail.

```sh
curl -sS -H 'Authorization: Bearer local-control' -H 'Content-Type: application/json' http://127.0.0.1:8090/_mock/inbound -d '{"from":{"email":"aisha.rahman@example.com"},"subject":"Lock","text":"My front door will not lock. Can someone come today?"}'
curl -sS -H 'Authorization: Bearer local-mail' 'http://127.0.0.1:8090/messages?direction=outbound'
```

Send another injection with `in_reply_to` set to the observed outbound ID to continue that thread. Follow `next_cursor` until null, then keep the last `cursor` for the next poll. Advance simulated time with a control POST to `/_mock/advance` with `{"seconds":900}`. No clock notification is sent.

## Implementation progress

- [x] Local mailbox, contacts, clock, signed callbacks, synthetic chat and budget ledger
- [x] Case agent, typed tools, SQLite history, triage, priority dispatch, receipt recovery
- [x] Repair, pet, privacy and approval rules
- [x] HTTP client and staff cabinet
- [x] Agent startup, Docker Compose deployment
- [x] Automated end-to-end stories and Claude rehearsal
## Deployment
Run `docker compose up -d --build` and open http://127.0.0.1:8092/ for the cabinet. Only the mock and the cabinet publish ports to localhost. Run `docker compose restart agent` for recovery.

## Rehearsal

Use a fresh stack for each story. The mailbox lives in the mock process. The agent database survives restarts under `.state/agent/`. Choose a new run name whenever the mock is recreated.

```sh
export DWELLY_RUN="demo-$(date +%s)"
docker compose up -d --force-recreate --build
docker compose run --rm --no-deps --build rehearsal
```

The driver plays Aisha, Keyline, Peter and Ingrid. It injects a duplicate event, omits a callback, submits stale and current operator forms and checks the actual outgoing recipient, reply thread and booking sequence. Run `uv run pytest -q` for the additional agent restart test with an isolated mailbox. All default tests use scripted responses.

For a staff walkthrough, start a fresh stack, inject a flood report from `ingrid.solberg@example.com` and open the highlighted case. Enter an exact acknowledgement and return the case. Refresh the case page to see the receipt. The acknowledgement alone does not resolve a flood.

### Optional metered Claude run

Use synthetic mail only. Docker Compose passes `ANTHROPIC_API_KEY` to the mock from the environment or local ignored environment file. Do not share resolved Compose configuration. Only model requests go to Anthropic. Keep the same checkout and ledger for all paid runs.

```sh
export DWELLY_RUN="haiku-$(date +%s)"
docker compose -f compose.yaml -f compose.claude.yaml up -d --build --force-recreate
docker compose run --rm --no-deps --build rehearsal
curl -sS -H 'Authorization: Bearer local-control' http://127.0.0.1:8090/_mock/usage
docker compose down
```

`MOCK_TRIAGE_MODEL` and `MOCK_CASE_MODEL` both default to `claude-haiku-4-5-20251001`. The two Dwelly model names in the local client are logical aliases. The mock also accepts `claude-sonnet-4-6` for either slot. The ledger records the actual provider ID. [Standard prices](https://platform.claude.com/docs/en/about-claude/pricing) in USD per million input/output tokens are 1/5 for Haiku and 3/15 for Sonnet. There is no automatic upgrade. The proxy uses text and function calls, without paid server tools.

The shared SQLite ledger at `.state/usage/claude.sqlite` reserves $0.50 or $6.10 before each request, caps output at 2,048 tokens and stops at $18 or 150 calls. Unknown usage keeps its full reservation. Counts use the returned usage, and costs are estimates. This limit applies to this mock using this ledger. Other clients and other checkouts have independent costs. Leave the ledger intact. Never expose the local mock with its demo credentials.
