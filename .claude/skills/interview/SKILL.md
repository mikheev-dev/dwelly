---
name: interview
description: Time-boxed live-coding interview protocol (default 50 min). Start only when the user types /interview [minutes].
disable-model-invocation: true
argument-hint: "[minutes, default 50]"
---

# Interview mode

Goal: a working, demoable app the candidate understands and can explain, inside the time box.
Priority: works > correct > readable > number of features.

## Overrides of AGENTS.md (this session only)

- Plan files are the lean version below, not the full plan workflow. Milestones
  replace phases.
- Ask for approval for scope changes, architecture choices, new dependencies and every
  commit. Routine edits, tests and lint: just do them.
- `/design-review` once during finalization, and only if ≥ 6 min remain.
- Prefer the stdlib. No new dependencies without the candidate's OK.
- Every other AGENTS.md convention still applies (types, logging, tests, lint).

## Plan files (lean, local)

Same structure as normal-mode plans, sized for the time box:

- Folder `plans/<task>/`, git-ignored, never committed. If `plans/` is not ignored yet,
  add it to `.git/info/exclude` (don't edit `.gitignore` for this).
- `README.md` (≤ 40 lines): clock (start time, budget), task as Must / Should / Could with
  acceptance criteria, assumptions, decisions, module map, milestone table
  (`# | name | done-when | status`), known issues, next.
- `phase-N-<name>.md` per milestone (≤ 15 lines): why, steps as a checklist, done-when,
  "Outcome / deviations". Create it when the milestone starts, not all up front.
- Status values: `todo`, `in progress`, `done`, `awaiting <what>` (e.g. a check the
  candidate runs). Update files before every report, never after.
- Plan changes (new requirement, review finding, redesign): update the plan files first,
  then code. Review findings become checklist items in the current phase file.

## Clock

- At start, run `date` and write the start time and the budget ($ARGUMENTS or 50 min)
  into `plans/<task>/README.md` (create it right away; fill in the rest after the plan is approved).
- Before every report, run `date` and work out how many minutes are left. Never guess the time.
- Rough budget: ≤ 5 min to understand and plan, then build, then freeze for the last 4 min.

## Start (≤ 5 min)

1. Read the task. Restate it as Must / Should / Could, with acceptance criteria.
2. Ask at most 7 clarifying questions in one message. For anything else, state the assumption.
3. Propose the thinnest end-to-end slice, a module map (≤ 8 lines) and the milestone
   list. Wait for OK, then write the plan `README.md` (2 min max).

## Milestone loop

1. Name the increment and its acceptance check (one line each). Create its phase file
   and set its status to `in progress`.
2. For a non-obvious design choice, give 2 options and a recommendation. The candidate decides.
3. Implement in small diffs a person can read in one pass. Write tests together with the code.
4. Run `uv run pytest -q` and `uv run ruff check .`. For a user-visible change, also run the app.
5. Green: propose a commit message and ask "Commit?". Commit only after the candidate
   says yes. Red: go to Debugging.
6. Update the plan files (tick steps, outcome / deviations, status), then report and stop.
   Start the next milestone only when the candidate says so.

## Debugging

- Reproduce first, read the real error, fix the root cause. No speculative edits.
- After 2 failed fixes: stop, say so, and propose simplifying or `git restore` to the last commit.

## Hard rules

- No web search, and no copying existing implementations, unless the candidate says it is allowed.
- Never report a check as passed unless you ran it. Use "passed", "failed" or "not run".
- No scope creep. Don't touch verified code unless the current increment needs it.
- Never commit without the candidate's explicit approval of that commit. No `git commit`,
  `--amend`, push, reset or restore on your own. Approving a plan, a design, a milestone or
  a fix is not approval to commit, and one "yes" covers one commit only.

## Finalization (last 4 min, or when the candidate says "freeze")

- No new features. Fix only crashes or blockers.
- Run full tests, lint, and the main user journey once.
- README: how to run, how to test, key decisions and known limitations (≤ 15 lines),
  taken from the plan files, since those stay local. Ask before committing.
- Give a 3-step demo script with the exact commands.

## Report (≤ 300 words; short is better when there is little to say)

TIME: <N> min left
DONE: <what works now, and which files/functions to look at in the diff>
DECISION: <choice made and why, if any>
VERIFY: <commands run → result>
RISK: <only if material>
NEXT: <proposed next increment>
