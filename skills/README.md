# Narada Software Factory Crew

Repo-agnostic Antigravity Skills (`skills/`) and Specialist PRD Review Sub-Agents (`agents/`) implementing the 6-step Software Factory SDLC (`Issue -> Repo Map -> PRD -> Validated PRD -> Functional Spec & Plan -> Parallel Sandboxed Build -> Zero-Context Blackbox QA -> Zero-Trust InfoSec Review -> Release Walkthrough, Merge & Compound`).

## Skills Pipeline (`skills/`)

| Step | Skill | Purpose | Output Artifact | Human Gate |
|---:|---|---|---|---|
| **01** | `repo-architect` | Maps target repo services, tech stack, contracts, frozen paths, and test commands | `01-repo-map.md` | — |
| **02A** | `requirements-analyst` | Ingests GitHub Issue (text + attached images/docs) + repo baseline → structured BRD/PRD | `02A-PRD.md` | — |
| **02B** | `prd-validator` | Orchestrates 5 parallel specialist sub-agents (`security`, `compliance`, `senior-it-architect`, `ux`, `qa`) to stress-test the PRD | `02B-PRD-VALIDATION.md` + Validated `02A-PRD.md` | — |
| **02C** | `system-architect` | Converts Validated PRD → Functional Spec, Mermaid architecture/sequence diagrams, and parallel workstream plan | `02C-FUNCTIONAL-SPEC.md` + `02D-IMPLEMENTATION-PLAN.md` | **Gate #1** (Blueprint) |
| **03** | `feature-builder` | Implements approved workstreams in isolated Git worktrees under OS sandbox + deterministic guardrails | Commits on worktree branch(es) | — |
| **04** | `blackbox-qa` | Zero-context verification: independent acceptance/characterization/edge-case tests, coverage check, no assertion softening | `04-QA-REPORT.md` | *Shift Left* |
| **05** | `sec-reviewer` | Zero-context InfoSec & PR review + test-tampering audit layered on top of deterministic SDK policies/hooks | `05-SECURITY-REVIEW.md` | **Gate #2** (Exceptions) |
| **06** | `release-integrator` | Integrates verified worktrees, runs full regression, emits Release Walkthrough, merges PR, prunes worktrees, and proposes `AGENTS.md` compounding updates | `06-WALKTHROUGH.md` | **Gate #3** (Merge) |

## Specialist Review Sub-Agents (`agents/`)

Spawned in parallel during Step 02B (`prd-validator`):
- `security-analyst` — Threat model, injection, auth/authz/IDOR, fail-closed fallbacks, secret hygiene
- `compliance-analyst` — Immutable audit trail, explainability, PII minimization, segregation of duties
- `senior-it-architect` — Service/DB boundaries, latency budgets, idempotency, frozen legacy boundaries
- `ux-specialist` — User journey clarity, accessibility, calm error/loading states, design-system fit
- `qa-analyst` — Testable acceptance criteria, deterministic mocking/stubbing, edge-case matrix, non-regression
