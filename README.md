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
- [ ] Automated end-to-end stories and Claude rehearsal
## Deployment
Run `docker compose up -d --build` and open http://127.0.0.1:8092/ for the cabinet. Only the mock and the cabinet publish ports to localhost. Run `docker compose restart agent` for recovery.
