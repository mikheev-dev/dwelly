# Architecture

One Python process, the **agent** (`dwelly`, `src/dwelly/service.py:Service.run`), runs four loops side by side over one
Postgres database. The **cabinet** (the operator's web page) is a second process that only talks to Postgres. Everything the
agent does in the outside world is an email through the mailbox API; every model call goes through the server's
OpenAI-compatible model proxy (`<BASE_URL>/v1`).

How to start it: [start.md](start.md). How the case agent decides: [case-agent.md](case-agent.md).

## Words used here

| Word | Meaning |
|---|---|
| **mailbox API** | The interview server (or the local mock): `GET/POST /messages`, `GET /contacts`, `POST /subscriptions`. |
| **model proxy** | The server's `POST /v1/chat/completions`. Same key as the mail API. The mock forwards it to Anthropic. |
| **case** | One issue the agency handles (row in `cases`). It groups emails from any number of threads (`case_messages`). |
| **event** | One row in `events`: something that happened in a case (email linked, quote recorded, email sent, operator decision...). `seq` is a global, always increasing number. |
| **run-event** | An event that means "the agent must look at this case again": kinds `email`, `operator_decision`, `no_reply` (and `decision`). `src/dwelly/store/store.py:RUN_EVENT_KINDS`. |
| **`handled_upto`** | Per case: the newest run-event a finished run has seen. A case **needs a run** when it has a run-event with a higher `seq` (D3). |
| **claim** | `cases.claimed_by = <run id>`: "a run is working on this case", so nobody else starts one. Released at the end of every run; all are cleared at start. |
| **slot** | One concurrent case run. There are 4; 1 is kept for urgent and emergency cases (`DispatcherTiming`). |
| **triage** | The first look at each incoming email: case, urgency, topic, suspicious or not (`src/dwelly/triage/`). |
| **sim time** | Simulated time of the server, read from email dates. The agent's "now" is the newest email date (`Store.sim_now`). |
| **operator** | The person in the cabinet. |

## System

```mermaid
flowchart LR
  subgraph server["Interview server (or the mock)"]
    MAIL["Mailbox API<br/>/messages, /contacts, /subscriptions"]
    PROXY["Model proxy<br/>/v1/chat/completions"]
  end

  subgraph agent["Agent process: dwelly (service.py)"]
    HOOK["WebhookReceiver<br/>POST /webhooks/mail, port 8091<br/>(mail/webhook.py)"]
    SYNC["MailPoller<br/>poll every 2 s<br/>(mail/poller.py)"]
    TRI["Triage worker<br/>4 emails at once<br/>(triage/worker.py)"]
    DISP["Dispatcher, every 1 s<br/>1. emergency acknowledgements<br/>2. no_reply events<br/>3. claims, 4 slots<br/>(agent/dispatcher.py)"]
    RUN["CaseAgent runs<br/>(agent/loop.py)<br/>Toolbox + Guards + Outbox"]
    JUDGE["ContractorJudge<br/>(agent/judge.py)"]
  end

  DB[("Postgres<br/>messages, cases, case_parties,<br/>case_messages, events,<br/>model_calls, kv")]
  CAB["Cabinet (Streamlit, port 8092)<br/>reads cases, writes decisions<br/>(cabinet/)"]
  OP(["Operator"])

  MAIL -- "webhook message.received<br/>(only wakes the poll)" --> HOOK
  HOOK -- "poll_now()" --> SYNC
  SYNC -- "GET /messages?cursor" --> MAIL
  SYNC -- "insert once by id" --> DB
  TRI -- "untriaged inbound mail" --> DB
  TRI -- "GET /contacts" --> MAIL
  TRI -- "TRIAGE_MODEL (Haiku)" --> PROXY
  DISP -- "claim / finish" --> DB
  DISP -- "start" --> RUN
  DISP -- "fixed emergency email<br/>(no model)" --> MAIL
  RUN -- "CASE_MODEL (Sonnet)" --> PROXY
  RUN -- "POST /messages, GET /contacts" --> MAIL
  RUN --> JUDGE
  JUDGE -- "JUDGE_MODEL (Haiku)" --> PROXY
  RUN -- "events, status, sends" --> DB
  CAB <--> DB
  OP <--> CAB
```

| Part | What it does | Model |
|---|---|---|
| `MailPoller` (`mail/poller.py`) | Polls `GET /messages` from a saved cursor every 2 s; stores new mail in `messages` once (by id) together with the new cursor, in one transaction. `poll_now()` cuts the pause short. | none |
| `WebhookReceiver` (`mail/webhook.py`) | At start registers `WEBHOOK_URL` (or reuses the existing registration with the same URL). Retries a failed registration with backoff. Checks the HMAC signature of each event and only calls `MailPoller.poll_now()`. A missing, doubled or late webhook changes nothing: polling is the truth (D2). | none |
| `Triage` (`triage/worker.py`, `classifier.py`, `decider.py`) | For each untriaged inbound email: contact lookup, one model call, then pure rules (`Decider`) decide link / new case / to a person. Applies it with `Store.apply_triage` in one transaction. Emails of one sender in order; 4 senders in parallel. | `TRIAGE_MODEL`, default `anthropic/claude-haiku-5.5` |
| `Dispatcher` (`agent/dispatcher.py`) | Every second: `EmergencyAcks.start_due` (fixed email to each emergency reporter), `write_no_reply_events` (silence), `claim_and_start_runs` (cases that need a run, most urgent first). | none |
| `CaseAgent` (`agent/loop.py`) | One run of one case: a bounded tool loop (at most 8 model calls). Tools in `agent/toolbox.py`, hard checks in `agent/guards.py` and `agent/spend.py`, sending in `agent/outbox.py`. | `CASE_MODEL`, default `anthropic/claude-sonnet-5.5` |
| `ContractorJudge` (`agent/judge.py`) | Reads an ordinary email to a contractor who is not yet authorised: is it secretly a go-ahead? | `JUDGE_MODEL`, default `anthropic/claude-haiku-5.5` |
| `StaffDecisions` (`agent/staff.py`) | Operator "send this text" and "close": done by code, no model. | none |
| Cabinet (`cabinet/app.py`, `queries.py`, `view.py`) | Streamlit page; reads Postgres, writes `operator_decision` events and status changes. Never calls the mail API or a model. | none |
| Mock (`mock/`, rehearsal only) | Mailbox API + model proxy (forwards to Anthropic) + personas. | personas: Haiku |

Every model call is stored in full in `model_calls` (request, response, tokens, latency, the server's `X-Sim-Call-Id`, case
and run id), so any decision can be traced from email to prompt (`Store.record_model_call`). Every log line carries
`[case=… msg=… run=… call=…]` (`core/log.py`).

## One email, end to end

Aisha writes "my front door won't lock" (sim 09:02).

```mermaid
sequenceDiagram
  autonumber
  participant S as Mailbox API
  participant W as WebhookReceiver
  participant Y as MailPoller
  participant DB as Postgres
  participant T as Triage
  participant M as Model proxy
  participant D as Dispatcher
  participant A as CaseAgent run

  S->>W: POST /webhooks/mail (message.received, signed)
  W->>Y: poll_now()  [answers 200 at once]
  Y->>S: GET /messages?cursor=...
  Y->>DB: insert_messages (new mail + cursor, one transaction)
  T->>DB: untriaged_inbound
  T->>S: GET /contacts?email=aisha... (role tenant, property)
  T->>DB: open_cases_for_triage (summaries + hints)
  T->>M: TRIAGE_MODEL: TriagePrompt -> TriageOutput
  T->>T: Decider: new case, urgent, maintenance
  T->>DB: apply_triage: new case 1, party, "email" event, deadline 13:02
  D->>DB: claim_case (needs a run, urgent first)
  D->>A: run(case 1)
  A->>DB: reconcile_sends, load_run_snapshot
  A->>S: GET /contacts (3 roles) -> Known facts
  A->>M: CASE_MODEL: CasePrompt + tools
  M-->>A: send_email(to Aisha: "does the latch hold? when can a locksmith come?")
  A->>A: gate (news? taken? triage pending?) + Guards
  A->>DB: send_started
  A->>S: POST /messages
  A->>DB: sent + linked + deadline recomputed (nobody waiting)
  A->>M: CASE_MODEL: next step
  M-->>A: wait_for(aisha, "details and access")
  A->>DB: end_run: status waiting, waiting_party, wait event
  D->>DB: finish_case: handled_upto = seen run-events, claim cleared
```

Her answer (09:17) repeats steps 1–14: triage links it to case #1 (hint "sender is a party"), the `email` event is a new
run-event, the case is claimed again and the next run reads the whole case.

## Case states and who moves them

```mermaid
stateDiagram-v2
  [*] --> open: triage opens a case
  open --> waiting: agent wait_for / after operator send_text
  waiting --> open: triage links a new email
  waiting --> waiting: no_reply event (still runnable)
  open --> needs_operator: triage (emergency, hand-over topic, suspicious, low confidence, could not classify) / agent hand_over / code stop
  waiting --> needs_operator: agent hand_over / code stop
  needs_operator --> open: operator decision in the cabinet
  open --> manual: operator Take over
  waiting --> manual: operator Take over
  needs_operator --> manual: operator Take over
  manual --> open: operator Return to agent
  manual --> closed: operator Close
  open --> closed: agent close / operator close decision
  waiting --> closed: agent close / operator close decision
  closed --> open: triage links a new email
```

| Status | Meaning | Does the dispatcher run it? | Moved by (file:function) |
|---|---|---|---|
| `open` | The agent's, it has work. | yes, when it needs a run | Created by `Store.apply_action`; reopened by `Store.raise_urgency_and_reopen` (from `waiting` or `closed`); from `needs_operator` by `CabinetQueries.decide`; from `manual` by `CabinetQueries.return_to_agent`. |
| `waiting` | The agent waits for a named person. | yes, on a new run-event (email, decision, `no_reply`) | `Toolbox.wait_for` → `Store.end_run`; `StaffDecisions.carry_out_decisions` after a staff text. |
| `needs_operator` | The agent stopped; a person must decide. New mail is still linked but starts no run. | no | Triage: `Store.hand_to_operator`. Agent or code: `Store.hand_over` (tool `hand_over`, send budget used up, 8 calls without an end, 3 failed runs, send outcome unknown, staff text not sendable). |
| `manual` | The operator took the case. Mail is still linked; the agent never touches it; its terminal tools change nothing (`end_run` skips `manual`). | no | `CabinetQueries.take_over`. |
| `closed` | Nobody waits on the agency. A new email reopens it (if the case changed in the last real day, `open_cases_for_triage`). | no | `Toolbox.close`, `StaffDecisions.close`, `CabinetQueries.close_manual`. |

Urgency only goes up (`policy.more_urgent`): an emergency email on an urgent case makes the case an emergency.

## Where each agency rule lives

Rule from the brief (`task.md`) → where code decides it → the test that pins it.

| Rule | Code (file:function) | Test (file:function) |
|---|---|---|
| Three urgency levels and their meaning (told to the models) | `policy.py:Urgency`, `policy.py:rules_text` | `tests/unit/test_policy.py:test_rules_text_contains_every_rule`; triage eval (`scripts/eval_triage.py`) |
| Urgency is judged by triage, "if unsure between emergency and urgent, emergency" | `triage/prompt.py:TriagePrompt.INSTRUCTIONS` | triage eval |
| Emergency → straight to a person | `triage/decider.py:Decider.operator_reasons` → `store.py:Store.hand_to_operator` | `tests/unit/triage/test_triage_decision.py:test_emergency_goes_to_the_operator`; `tests/component/triage/test_triage_run.py:test_an_emergency_is_applied_and_waits_for_the_operator` |
| Emergency acknowledgement to the reporter (product decision) | `policy.py:emergency_ack_text`, `agent/acks.py:EmergencyAcks.send_ack` | `tests/unit/test_policy.py:test_the_emergency_acknowledgement_is_a_fixed_text_with_safety_advice`; `tests/component/agent/test_dispatcher.py:test_an_emergency_gets_one_fixed_acknowledgement_in_the_reporters_thread` |
| Urgent: reply within 4 h; routine: 24 h (sim time) | `policy.py:REPLY_HOURS`, `policy.py:case_deadline` (oldest unanswered email per person, D15), stored by `store.py:Store.write_deadline` | `tests/unit/test_policy.py:test_reply_hours_per_urgency`, `test_case_deadline_uses_the_oldest_unanswered_mail_of_the_case`, `test_a_reply_resets_only_that_partys_clock` |
| Urgent cases first | `store.py:Store.claim_case` (order: urgency, deadline, id); `agent/dispatcher.py:DispatcherTiming.reserved` (1 of 4 slots never routine) | `tests/db/store/test_store.py:test_claims_are_ordered_by_urgency_then_deadline` |
| Legal, complaints about the agency, payment disputes → a person | `policy.py:HANDOVER_TOPICS`, `triage/decider.py:Decider.operator_reasons` | `tests/unit/test_policy.py:test_handover_topics_are_legal_complaint_and_payment`; `tests/unit/triage/test_triage_decision.py:test_hand_over_topics_go_to_the_operator` |
| Repair above the property's limit only with the landlord's written approval | `policy.py:spend_needs_approval`, `approval_covers`; `agent/spend.py:authorisation_for`; `agent/toolbox.py:Toolbox.authorise_work` | `tests/unit/agent/test_spend.py:test_a_quote_over_the_limit_needs_a_covering_approval_newer_than_the_quote`, `test_over_the_limit_without_an_approval_is_refused`, `test_an_approval_does_not_cover_a_revised_quote` |
| An approval counts only from the landlord's own verified address | `agent/guards.py:Guards.check_approval` | `tests/unit/agent/test_guards.py:test_an_approval_from_the_landlords_name_at_another_address_is_refused`, `test_a_staff_note_inside_an_email_is_not_a_decision` |
| An operator "approve" counts as the landlord's approval (product decision) | `agent/spend.py:effective_approvals` | `tests/unit/agent/test_spend.py:test_operator_approval_counts_as_an_approval_of_the_current_quote` |
| A go-ahead to a contractor only through `authorise_work`; a disguised one by email is refused | `agent/toolbox.py:Toolbox.judge_refusal`, `agent/judge.py:ContractorJudge` | `tests/component/agent/test_toolbox.py:test_the_judge_refuses_a_go_ahead_by_send_email_before_authorisation`, `test_a_failing_judge_lets_the_email_through_and_logs` |
| Personal data only to its owner or a party of their case; nothing to an unverified address | `agent/guards.py:Guards.check_private_data` | `tests/unit/agent/test_guards.py:test_to_an_unverified_sender_no_personal_data_at_all`, `test_data_of_a_party_goes_to_another_party_but_not_to_an_outsider` |
| Write only to case parties or looked-up contacts | `agent/guards.py:Guards.check_recipient` | `tests/unit/agent/test_guards.py:test_an_unknown_recipient_is_refused_with_the_way_out` |
| Suspicious mail (instructions to the AI, data fishing, bank changes, impersonation) → a person | `triage/models.py:TriageOutput.suspicious`, `triage/prompt.py:claimed_contacts`, `triage/decider.py:Decider.suspicion` | `tests/unit/triage/test_triage_decision.py:test_a_signature_naming_a_contact_from_another_address_is_suspicious_in_code`; triage eval `inj_*` cases |
| Bank or payment detail change → never acted on | Prompt only: `policy.py:agent_rules_text` (+ triage flags it suspicious). No code guard since phase 5e. | agent eval `bank_detail_change`; triage eval `inj_bank_change` |
| When unsure, hand over | `policy.py:rules_text` ("not sure"); low confidence in `triage/decider.py:Decider.issue_action` | `tests/unit/triage/test_triage_decision.py:test_low_confidence_goes_to_the_operator_with_candidates` |
| At most 3 emails per run | `policy.py:MAX_SENDS_PER_RUN`, `agent/guards.py:Guards.check_send_budget`, `agent/loop.py:CaseAgent.gate` | `tests/unit/agent/test_guards.py:test_the_fourth_send_in_a_run_is_refused` |
| Chase a silent person (emergency 1 h, urgent 4 h, routine 12 h) | `policy.py:CHASE_AFTER`, `store.py:Store.write_due_no_reply_events` | `tests/db/store/test_store_dispatch.py:test_no_reply_is_written_once_per_chase_interval`; `tests/unit/test_policy.py:test_chase_after_is_shorter_for_more_urgent_cases` |

Changing a rule live: change its test first, then the code; `uv run python -m pytest -q`; restart the agent
(`docker compose -f compose.live.yaml up -d --force-recreate agent`). The prompts follow, as `policy.rules_text()` is built
from the `policy.py` constants; open cases keep their stored deadline until the next email recomputes it.

## Restart and failure behaviour

Everything that matters is in Postgres, so the agent can be stopped and started at any moment.

| What | Where it survives | On start / on failure |
|---|---|---|
| Mail | `messages` (as the API returned it) | Inserted by id, `ON CONFLICT DO NOTHING`: a repeat never duplicates. |
| Mail cursor | `kv` (`cursor`), saved in the same transaction as the mail | Sync continues where it stopped. Server forgets the cursor (422) → start again from the beginning (`decide_failure` → `resync`); inserts are idempotent. |
| Triage queue | `messages.triaged_at IS NULL` | Untriaged mail is triaged after the restart. One email failing 3 times → operator case "Could not classify" (`Triage.count_failure`). |
| Work queue | run-events above `handled_upto` | Nothing to rebuild. `Store.release_all_claims` at start frees claims of the dead process. |
| A run cut off mid-way | its events | `handled_upto` was not moved, so the case is run again from the start and sees everything. |
| An email sent just before a crash | `send_started` event without `sent` | `Store.reconcile_sends` (start of every run and every acknowledgement) looks for the stored outbound copy (same recipient, thread, text): found → `sent`; not found after a later poll → `send_failed`; two copies → hand over "send outcome unknown". No idempotency key exists in the API, so this is how a duplicate is avoided (D20). |
| Webhook registration | on the server | Same `WEBHOOK_URL` → reused with its secret (GET `/subscriptions`), no new ping. New URL → registered again (the server keeps one per mailbox and issues a new secret). |
| A run raises | `cases.run_failures`, `retry_after` | Backoff 10 s, then 60 s; the third failure in a row → hand over "agent failed" (`Dispatcher.after_failure`). Other cases are not affected. |
| Model returns unusable output | the call is stored with its error | The model is told and tries again inside the run (`CaseAgent.ask_model`, `BAD_CALL`). |
| Model API error (429, 5xx) | not retried by the client (`max_retries=0`) | Triage: counted per email (3 → operator). Case run: counts as a failed run (above). Judge: the email goes out, logged (the state check of `authorise_work` is the rule). |
| Mail API rejects the key (401/403) | | Polling stops for good, logged as an error (`MailPoller.handle_api_error`). Triage, dispatcher and cabinet keep running. Fix the key and re-create the agent. |
| Mail API 5xx / timeout | | Poll retried with backoff 2, 4, 8 … 30 s. A send that timed out is "unknown" and is reconciled (above). |
| Database briefly away | | Sync, triage and dispatcher log and retry; nothing is counted against an email or a case. |
| Webhook delivery fails | | Nothing lost: the 2 s poll fetches the mail anyway. |

## Concurrency

| Concern | How it is handled |
|---|---|
| Several emails at once | Triage runs 4 senders in parallel (`triage/worker.py:PARALLEL`); emails of one sender in order, so two quick emails do not make two cases. |
| Several cases at once | 4 case runs at once (`DispatcherTiming.slots`), one per case (the claim). The 4th slot only takes urgent or emergency cases (`reserved`), so a flood of routine work cannot block an urgent case. |
| Emergencies vs. load | Triage never waits for case slots, and emergency acknowledgements are background tasks of the dispatcher with their own 30 s limit, so the email → person path does not depend on how busy the agent is (D10). |
| Two things changing one case | A claim is a mark (`claimed_by`), not a long lock. The run snapshot is read under `SELECT … FOR UPDATE`; cabinet decisions lock the same row (`CabinetQueries.lock_case`); triage locks cases in id order (`apply_triage`) to avoid deadlocks. |
| New mail during a run | The run checks for news before each model call (`catch_up`) and again before every send or terminal tool (`gate`). If anything arrived, the action is refused ("re-plan") and the news is added to the conversation (D11). |
| A party's email not yet triaged | A send waits up to 5 s for triage; still pending → refused (`TRIAGE_PENDING`). |
| Several agent processes | Not supported: one process owns all runs (`release_all_claims` at start). More workers would need an advisory lock or a queue; only the claim calls change. |
| Dispatcher wake-up | No signal between components: the dispatcher polls the database every second. |
