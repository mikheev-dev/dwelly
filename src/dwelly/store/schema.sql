-- Applied by `Store.open()` at every start: every statement must be idempotent.
-- Later changes are `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` lines at the end.

-- Mail exactly as the API returned it (`body`); a few columns are lifted out for queries.
CREATE TABLE IF NOT EXISTS messages (
    id          text PRIMARY KEY,
    thread_id   text NOT NULL,
    direction   text NOT NULL CHECK (direction IN ('inbound', 'outbound')),
    date        timestamptz NOT NULL,
    body        jsonb NOT NULL,
    inserted_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS messages_thread_idx ON messages (thread_id);
CREATE INDEX IF NOT EXISTS messages_date_idx ON messages (date);

-- A case: one issue being handled for the agency (a repair, a rent question, ...), possibly
-- spanning several threads. Mail is linked to it through `case_messages`.
-- status: open/waiting are the agent's; needs_operator (agent stopped), manual (operator took
--   it) and closed are not run.
-- handled_upto: highest `events.seq` a finished run has seen; an email/decision event above it
--   means the case needs a run.
-- summary: for navigation only; the agent re-reads the emails themselves.
CREATE TABLE IF NOT EXISTS cases (
    id           bigserial PRIMARY KEY,
    title        text NOT NULL,
    status       text NOT NULL DEFAULT 'open'
                 CHECK (status IN ('open', 'waiting', 'needs_operator', 'manual', 'closed')),
    urgency      text NOT NULL DEFAULT 'routine'
                 CHECK (urgency IN ('emergency', 'urgent', 'routine')),
    deadline     timestamptz,
    waiting_for  text,
    summary      text NOT NULL DEFAULT '',
    property_id  text,
    handled_upto bigint NOT NULL DEFAULT 0,
    -- the run id working on the case, NULL when free; set and cleared by Store.claim_case,
    -- finish_case, release_claim and release_all_claims (no timestamp: a restart frees all)
    claimed_by   text,
    updated_at   timestamptz NOT NULL DEFAULT now()
);

-- People involved in a case (tenant, landlord, contractor); `role` and `name` may be unknown.
CREATE TABLE IF NOT EXISTS case_parties (
    case_id bigint NOT NULL REFERENCES cases (id) ON DELETE CASCADE,
    email   text NOT NULL,
    role    text,
    name    text,
    PRIMARY KEY (case_id, email)
);

-- Links a message to a case (many-to-many: one email can concern several cases).
-- `excerpt` is the part of the email that matters to this case.
CREATE TABLE IF NOT EXISTS case_messages (
    case_id    bigint NOT NULL REFERENCES cases (id) ON DELETE CASCADE,
    message_id text NOT NULL REFERENCES messages (id),
    excerpt    text NOT NULL DEFAULT '',
    PRIMARY KEY (case_id, message_id)
);

-- A case's history, one row per happening (linked email, operator decision, quote, ...).
-- `seq` is global and increasing, so it orders events across cases; events of kind 'email' and
-- 'decision' (and the cabinet's 'operator_decision' and the dispatcher's 'no_reply') make a case need a run (see `handled_upto`). `data` holds kind-specific details,
-- `sim_time` is the mock's simulated time when known.
CREATE TABLE IF NOT EXISTS events (
    seq      bigserial PRIMARY KEY,
    case_id  bigint NOT NULL REFERENCES cases (id) ON DELETE CASCADE,
    kind     text NOT NULL,
    text     text NOT NULL DEFAULT '',
    data     jsonb NOT NULL DEFAULT '{}',
    sim_time timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS events_case_idx ON events (case_id, seq);

-- Every language-model call, stored in full for debugging. `call_id` is the model server's
-- `X-Sim-Call-Id`; `case_id` is NULL for calls not tied to a case (and after the case is deleted);
-- `error` is set when the call's output could not be used.
CREATE TABLE IF NOT EXISTS model_calls (
    id                bigserial PRIMARY KEY,
    call_id           text NOT NULL,
    purpose           text NOT NULL,
    model             text NOT NULL,
    case_id           bigint REFERENCES cases (id) ON DELETE SET NULL,
    request           jsonb NOT NULL,
    response          jsonb NOT NULL,
    prompt_tokens     integer NOT NULL,
    completion_tokens integer NOT NULL,
    latency_ms        integer NOT NULL,
    error             text,
    created_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS model_calls_case_idx ON model_calls (case_id);

-- Small facts as key/value text; today only the mail cursor (`Store.cursor`).
CREATE TABLE IF NOT EXISTS kv (
    key   text PRIMARY KEY,
    value text NOT NULL
);

-- Phase 4: the triage queue. An inbound message with `triaged_at` NULL still has to be triaged;
-- `Store.apply_triage` sets it in the same transaction that creates or links the cases.
ALTER TABLE messages ADD COLUMN IF NOT EXISTS triaged_at timestamptz;
CREATE INDEX IF NOT EXISTS messages_untriaged_idx ON messages (date)
    WHERE direction = 'inbound' AND triaged_at IS NULL;

-- Review fixes: how often triage failed on this email (3 failures make an operator case), and a
-- remark for the cabinet when triage applied nothing (e.g. an automatic reply that matched no case).
ALTER TABLE messages ADD COLUMN IF NOT EXISTS triage_attempts integer NOT NULL DEFAULT 0;
ALTER TABLE messages ADD COLUMN IF NOT EXISTS triage_note text;

-- D19: triage found the email suspicious (tries to instruct the system, get other people's data or
-- change payment details), and why. Replaces the first draft's `risk_flags` column (no data to keep).
ALTER TABLE messages ADD COLUMN IF NOT EXISTS suspicious boolean NOT NULL DEFAULT false;
ALTER TABLE messages ADD COLUMN IF NOT EXISTS risk_reason text;
ALTER TABLE messages DROP COLUMN IF EXISTS risk_flags;

-- Phase 5b: the case agent run a model call belongs to (NULL for triage calls).
ALTER TABLE model_calls ADD COLUMN IF NOT EXISTS run_id text;

-- Review fixes of phase 5b. waiting_party / waiting_since: who the agent waits for and since when
-- (sim time), set by `wait_for`, for silence (D21). run_failures / retry_after: failed runs in a row
-- and the real time before which the case is not claimed again (backoff).
ALTER TABLE cases ADD COLUMN IF NOT EXISTS waiting_party text;
ALTER TABLE cases ADD COLUMN IF NOT EXISTS waiting_since timestamptz;
ALTER TABLE cases ADD COLUMN IF NOT EXISTS run_failures integer NOT NULL DEFAULT 0;
ALTER TABLE cases ADD COLUMN IF NOT EXISTS retry_after timestamptz;

-- Phase 6d: what the contact directory said about a party when it joined the case (the cabinet
-- shows it; the directory itself lives in the mail API). NULL for an unknown address.
ALTER TABLE case_parties ADD COLUMN IF NOT EXISTS phone text;
ALTER TABLE case_parties ADD COLUMN IF NOT EXISTS property_id text;
ALTER TABLE case_parties ADD COLUMN IF NOT EXISTS address text;
ALTER TABLE case_parties ADD COLUMN IF NOT EXISTS approval_limit text;
