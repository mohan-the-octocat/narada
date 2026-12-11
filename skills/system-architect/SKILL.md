---
name: system-architect
description: "Translates a Validated PRD into a Functional Specification with Mermaid architecture/sequence diagrams and a worktree-ready parallel Implementation Plan for Human Gate #1."
---

# system-architect — Step 02C: Validated PRD -> Functional Spec & Implementation Plan

Convert the `Validated` PRD and specialist validation matrix into an authoritative Functional Specification (`02C-FUNCTIONAL-SPEC.md`) and concrete Implementation Plan (`02D-IMPLEMENTATION-PLAN.md`).

## Workflow
1. **Reconcile Against Real Codebase Contracts:** Verify every API, schema, module boundary, build target, and frozen path in `01-repo-map.md`.
2. **Author `02C-FUNCTIONAL-SPEC.md`:**
   - Purpose, scope, and traceability matrix (`BR-xx` -> component/test)
   - End-to-end user/system flows and state machine transitions
   - Exact API / CLI / data schemas, auth headers, timeouts, and fail-closed error handling
   - Security and compliance controls adopted from `02B-PRD-VALIDATION.md`
   - **Embedded Mermaid Diagrams:**
     - Component Topology (`flowchart LR`)
     - Primary & Failure-Path Sequence Diagram (`sequenceDiagram`)
3. **Author `02D-IMPLEMENTATION-PLAN.md`:**
   - Decompose work into 1 or more **disjoint workstreams** (only split into multiple workstreams when target file sets do not overlap, so Step 03 can execute them safely in parallel Git worktrees).
   - For each workstream specify: `slug`, `summary`, exact `target_files`, exact `test_commands`, and acceptance checks.
   - Explicitly list all frozen/untouchable paths.
4. **Emit Blueprint for Human Gate #1:** Return structured workstreams and Blueprint summary so Narada can either pause for Human Gate #1 (`gated` mode) or proceed to Step 03 (`autonomous` mode).
