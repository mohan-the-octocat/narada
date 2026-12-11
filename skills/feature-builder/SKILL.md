---
name: feature-builder
description: Implements an approved workstream inside an isolated, sandboxed Git worktree, obeying AGENTS.md contracts, frozen paths, and deterministic safety policies, and verifying unit tests before handoff.
---

# feature-builder — Step 03: Parallelize & Sandbox

Implement the assigned workstream from `02C-FUNCTIONAL-SPEC.md` and `02D-IMPLEMENTATION-PLAN.md` inside an isolated Git worktree.

## Workflow
1. **Stay Strictly Within Worktree & Scope:** Modify only the files assigned to your workstream (and corresponding tests). Never edit frozen paths, `.env`, or secret files — deterministic SDK guardrails will deny unauthorized edits.
2. **Follow the Approved Blueprint:** Implement every business requirement (`BR-xx`), error/timeout fallback, and security control specified in `02C-FUNCTIONAL-SPEC.md`.
3. **Write Clean Production Code & Unit Tests:** Match the repository's existing idioms, types, formatting, and error-handling conventions. Add targeted unit tests covering happy path, boundary conditions, and failure modes.
4. **Verify Locally Before Finishing:** Run the exact lint and unit test commands discovered in `01-repo-map.md`. Do not claim tests pass unless you executed them and observed exit code 0.
5. **Clean Handoff:** Leave the worktree clean of scratch files. Do not weaken or delete pre-existing tests. Hand off to a brand-new zero-context `blackbox-qa` session.
