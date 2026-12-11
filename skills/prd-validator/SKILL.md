---
name: prd-validator
description: Orchestrates parallel multi-perspective PRD review across 5 specialist sub-agents (security-analyst, compliance-analyst, senior-it-architect, ux-specialist, qa-analyst), reconciles Blockers/Majors, and upgrades the PRD status to Validated.
---

# prd-validator — Step 02B: Multi-Agent PRD Critique

Stress-test `02A-PRD.md` from five independent specialist perspectives before architecture design or implementation starts.

## Specialist Review Crew
Invoke all 5 specialist sub-agents in parallel with read-only access against `02A-PRD.md` and `01-repo-map.md`:
1. **`security-analyst`** — Threat model, injection/untrusted input, auth/JWT/IDOR, fail-closed fallbacks, secret hygiene, replay/tampering.
2. **`compliance-analyst`** — Audit trails, explainability, PII minimization, segregation of duties, retention & disclosure rules.
3. **`senior-it-architect`** — Module/service/DB boundaries, latency & timeout budgets, idempotency/concurrency, frozen legacy isolation.
4. **`ux-specialist`** — User/CLI/API ergonomics, calm error messages, accessibility, design-system consistency, empty/loading/error states.
5. **`qa-analyst`** — Testable acceptance criteria (`BR-xx`), deterministic mocking/stubbing, boundary/failure-path matrix, non-regression checks.

## Workflow
1. **Collect Parallel Critiques:** Run all 5 specialists independently so findings are uncontaminated across disciplines.
2. **Synthesize & Deduplicate (`02B-PRD-VALIDATION.md`):** Group findings into:
   - **Blockers (Must resolve before architecture)**
   - **Majors (High-impact clarifications)**
   - **Minors (Polish)**
   - **Resolved Decisions & Remaining Gate #1 Questions**
3. **Update PRD to `Validated`:** Incorporate all actionable Blocker and Major resolutions directly into `02A-PRD.md`, record explicit resolutions, and update `Document status: Proposed` -> **`Validated`**.
