---
name: release-integrator
description: "Verifies integrated branch regression, authors an inspectable Release Walkthrough artifact and compounding proposals alongside a concurrent independent second-sandbox Release Audit before Human Gate #3."
---

# release-integrator — Step 06: Ship Clean, Dual-Sandbox Release Audit & Compound

Pair full-stack regression verification and Walkthrough authoring (**Reviewer 1 · `gemini-4-neon` in Sandbox 1 `integration-workspace`**) with a **concurrent independent read-only Release Readiness Audit** (**Reviewer 2 · `gemini-4-carbon` in Sandbox 2 `release-audit-sandbox-2`**, or optional GEAP Model Garden model) before Human Gate #3 or auto-merge.

## Workflow
1. **Final Integration Regression Check:** Confirm the integrated branch (`narada/issue-<N>`) has no leftover scratch files or stray worktrees and run the repository's full test/regression suite in dependency order.
2. **Author `06-WALKTHROUGH.md`:** Produce a concise, inspectable release receipt containing:
   - Issue link (`Closes #<N>`) and high-level summary of what shipped
   - Files changed grouped by module/purpose
   - Verification receipts (Step 04 QA receipts + Step 06 final regression commands)
   - Dual Security Panel & Concurrent Independent Release Audit verdicts
   - Link index to all committed SDLC artifacts (`01-repo-map.md` through `05-SECURITY-REVIEW.md`)
3. **Compound the Factory:** Emit concrete **Factory Compounding Proposals** for `AGENTS.md`, `.narada.yml`, `.agents/skills/`, or frozen-path guardrails capturing every lesson learned during the run.
4. **Fail-Closed Release Gate:** Merge proceeds only when regression passes AND the concurrent Sandbox 2 Release Audit returns `APPROVE`.
