# Dwelly architecture

Start at [`dwelly.service.serve`](../src/dwelly/service.py) to see how the agent is assembled. Start at [`dwelly.mock.server.application`](../src/dwelly/mock/server.py) to see the rehearsal server. [Docker Compose](../compose.yaml) runs them in separate processes.

## Package map

| Package | Owns | Start here |
| --- | --- | --- |
| `domain/` | Case history, lifecycle, deadlines and rules for sending mail | [Case](../src/dwelly/domain/models.py) and [policy](../src/dwelly/domain/policy.py) |
| `agent/` | Model prompts, structured outputs, reasoning and available tools | [CaseAgent](../src/dwelly/agent/agent.py), [prompts](../src/dwelly/agent/prompts.py) and [tools](../src/dwelly/agent/tools.py) |
| `orchestration/` | Incoming mail, case matching, concurrent work and safe delivery | [Reader](../src/dwelly/orchestration/mailbox.py) and [Dispatcher](../src/dwelly/orchestration/dispatcher.py) |
| `infrastructure/` | Remote Dwelly requests, mailbox parsing and SQLite transactions | [API](../src/dwelly/infrastructure/api.py) and [Store](../src/dwelly/infrastructure/store.py) |
| `web/` | Callback verification and the private operator UI | [Listener](../src/dwelly/web/webhook.py) and [OperatorCabinet](../src/dwelly/web/cabinet.py) |
| `mock/` | An independent Dwelly server with its own mailbox, schemas and model provider | [HTTP routes](../src/dwelly/mock/server.py) and [models](../src/dwelly/mock/models.py) |

The [tests](../tests/) mirror these packages. Shared inputs live in [agent samples](../tests/samples.py) and [mock samples](../tests/mock/samples.py). Cross-package examples live in [scenarios](../tests/test_scenarios.py) and [rehearsal tests](../tests/test_rehearsal.py).

## Follow an email

Suppose a locksmith replies with a £290 quote on a property whose owner set a £200 limit.

| Step | Open this code | What to look for |
| --- | --- | --- |
| 1. Receive | [`Listener.accept`](../src/dwelly/web/webhook.py) → [`Reader.sync`](../src/dwelly/orchestration/mailbox.py) | A signed notification wakes the reader. Startup and polling also fetch mailbox pages, so a missing callback does not lose the quote. |
| 2. Match | [`TriageService.route`, `match_issue`, `TriageService.apply`](../src/dwelly/orchestration/triage.py) | Collect plausible cases, ask the model about the link, check the sender and thread, then save the result. The contractor and tenant can write on different threads about one repair. |
| 3. Schedule | [`Dispatcher.schedule` and `work`](../src/dwelly/orchestration/dispatcher.py) | Start at most one task per case, four total and three routine. A newer revision invalidates an old proposal. |
| 4. Decide | [`CaseAgent.run`](../src/dwelly/agent/agent.py) and [`tools.WRITES`](../src/dwelly/agent/tools.py) | The agent can inspect history, look up the owner and propose `request_approval`. Each write definition describes its lookup role and expected outcome. |
| 5. Check and send | [`policy.render`, `quote`, `approved`](../src/dwelly/domain/policy.py) and [`Delivery.send`](../src/dwelly/orchestration/delivery.py) | Python checks recipients, wording and evidence. A £290 commitment requires written approval for the current quote. Delivery refreshes mail, records an attempt and checks the receipt. |
| 6. Wait or involve staff | [`dispatcher.stop`](../src/dwelly/orchestration/dispatcher.py) and [`OperatorCabinet.decide`](../src/dwelly/web/cabinet.py) | A request for approval leaves the case waiting. If a decision needs staff, the cabinet shows the evidence and submits the current hold ID and revision. |

[`API`](../src/dwelly/infrastructure/api.py) owns HTTP calls to Dwelly, including model calls. [`Store`](../src/dwelly/infrastructure/store.py) owns agent SQL for messages, cases, decisions, receipts and usage. [`Case`](../src/dwelly/domain/models.py) owns the `resume`, `wait`, `pause` and `close` transitions.

## Pydantic models

| Boundary | Definitions | Purpose |
| --- | --- | --- |
| Agent mailbox | [infrastructure/schemas.py](../src/dwelly/infrastructure/schemas.py) | `Address` and `Message` parse the Dwelly response. The JSON field `from` becomes `Message.sender`. |
| Agent memory | [domain/models.py](../src/dwelly/domain/models.py) | Each `Entry` belongs to a `Case` snapshot persisted in SQLite. |
| Model output | [agent/schemas.py](../src/dwelly/agent/schemas.py) | `Routing` contains one or more proposed `Issue` records. `Arguments` validates evidence and reason. `Action` adds the selected tool name. |
| Mock mail | [mock/models.py](../src/dwelly/mock/models.py) | `Inbound`, `Outbound`, `Query` and `Advance` describe inputs. `Message`, `Headers` and `MessageList` describe mail and pages. |
| Mock directory and events | [mock/models.py](../src/dwelly/mock/models.py) | `Contact`, `Property` and `ApprovalLimit` validate the directory on startup. `Subscribe`, `Subscription` and `WebhookPayload` cover callback registration and events. |
| Mock chat | [mock/models.py](../src/dwelly/mock/models.py) | `ChatCompletionRequest` checks the model and messages while allowing provider options. Completion responses and usage remain dictionaries. |

The two `Message` types are deliberately independent. [ADR 0002](adr/0002-mock-service.md) explains why. The mock serializes its records at the HTTP boundary. The agent parses the resulting JSON with its own schemas. [Contract tests](../tests/mock/test_models.py) check aliases, required null fields and nested validation.

## Mock service

| Where | Responsibility |
| --- | --- |
| [`mock.__init__.main`](../src/dwelly/mock/__init__.py) and [`server.application`](../src/dwelly/mock/server.py) | Read settings, authenticate callers and connect routes to the objects below. |
| [`Mailbox`](../src/dwelly/mock/mailbox.py) | Own simulated time, the contact directory, message IDs, threading and pagination. |
| [`Hooks`](../src/dwelly/mock/webhooks.py) | Register the callback, sign notifications and simulate missing, repeated or delayed deliveries. |
| [`Chat`](../src/dwelly/mock/chat.py) and [`transport`](../src/dwelly/mock/transport.py) | Choose scripted model responses or forward an explicitly enabled model call to Claude. The transport also posts callbacks. |
| [`Budget`](../src/dwelly/mock/budget.py) | Reserve spending before Claude calls and settle usage in a separate SQLite ledger. |
| [`Driver`](../tests/e2e/driver.py) | Play the correspondents and operator via HTTP. This test client runs outside both services. |

## Changing the workflow

- **Add a tool.** Describe the role and outcome in [`tools.WRITES`](../src/dwelly/agent/tools.py). Implement its permission checks and outbound wording in [`policy.render`](../src/dwelly/domain/policy.py).
- **Change a deadline or urgency trigger.** Edit the rule in [`policy.py`](../src/dwelly/domain/policy.py). The triage prompt uses examples from the same rules. See [policy tests](../tests/domain/test_policy.py).
- **Change case matching.** Exercise [`match_issue`](../src/dwelly/orchestration/triage.py) without a database in [triage tests](../tests/orchestration/test_triage.py).
- **Trace a failure.** [`failure_location`](../src/dwelly/diagnostics.py) records traceback locations and omits exception values.

## Architecture decisions

- [ADR 0001 · Run the case agent and cabinet in one process](adr/0001-agent-runtime.md)
- [ADR 0002 · Rehearse against an independent HTTP mailbox](adr/0002-mock-service.md)
- [ADR 0003 · Organise packages by responsibility](adr/0003-package-boundaries.md)
