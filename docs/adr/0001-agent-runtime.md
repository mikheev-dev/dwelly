# ADR 0001 · Run the case agent and cabinet in one process

**Status** · Accepted. Recorded retrospectively from the implementation.

## Context

Several people can email the agency at once. A follow-up can invalidate a proposal while the model is working. An operator must be able to inspect a case, make a decision and resume it after a restart.

## Decision

Run the webhook listener, mailbox reader, dispatcher and private cabinet on one asyncio event loop. Keep case state and pending work in SQLite. Use a single dispatcher to schedule cases and check revisions. Use the model for issue classification and tool selection. Python owns wake-ups, policy checks and delivery.

The runtime uses classes for components that hold state or dependencies. For example, `Reader` owns the sync lock and `Dispatcher` tracks active tasks. Matching and spending rules are functions that can be tested with plain inputs.

## Alternatives and consequences

A queue and separate workers would allow independent scaling. They would also require coordinating claims and revisions across processes. At the expected interview workload, one process keeps startup simple and allows the cabinet to read the same state as the agent.

Only one agent instance should own a mailbox database. A slow classification can delay the pre-send refresh. A send that has already reached the remote service cannot be recalled. Persisting attempts lets the agent reconcile a lost receipt before it considers further sends.

Revisit this decision if measured latency or availability requirements justify multiple agent instances.

## Evidence

See [startup](../../src/dwelly/service.py), [dispatcher tests](../../tests/orchestration/test_dispatcher.py) and [receipt recovery tests](../../tests/orchestration/test_delivery.py).
