# Business Requirements Document (BRD / PRD) Template

## Document Header
- **Project name:** `<Issue Title / Feature Name>`
- **Source issue:** `#<Issue Number>`
- **Date submitted:** `<YYYY-MM-DD>`
- **Document status:** `Proposed` | `Validated` | `Approved`

---

## 1. Executive summary
Concise overview of the problem statement or feature request from the GitHub Issue, current baseline gap in the repository, and proposed solution.

## 2. Project objectives
Measurable engineering, product, reliability, or security outcomes.

## 3. Project scope
- **In scope:** Explicit capabilities, user/API journeys, modules, and tests included.
- **Out of scope (Non-goals):** Explicit exclusions, deferred work, and frozen modules.

## 4. Business requirements

| ID | Priority level | Critical level | Requirement description |
|---|---|---|---|
| BR-01 | P0 (Must Have) | Critical | ... |
| BR-02 | P0 (Must Have) | High | ... |
| BR-03 | P1 (Should Have) | Medium | ... |

### Discovery Assumptions & Defaults
| Topic | Default Adopted | Rationale / Alternative for Gate #1 |
|---|---|---|
| Failure mode | Fail closed | Prevents silent bypass on timeout or error |

## 5. Key stakeholders

| Role | Duties |
|---|---|
| Issue Reporter / Product Owner | Owns business outcomes and Gate #1 sign-off |
| Architecture Lead | Owns module boundaries, contracts, and performance |
| Security & Compliance Reviewer | Owns threat model, auditability, and Gate #2 |
| Engineering / QA Owner | Owns implementation, test coverage, and Gate #3 |

## 6. Project constraints

| Constraint | Description |
|---|---|
| Repo invariants | Honor `AGENTS.md`, frozen paths, and existing public contracts |
| Backwards compatibility | Existing test suites must stay green unless issue explicitly changes behavior |
| Security & secrets | No hardcoded secrets, fail-closed error handling, input validation |

## 7. Cost-benefit & risk summary

| Cost / Effort | Benefit | Primary Risks & Mitigations |
|---|---|---|
| `<Estimated scope & complexity>` | `<User/engineering impact>` | `<Key technical risks>` |
