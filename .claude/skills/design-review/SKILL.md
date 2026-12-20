---
name: design-review
description: Read-only review of the current diff for code duplication, mixed responsibilities, reinvented wheels, and the balance between SOLID and readability. Use when asked to check the design, structure or maintainability of changes, or before declaring a task done.
---

# Design review (read-only, do not edit code)

Review the changed code: `git diff`, `git diff --staged` and untracked files. If the working tree is clean, review the branch diff against upstream/main. Read surrounding code only as needed for context. Do not modify any file.

## 1. Duplication

- Look for repeated logic, not just repeated text: same steps with different names, copy-pasted branches, parallel if/elif chains, repeated validation or parsing.
- Report it only if the copies would have to change together (shared rule, shared format). Two occurrences of simple code: note, don't flag. Three or more, or any duplicated business rule: flag.
- Suggest the smallest fix (extract function, shared constant, parametrize), not a new abstraction layer.

## 2. Responsibilities

- For each new or changed function/class, state its job in one sentence. If it needs "and", check whether the parts change for different reasons.
- Look for mixing: I/O with business logic, parsing with decisions, LLM/API calls inside domain code, formatting inside data access.
- Use testability as the signal: can the core logic be tested without network, files or time? If not, name the seam to cut.
- Check dependency direction: domain logic should not import transport or framework details.

## 3. SOLID, but pragmatic

Apply a principle only when it has a visible payoff in THIS code:

- SRP: flag only when one unit changes for several unrelated reasons.
- OCP: flag if/elif chains over type or mode that keep gaining cases. Do not demand plugins for a stable two-case switch.
- LSP / ISP: flag only real violations (subclass breaking the contract, fat interfaces forcing no-op methods).
- DIP: flag hard-wired external dependencies that block testing. Passing a client or function in is usually enough; no DI framework.
  Over-engineering is a finding too. Flag: interfaces or abstract classes with a single implementation and no planned second one, factories/registries for one type, layers that only forward calls, config for values that never change, generics nobody needs.

## 3b. Reinvented wheels

- Flag custom code that re-implements something the standard library or an already-installed dependency provides (retry loops, manual JSON/date/URL parsing, hand-rolled caching, argument parsing, validation, chunking, rate limiting).
- Check the project's existing dependencies first; reusing one costs nothing.
- Do NOT flag custom code when a library would be disproportionate: a heavy dependency for a few lines, a change to how the project is built, or a poorly maintained library.
- For each finding, name the specific library or stdlib function and the lines it would replace.
- Also flag the opposite: a new heavy dependency added for something trivial.

## 4. Readability check

- Could a new teammate follow the main flow in one read? Are names accurate? Can each function be seen at once?
- If a SOLID-motivated change would make the code harder to follow than the problem warrants, say so and recommend leaving it.
- Prefer boring, explicit code over clever code.

## Output format

1. **Verdict**: one line (good as is / minor issues / fix before shipping).
2. **Findings**: max 5, most serious first. Each: `file:line`, what is wrong, the concrete cost (what breaks or gets harder), the smallest fix, effort (S/M/L).
3. **Library opportunities**: custom code that a named library or stdlib function would replace, with the lines saved.
4. **Leave as is**: 1–3 things that look improvable but are fine, and why.
5. **Over-engineering risks** (if any).
   Rules:

- No style or formatting nitpicks; linters handle those.
- No finding without evidence from the code.
- If the diff is small, say so and keep the review short.
