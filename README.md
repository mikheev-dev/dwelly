# Dwelly mailbox

Start with `docker compose up -d --build` and open [the cabinet](http://127.0.0.1:8092/). Use [the rehearsal commands](#rehearsal) for a fresh scenario. For local Python development install with `uv sync` (Python 3.14). The loopback mock stores synthetic mail in memory. Restarting it clears mail. Use a fresh agent database for a fresh mailbox. No actual email is delivered.

### Standalone mock for development

Skip this command when Compose is running.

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

Only the mock and the cabinet publish ports to localhost. Run `docker compose restart agent` for recovery.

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

## Interview runbook

1. Install in advance with `uv sync`. Run `uv run pytest -q` and `uv run ruff check .`. Keep the Claude override off. Stop the local stack with `docker compose down` before using its ports for the interview.
2. Open a public HTTPS tunnel to the callback listener alone on port 8091. Set `WEBHOOK_URL` to that public address ending in `/webhooks/mail`. Keep port 8092 private. The cabinet assumes one trusted local operator. It has no account authentication.
3. Set `BASE_URL` to the interviewer’s mailbox root, `API_KEY` to the provided key, `DWELLY_DB` to a new SQLite file, and `RUN_ID` to a non-secret label. Set `TRIAGE_MODEL` and `CASE_MODEL` to allowed proxy names. The interview client only calls the supplied server. Start with `uv run dwelly`.
4. Check the logs for callback registration and readiness, then open [the cabinet](http://127.0.0.1:8092/). If the ping fails, look for a tunnel or path mismatch. Polling still runs every two real seconds. On a model error check discovery and configured names. A failed mailbox sync blocks sending.
5. On a hold, read the evidence and decision log. Submit exact safe reply text to the indicated verified recipient or retry with the field empty. If a form is stale, reload it. On a possible duplicate case, attach only compatible evidence to the intended held case, then review it there. For uncertain delivery, inspect exact receipt candidates. Never resend merely because the HTTP response was lost.
6. For a restart, keep the same database and mailbox. A different run needs a fresh path. Compare the case history with [usage](http://127.0.0.1:8092/usage) and the proxy call IDs. Scripted token counts are synthetic. Live pricing depends on the proxy.
7. For the rule change, edit `HOURS` in [policy.py](src/dwelly/policy.py) and update the deadline test. The next startup refreshes open deadlines with a recorded start time. The prompt reads the same rule. Run `uv run pytest -q tests/test_policy.py tests/test_rehearsal.py` before resuming.

## Code map and limits

- [service](src/dwelly/service.py) runs [webhook verification](src/dwelly/webhook.py), [mailbox sync](src/dwelly/mailbox.py) and the [cabinet](src/dwelly/cabinet.py) on one event loop.
- [triage](src/dwelly/triage.py) proposes issue links. [SQLite](src/dwelly/store.py) persists messages, case snapshots, holds, decisions and pending sends. [Dispatch](src/dwelly/dispatcher.py) allows four active cases, at most three routine, and checks revisions.
- [Case reasoning](src/dwelly/agent.py) uses [typed tools](src/dwelly/tools.py). [Policy](src/dwelly/policy.py) verifies the recipient, scope, limit and evidence before [delivery](src/dwelly/delivery.py) refreshes the mailbox and records a send. [API](src/dwelly/api.py) owns remote I/O.
- [The mock](src/dwelly/mock/) implements the used subset of the supplied API. Streaming and optional decision models are unsupported. For fault testing use injection field `delivery` with `duplicate`, `omit` or `hold`. Release with a control POST to `/_mock/release` containing the mailbox `message_id`. Set `MOCK_SCENARIO=lost-receipt` to drop the first outbound response.
- This is a single-process demo. Templates cover lock repairs, cat permission, a privacy refusal and staff acknowledgements. Free-form quote conditions, revised work, unsupported repairs and unclear replies can require staff. The approval parser deliberately recognises a narrow written format. Any remote send already in progress cannot be recalled. The simulated clock is only observed through mail. The interview server, live rates and tunnel remain unverified.

## Rehearsal evidence

The first real-model run exposed a repeat handover. The agent now dispatches a staff-approved acknowledgement once after checking the revision and recipient. The second Docker run completed the repair and the interleaved staff handover with Haiku 4.5. Across both, 37 calls returned 74,582 input tokens and 4,775 output tokens. The ledger estimated $0.098457 with no pending charges. These are development results, separate from interview pricing.

### Changing the workflow

Define a new outbound action in `tools.WRITES` with its contact role and expected outcome. Keep delivery permissions and message wording in `policy.render`. Urgency examples in the triage prompt come from the patterns in `policy.py`. Test routing decisions directly with `triage.match_issue`. Use the transition methods on `Case` for holds, waits, closure and resumption. Agent SQL belongs in `Store`. Failure logs include traceback locations and omit exception values.
