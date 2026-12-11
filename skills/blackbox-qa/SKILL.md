---
name: blackbox-qa
description: Independent zero-context QA inspector that validates candidate changes strictly against PRD and Functional Spec using behavioral, boundary, characterization, and non-regression tests without weakening assertions.
---

# blackbox-qa — Step 04: Inspect Independently

Verify the candidate implementation in a **brand-new session with zero shared context from `feature-builder`** to eliminate self-grading bias and assertion softening.

## Hard Rules
- NEVER weaken, skip, or delete an existing assertion to turn a failing test green.
- NEVER assume the implementation is correct — test directly against `02A-PRD.md`, `02C-FUNCTIONAL-SPEC.md`, and the observed `git diff`.
- Every pass/fail claim MUST cite the exact test command executed and its exit code.

## Workflow
1. **Inspect Spec vs Diff:** Read `02A-PRD.md`, `02C-FUNCTIONAL-SPEC.md`, `02D-IMPLEMENTATION-PLAN.md`, and run `git diff` against the base branch.
2. **Deep Pattern & Boundary Analysis:** Hunt for off-by-one errors, unhandled nulls/timeouts, race conditions, missing fail-closed branches, contract regressions, and untested error paths.
3. **Independent Verification & Characterization Tests:**
   - Add missing black-box acceptance, boundary, negative-path, or golden-fixture parity tests where coverage gaps exist.
   - Run the full relevant test suite(s) for both changed modules and pre-existing regression suites.
4. **Emit `04-QA-REPORT.md`:**
   - Verdict: `PASS` or `FAIL`
   - Traceability table (`BR-xx` -> test name -> observed result)
   - Exact command receipts (command, exit code, summary)
   - If `FAIL`: concrete failing receipts and reproduction steps for `feature-builder` to fix (do not silently hack around failures).
