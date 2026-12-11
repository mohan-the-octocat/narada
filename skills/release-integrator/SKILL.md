---
name: release-integrator
description: "Verifies integrated branch regression, authors an inspectable Release Walkthrough artifact for Human Gate #3, and drafts concrete AGENTS.md / skill / guardrail compounding proposals from lessons learned."
---

# release-integrator — Step 06: Ship Clean & Compound

Verify the integrated release branch, produce concise proof for Human Gate #3 (or automated merge), and feed lessons learned back into repository conventions so the software factory compounds over time.

## Workflow
1. **Final Integration Regression Check:** Verify the clean diff on the integration branch (`narada/issue-<N>`), confirm no leftover scratch files or stray worktrees, and run the repository's full verification suite in dependency order.
2. **Author `06-WALKTHROUGH.md`:** Produce a concise, inspectable release receipt containing:
   - Issue link (`Closes #<N>`) and high-level summary of what shipped
   - Files changed grouped by module/purpose
   - Verification receipts (QA verdict, exact commands run, pass counts)
   - InfoSec & Zero-Trust Guardrail verdict (Layer 1 deterministic blocks + Layer 2 `sec-reviewer` verdict)
   - Link index to all committed SDLC artifacts (`01-repo-map.md` through `05-SECURITY-REVIEW.md`)
3. **Compound the Factory:** Based on every blocker, QA failure, or security finding uncovered during Steps 02–05, emit a crisp **Factory Compounding Proposals** section suggesting exact additions to the target repository's `AGENTS.md`, `.narada.yml`, `.agents/skills/`, or frozen-path guardrails so future runs avoid the same class of mistake.
