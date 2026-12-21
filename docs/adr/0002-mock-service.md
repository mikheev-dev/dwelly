# ADR 0002 · Rehearse against an independent HTTP mailbox

**Status** · Accepted. Recorded retrospectively from the implementation.

## Context

The interview server is unavailable during development. A rehearsal needs to exercise real HTTP requests, webhook signatures, delayed replies, the operator form and restart recovery.

## Decision

Run `dwelly-mock` as a separate process. The agent uses its usual HTTP client. Staff and test scripts inject incoming messages through `POST /_mock/inbound` and observe sent mail through `GET /messages`. The mock owns simulated mail and time. Only the agent owns cases and decisions.

Keep mock request and response validation independent of the agent's Pydantic models. The mock can reject a malformed client request even if the agent accepts its own internal representation. The scripted mode supports repeatable tests. Optional Claude mode handles model requests only, using a separate credential and budget ledger.

## Alternatives and consequences

In-process fakes remain useful for fast tests, but bypass HTTP serialization and callback delivery. Sharing all schemas would reduce duplication and could also hide a mistaken assumption shared by both sides.

Independent schemas can drift. Compare changes against the supplied API contract and exercise them through HTTP. The [mock contracts](../../src/dwelly/mock/models.py) cover mail, directory records, callbacks and chat requests. Provider responses remain dictionaries. Passing a rehearsal does not establish full compatibility with the live service.

## Evidence

See [mock routes](../../src/dwelly/mock/server.py), [mailbox contract tests](../../tests/mock/test_mailbox.py) and [two-process rehearsals](../../tests/e2e/test_lock.py).
