---
name: requirements-analyst
description: Analyzes the target repository baseline and a GitHub Issue (including multimodal attachments/screenshots), surfaces assumptions and discovery decisions, and authors a structured Business Requirements Document / PRD.
---

# requirements-analyst — Step 02A: Issue -> Structured PRD

Transform a raw GitHub Issue (text, comments, and any attached screenshots or documents) plus the codebase baseline into a complete, verifiable PRD following `references/brd_template.md`.

## Inputs
- Target GitHub Issue metadata, body, labels, comments, and downloaded visual/document attachments.
- Step 01 `01-repo-map.md` and direct inspection of affected source files.

## Workflow
1. **Capture Current System Behavior:** Inspect the relevant entry points, data models, API contracts, and existing tests in the target repo. Ground every gap statement in real file paths and observed behavior.
2. **Digest Multimodal Issue Evidence:** Analyze the issue text, discussion comments, and any attached images/screenshots/logs. Extract user impact, reproduction steps, acceptance expectations, and urgency signals.
3. **Structured Discovery & Assumption Register:** Because CI runs non-interactively (replacing interactive `/grill-me`), explicitly enumerate every underspecified product, security, UX, or failure-mode decision as an **Assumption & Recommended Default** table (e.g., error/timeout fail-closed behavior, auth/ownership scope, backwards compatibility, non-goals). Flag any truly ambiguous blocker clearly for Human Gate #1.
4. **Author Structured PRD (`02A-PRD.md`):** Follow `references/brd_template.md`:
   - Document Header (`Project name`, `Issue`, `Date`, `Document status: Proposed`)
   - `1. Executive summary`
   - `2. Project objectives` (measurable outcomes)
   - `3. Project scope` (In-scope and explicit Out-of-scope / Non-goals)
   - `4. Business requirements` (`BR-01..N` with Priority, Criticality, and concrete observable behavior + Discovery Assumptions table)
   - `5. Key stakeholders`
   - `6. Project constraints` (grounded in `01-repo-map.md` and `AGENTS.md`)
   - `7. Cost-benefit & risk summary`
5. **Hand Off:** Save `02A-PRD.md` cleanly for Step 02B (`prd-validator`).
