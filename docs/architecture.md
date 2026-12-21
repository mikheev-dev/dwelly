# Dwelly architecture

Start at [`dwelly.service.serve`](../src/dwelly/service.py) to see how the agent is assembled. Start at [`dwelly.mock.server.application`](../src/dwelly/mock/server.py) to see the rehearsal server. [Docker Compose](../compose.yaml) runs them in separate processes.

The Python package `dwelly` has a flat set of agent modules and one subpackage, `dwelly.mock`. The sections below group responsibilities. They describe the current files.

## Follow an email

Suppose a locksmith replies with a £290 quote on a property whose owner set a £200 limit.

| Step | Open this code | What to look for |
| --- | --- | --- |
| 1. Receive | [`Listener.accept`](../src/dwelly/webhook.py) → [`Reader.sync`](../src/dwelly/mailbox.py) | A signed notification wakes the reader. Startup and polling also fetch mailbox pages, so a missing callback does not lose the quote. |
| 2. Match | [`triage.route`, `match_issue`, `apply`](../src/dwelly/triage.py) | Collect plausible cases, ask the model about the link, check the sender and thread, then save the result. The contractor and tenant can write on different threads about one repair. |
| 3. Schedule | [`Dispatcher.schedule` and `work`](../src/dwelly/dispatcher.py) | Start at most one task per case, four total and three routine. A newer revision invalidates an old proposal. |
| 4. Decide | [`CaseAgent.run`](../src/dwelly/agent.py) and [`tools.WRITES`](../src/dwelly/tools.py) | The agent can inspect history, look up the owner and propose `request_approval`. Each write definition describes its lookup role and expected outcome. |
| 5. Check and send | [`policy.render`, `quote`, `approved`](../src/dwelly/policy.py) and [`Delivery.send`](../src/dwelly/delivery.py) | Python checks recipients, wording and evidence. A £290 commitment requires written approval for the current quote. Delivery refreshes mail, records an attempt and checks the receipt. |
| 6. Wait or involve staff | [`dispatcher.stop`](../src/dwelly/dispatcher.py) and [`cabinet`](../src/dwelly/cabinet.py) | A request for approval leaves the case waiting. If a decision needs staff, the cabinet shows the evidence and submits the current hold ID and revision. |

Two classes support the whole path. [`API`](../src/dwelly/api.py) owns HTTP calls to Dwelly, including model calls. [`Store`](../src/dwelly/store.py) owns agent SQL for messages, cases, decisions, receipts and usage. [`Case`](../src/dwelly/models.py) owns the `resume`, `wait`, `pause` and `close` transitions.

## Pydantic models

| Boundary | Definitions | Purpose |
| --- | --- | --- |
| Agent mailbox | [`dwelly.models`](../src/dwelly/models.py) | `Address` and `Message` parse mailbox data. The JSON field `from` becomes `Message.sender`. |
| Agent memory | [`dwelly.models`](../src/dwelly/models.py) | `Entry` is a case history item. `Case` is the snapshot persisted in SQLite. |
| Model output during triage | [`dwelly.triage`](../src/dwelly/triage.py) | `Routing` contains a list of `Issue` objects. One email can contain several requests. |
| Model tool calls | [`dwelly.tools`](../src/dwelly/tools.py) | `Arguments` validates evidence and reason. `Action` adds the selected tool name. |
| Mock HTTP input | [`dwelly.mock.mailbox`](../src/dwelly/mock/mailbox.py) | `Address`, `Letter`, `Inbound`, `Outbound`, `Query` and `Advance` validate injection, sends, mailbox filters and clock updates. |

`Strict` and `Payload` are the agent and mock base models that reject extra fields. `Match` and `Write` are dataclasses. `Record` is an alias for `dict[str, Any]`. In particular, mock message responses, contacts, webhook bodies and chat envelopes use dictionaries. The mock has no separate response-model module.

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

- **Add a tool.** Describe the role and outcome in [`tools.WRITES`](../src/dwelly/tools.py). Implement its permission checks and outbound wording in [`policy.render`](../src/dwelly/policy.py).
- **Change a deadline or urgency trigger.** Edit the rule in [`policy.py`](../src/dwelly/policy.py). The triage prompt uses examples from the same rules. See [policy tests](../tests/test_policy.py).
- **Change case matching.** Exercise [`match_issue`](../src/dwelly/triage.py) without a database in [triage tests](../tests/test_triage.py).
- **Trace a failure.** [`failure_location`](../src/dwelly/diagnostics.py) records traceback locations and omits exception values.

## Architecture decisions

- [ADR 0001 · Run the case agent and cabinet in one process](adr/0001-agent-runtime.md)
- [ADR 0002 · Rehearse against an independent HTTP mailbox](adr/0002-mock-service.md)
