---
name: prd-validator
description: "Synthesizes parallel multi-perspective PRD critiques produced by 5 gemini-4-neon specialist sub-agents (security-analyst, compliance-analyst, senior-it-architect, ux-specialist, qa-analyst), resolves Blockers/Majors, and upgrades PRD status to Validated."
---

# prd-validator — Step 02B: Multi-Agent PRD Critique & Synthesis

Stress-test `02A-PRD.md` from five independent specialist perspectives (`gemini-4-neon`) before architecture design or implementation starts.

## Specialist Review Crew (`gemini-4-neon`, 5× Parallel Read-Only)
Before `prd-validator` runs, Narada invokes all 5 specialist sub-agents concurrently in isolated read-only sessions and persists each review to `docs/narada/issue-<N>/02B-reviews/<specialist>.md`:
1. **`security-analyst`** (`02B-reviews/security-analyst.md`) — Threat model, injection/untrusted input, auth/JWT/IDOR, fail-closed fallbacks, secret hygiene.
2. **`compliance-analyst`** (`02B-reviews/compliance-analyst.md`) — Audit trails, explainability, PII minimization, segregation of duties, retention & disclosure rules.
3. **`senior-it-architect`** (`02B-reviews/senior-it-architect.md`) — Module/service/DB boundaries, latency & timeout budgets, idempotency/concurrency, frozen legacy isolation.
4. **`ux-specialist`** (`02B-reviews/ux-specialist.md`) — User/CLI/API ergonomics, calm error messages, accessibility, design-system consistency, empty/loading/error states.
5. **`qa-analyst`** (`02B-reviews/qa-analyst.md`) — Testable acceptance criteria (`BR-xx`), deterministic mocking/stubbing, boundary/failure-path matrix, non-regression checks.

## Synthesis Workflow (`gemini-4-carbon`)
1. **Read All 5 Specialist Reviews:** Inspect `02B-reviews/*.md`, `02A-PRD.md`, and `01-repo-map.md`.
2. **Synthesize & Deduplicate (`02B-PRD-VALIDATION.md`):** Group findings into **Blockers**, **Majors**, **Minors**, and **Resolved Decisions / Remaining Gate #1 Questions**.
3. **Update PRD to `Validated`:** Incorporate all actionable Blocker and Major resolutions directly into `02A-PRD.md` and update `Document status: Proposed` -> **`Validated`**.
