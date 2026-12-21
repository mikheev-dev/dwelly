# ADR 0003 · Organise packages by responsibility

**Status** · Accepted

## Context

Tracing a reply required searching a flat set of modules. Model output schemas lived beside HTTP, routing and tool code. The cabinet created a second delivery object even though the service already owned one.

## Decision

Use the [package map](../architecture.md#package-map) as the guide for new code. Keep the two process entry points and the SQLite schema unchanged.

- The domain owns case transitions and pure policy. It has no dependency on HTTP, SQLite or model clients.
- The agent owns prompts, tool descriptions and structured model outputs. Infrastructure handles the remote API and persistence.
- Orchestration connects these pieces. Each reader owns a `TriageService` that uses the same store and API. Candidate matching remains a pure function so tests can check a proposed link without starting a service.
- Web handlers own request and form handling. The cabinet and dispatcher share the delivery instance created at startup.
- The mock has independent models as described in [ADR 0002](0002-mock-service.md).

## Consequences

The package layout adds longer imports. Existing Python callers must update flat imports such as `dwelly.policy` to `dwelly.domain.policy`. The two CLI commands and HTTP paths stay stable. Tests follow package ownership, with shared builders outside the test modules.

Moving a rule or model requires checking its consumers on both sides of the HTTP boundary. Run the [two-process scenarios](../../tests/e2e/test_lock.py) after contract changes.
