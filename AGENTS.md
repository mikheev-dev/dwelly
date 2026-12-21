# Project

Small Python service/CLI built in a time-boxed session. Favor simple, readable code over cleverness.

# Commands

- Install: `uv sync`
- Run: `uv run dwelly` (entry point `dwelly:main`)
- Test: `uv run pytest -q`
- Lint/format: `uv run ruff check . --fix && uv run ruff format .`

# Structure

- `src/dwelly/` — package code (`__init__.py` holds `main()`)
- `tests/` — pytest tests, mirror the src layout

# Conventions

- Python 3.14, type hints everywhere, dataclasses/pydantic for data
- Small functions; explicit error handling, no bare `except`
- Async wherever it fits: I/O and service-level APIs are `async def` (aiohttp, `AsyncOpenAI`);
  blocking file or CPU work goes through `asyncio.to_thread`; pure helpers (validation, formatting) stay sync.
  Tests may be `async def` (run by the hook in `tests/conftest.py`).
- Settings come from the environment through `pydantic-settings` (`config.py`), never hand-rolled parsing
- No leading underscore on ordinary functions (module-level helpers, test helpers):
  name them `format_links`, not `_format_links`. A leading `_` reads as
  protected/private; use it only for class internals that callers must not touch.
- Log with `logging`, not print
- In-code docs: every module starts with a docstring (what it is, where it sits in the flow); every class says what it is
  responsible for and who uses it; public functions and methods get a docstring when the signature does not tell the whole
  story (side effects, errors raised, idempotency, transactions, ordering). Do not restate type hints; comments explain *why*.
  The package docstring in `src/dwelly/__init__.py` holds the module map; keep it current when modules change.
- LLM/API calls go through one thin wrapper module (easy to mock in tests)
- Keep I/O at the edges; keep business logic pure and testable

# Workflow

- Before coding: propose a short plan and wait for approval
- If requirements are unclear, ask — don't guess
- Work in small steps; write or update tests with each change
- Run tests and lint after every change and report the results
- Before saying "done": run `/design-review` on the diff and summarize what it found
- Finish with a short summary: what works, what is missing, what I would do next
- Interview mode: when `/interview` is active, its rules override Workflow and Plans
  (it keeps a lean version of the Plans files).

# Plans

- Design plans live in `plans/<feature>/` (git-ignored, local only):
  `README.md` (goal, decisions, libraries, module map, phase table with status,
  verification) plus one `phase-N-<name>.md` per phase (why, steps as a checklist,
  done-when, "Outcome / deviations").
- New feature or larger change: write the plan there first, split into phases,
  and wait for approval before coding. A plan approved in plan mode is copied
  into `plans/<feature>/` before the first phase starts.
- Each phase is sized to be implemented in its own session, to save tokens.
- When asked to implement a phase: read `AGENTS.md`, the feature `README.md` and
  that phase file; read code only where the phase needs it.
- Status in the phase table: `todo`, `in progress`, `done`, or `blocked`/`awaiting <what>`
  (e.g. `awaiting e2e run` when a check needs me). Keep it current as you go.
- When a phase is done: tick its checklist, write a short "Outcome / deviations"
  note (what differs from the plan and why, bugs found, open items), and update
  the status in the feature `README.md`.
- After every phase: STOP and report (what changed, test/lint results, what the next
  phase does). Start the next phase only when I say so.
- Plan changes mid-way (new requirement, review finding, redesign): update the plan
  files first — add or renumber phases, fix the module map — then code.
- Review findings to fix go into the current phase file as a checklist, one item each;
  fix them one at a time, stopping after each.

# Libraries over custom code

- Before writing non-trivial generic logic (retry/backoff, parsing, validation,
  date handling, HTTP clients, rate limiting, caching, CLI args, config loading,
  diffing, text chunking), check whether the standard library or a well-maintained
  library already solves it. Prefer that over a custom implementation.
- Custom code is fine when:
  - the library would force a different architecture or project style
  - the library is heavy (large dependency tree, slow install, big runtime cost)
    compared with the size of the problem (a 10-line helper does not need a framework)
  - the library is unmaintained, badly licensed, or has security concerns
- Always SAY which way you went, in one line of your reply, e.g.
  "Using `tenacity` for retries instead of a custom loop" or
  "Writing this by hand: 8 lines, `<lib>` would be overkill".
- Standard library and dependencies already in the project need no approval.
- A NEW dependency: propose it (name, why, size/maintenance) and wait for my OK.

# Design principles

- Avoid duplicated business rules; extract only when copies must change together
  (rule of three for simple code)
- One reason to change per function/class; do not mix I/O with decisions
- Apply SOLID only where it has a visible payoff here; no interfaces, factories or
  layers for a single implementation
- Prefer boring, explicit code a new teammate can follow in one read
- Group logically related functions into a class instead of a long flat list of
  module-level functions: when several functions share state, config or one
  purpose (e.g. an `Agent` with `run` and its step helpers, a `Toolbox` with tools
  and dispatch), make them methods of one class. Keep a lone, independent helper
  module-level; don't create a class for a single function.

# Guardrails

- Never read or print secrets from `.env`
- Never delete or weaken tests to make them pass
- Don't make large changes silently; keep diffs small and explain them
