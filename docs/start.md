# How to start Dwelly

All commands run from the project root. How it works inside: [architecture.md](architecture.md).

## A. Rehearsal on the mock (the morning)

1. `.env` needs one line, `ANTHROPIC_API_KEY=...` (the mock uses it for the agent's and the personas' model calls).
2. Wipe the old state (the mock forgets its mail on every start, the database would not):
   `docker compose down --remove-orphans && rm -rf .state/pg`
3. Build and start db, mock, agent and cabinet:
   `MOCK_SCENARIO_MODE=morning docker compose up -d --build`
4. Open the cabinet: <http://127.0.0.1:8092> (pages: Cases, Live, Usage).
5. Watch the agent: `docker compose logs -f agent`
6. When the morning has played out (about 10 real minutes, sim time past 11:00), check the run:
   `uv run dwelly-check-run --database-url postgresql://dwelly:dwelly@127.0.0.1:5432/dwelly`
7. Stop: `docker compose down`

## B. Interview

1. `.env`:
   ```sh
   BASE_URL=<from the interviewer>
   API_KEY=<from the interviewer>
   WEBHOOK_URL=<tunnel 1 address>/webhooks/mail
   ```
2. Wipe the rehearsal state (both compose files share `.state/pg`):
   `docker compose down --remove-orphans && rm -rf .state/pg`
3. Two tunnels, each in its own terminal, left open:
   ```sh
   # terminal 1: webhooks → agent
   docker run --rm -it cloudflare/cloudflared:latest tunnel --url http://host.docker.internal:8091
   # terminal 2: cabinet → the interviewer
   docker run --rm -it cloudflare/cloudflared:latest tunnel --url http://host.docker.internal:8092
   ```
   Each prints `https://<words>.trycloudflare.com`. Tunnel 1's address goes into `WEBHOOK_URL` (step 1);
   tunnel 2's address goes to the interviewer (the cabinet has no login). Never restart a tunnel: its address changes.
4. Start db, agent and cabinet: `docker compose -f compose.live.yaml up -d --build`
5. Check the server, the models and the webhook (all lines PASS):
   `docker compose -f compose.live.yaml exec agent dwelly check`
6. Watch the agent: `docker compose -f compose.live.yaml logs -f agent`. Good looks like:
   ```text
   --:-- ·  info           webhook: ping delivered (http 200) to https://….trycloudflare.com/webhooks/mail
   09:02 📩 mail in        Aisha Rahman: "Front door won't lock"
   09:02 🏷 triage    #1   new case "Front door lock broken" · urgent · due 13:02
   09:03 ✉️  sent      #1   → Keyline Locksmiths "Quote request: front door…"
   ```
7. After a code change or an `.env` change, restart only the agent (state is in Postgres, nothing is lost):
   `docker compose -f compose.live.yaml up -d --force-recreate agent`
8. Stop: `docker compose -f compose.live.yaml down`, then Ctrl-C in both tunnel terminals.

## If it breaks

| Symptom | Do |
|---|---|
| `dwelly check`: `messages` FAIL 401, or log `mailbox rejected the API key` | Fix `API_KEY` in `.env`, then step B7. |
| `models` FAIL: `not offered: CASE_MODEL=...` | Set an allowed id (`CASE_MODEL=...`) in `.env`, then step B7. |
| `webhook route` FAIL, or log `ping not delivered` | Tunnel 1 down or `WEBHOOK_URL` wrong: start tunnel 1 again, new address into `WEBHOOK_URL`, step B7. Polling keeps working meanwhile. |
| Agent container restarts in a loop | `docker compose -f compose.live.yaml logs agent`: the error names the bad variable. |
| Cabinet: "The database is not ready yet" | Wait a few seconds for the agent to create the tables. |
