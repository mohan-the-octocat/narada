# Narada — Autonomous 6-Step Software Factory on Google Antigravity SDK

**Narada** is a GitHub Actions SDLC agent built on the **Google Antigravity Python SDK** (`google-antigravity`). Given a GitHub Issue number (or the `"Narada"` issue label), Narada orchestrates **8 Antigravity Skills**, **5 parallel `gemini-4-neon` PRD review sub-agents**, **isolated Git worktrees**, **zero-context QA**, **dual concurrent 2-sandbox Security & Release reviews** (distinct 1P Gemini 4 models — `gemini-4-carbon` & `gemini-4-neon` — running in separate isolated sandboxes, with optional GEAP Model Garden support), and **deterministic Layer-1 safety policies** — posting live step-by-step updates and permanent commit-SHA artifact links directly on the GitHub Issue.

---

## End-to-End 6-Step Software Factory Flow

![Narada End-to-End 6-Step Software Factory SDLC Flow](docs/assets/narada-end-to-end-flow.jpg)

### Agent, Sub-Agent & Pinned Model Roster

| Step | Agent / Sub-Agent | Execution Surface | Default Model Pin | Committed Artifact (`docs/narada/issue-<N>/`) | Gate |
|---:|---|---|---|---|---|
| **01** | `repo-architect` | 1P Antigravity SDK | `gemini-4-carbon` | `01-repo-map.md` | — |
| **02A** | `requirements-analyst` | 1P Antigravity SDK *(Multimodal)* | `gemini-4-carbon` | `02A-PRD.md` | — |
| **02B** | 5 Parallel Specialists (`security-analyst`, `compliance-analyst`, `senior-it-architect`, `ux-specialist`, `qa-analyst`) | 1P Antigravity SDK *(5× Read-Only)* | **`gemini-4-neon`** | `02B-reviews/<specialist>.md` | — |
| **02B** | `prd-validator` *(synthesizer)* | 1P Antigravity SDK | `gemini-4-carbon` | `02B-PRD-VALIDATION.md` + `Validated` `02A-PRD.md` | — |
| **02C** | `system-architect` | 1P Antigravity SDK | `gemini-4-carbon` | `02C-FUNCTIONAL-SPEC.md`, `02D-IMPLEMENTATION-PLAN.md` | **Gate #1** |
| **03** | `feature-builder` *(parallel worktrees & repairs)* | 1P Antigravity SDK *(OS Sandbox)* | `gemini-4-neon` | Commits on `narada/issue-<N>` | — |
| **04** | `blackbox-qa` *(zero-context)* | 1P Antigravity SDK | `gemini-4-hydrogen` | `04-QA-REPORT.md` | *Shift Left* |
| **05** | **Dual `sec-reviewer`** *(concurrent · 2 sandboxes)* | Sandbox 1 (`sec-sandbox-1`) + Sandbox 2 (`sec-sandbox-2`) *(Read-Only Worktrees)* | **`gemini-4-carbon`** + **`gemini-4-neon`** | `05-reviews/*.md` + `05-SECURITY-REVIEW.md` + `audit-log.jsonl` | **Gate #2** |
| **06** | **Dual `release-integrator`** *(concurrent · 2 sandboxes)* | Sandbox 1 (`integration-workspace`) + Sandbox 2 (`release-audit-sandbox-2`) | **`gemini-4-neon`** + **`gemini-4-carbon`** | `06-reviews/release-audit-*.md` + `06-WALKTHROUGH.md` | **Gate #3** |

*(All stage, specialist, and cross-family model pins can be overridden via `action.yml` inputs, `NARADA_MODEL_*` env vars, or `.narada.yml`.)*

---

## Live Step-by-Step GitHub Issue Telemetry

Every step checkpoints and pushes its artifacts to `narada/issue-<N>` before commenting so every GitHub link resolves immediately with zero 404s:
- **Live Progress Tracker Comment:** Created at pipeline start and updated in place (`PATCH`) after every step with status icons, active models, and artifact links.
- **Chronological Step Updates:** Each agent and sub-agent posts a concise description of the job done, model used, token count, commit link, and immutable `blob/<commit_sha>/<path>` links to every artifact created (including individual links for all 5 Step 02B Neon specialist reviews and both concurrent reviewers in Steps 05 & 06).

---

## Dual Concurrent 2-Sandbox Reviews (Carbon & Neon)

Steps 05 and 06 run two independent zero-context reviewers concurrently via `asyncio.gather` inside **two completely separate isolated sandboxes** (detached read-only Git worktrees outside the main workspace + isolated `app_data_dir`s) using **two distinct Gemini 4 models** under a **fail-closed quorum**:
- **Step 05 Security Quorum:** Sandbox 1 (`gemini-4-carbon`) and Sandbox 2 (`gemini-4-neon`) both inspect the full diff independently in read-only worktrees. Passes **only** if both reviewers and Layer-1 deterministic diff checks pass with zero test tampering.
- **Step 06 Release Gate:** Sandbox 1 (`gemini-4-neon`, integration workspace) runs final regressions and writes `06-WALKTHROUGH.md`, while Sandbox 2 (`gemini-4-carbon`, detached read-only worktree) concurrently audits spec-vs-diff drift and rollback safety. Auto-merge runs **only** if Reviewer 2 returns `APPROVE` (a `BLOCK` halts auto-merge with label `narada:release-blocked`).
- **Supported Reviewer 2 Providers (`cross-review-provider`):**
  - `antigravity_sdk` *(default)*: Runs Reviewer 2 as an isolated 1P Antigravity SDK agent in its own detached read-only sandbox worktree (`gemini-4-neon` for Step 05, `gemini-4-carbon` for Step 06) — works with just `GEMINI_API_KEY` or Vertex AI.
  - `vertex_anthropic` *(optional GEAP Model Garden)*: Anthropic Claude models via Vertex `:rawPredict`.
  - `vertex_openapi` *(optional GEAP Model Garden)*: Open-weight / partner MaaS frontier models (DeepSeek/Qwen/Llama/Mistral) via Vertex `endpoints/openapi/chat/completions`.

---

## Invoking Narada From Another Repository

Narada supports **three cross-repo invocation patterns** (plus a private-fork checkout pattern):

### Option 1 — Composite GitHub Action *(Recommended for per-repo setup)*
Add `.github/workflows/narada.yml` to any external repo referencing `mohan-the-octocat/narada@v1` directly. See [examples/caller-workflows/narada-action.yml](examples/caller-workflows/narada-action.yml).

```yaml
on:
  issues:
    types: [labeled]
  workflow_dispatch:
    inputs:
      issue_number: { required: true, type: number }

permissions:
  contents: write
  issues: write
  pull-requests: write
  id-token: write

jobs:
  narada:
    if: github.event_name == 'workflow_dispatch' || github.event.label.name == 'Narada'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }
      - uses: mohan-the-octocat/narada@v1
        with:
          issue-number: ${{ github.event.issue.number || inputs.issue_number }}
          github-token: ${{ github.token }}
          gemini-api-key: ${{ secrets.GEMINI_API_KEY }}
          cross-review-mode: auto
          cross-review-provider: antigravity_sdk
          sec-cross-model: gemini-4-neon
          release-cross-model: gemini-4-carbon
```

### Option 2 — Reusable Workflow (`workflow_call`)
Standardize permissions, concurrency locks, and multi-job **GitHub Environment approval gates** (`narada-gate-1`, `narada-gate-3`) centrally. See [examples/caller-workflows/narada-reusable-workflow.yml](examples/caller-workflows/narada-reusable-workflow.yml).

### Option 3 — Cloud Run Webhook Dispatcher *(Zero YAML in target repos)*
Deploy [webhook/](webhook/README.md) to Google Cloud Run and attach a GitHub Organization or repository Webhook (`Issues` + `Issue comments`). Tagging any issue with **`Narada`** (or commenting `/narada run`, `/narada approve`, `/narada merge`) validates the HMAC-SHA256 signature and triggers `repository_dispatch` on `.github/workflows/narada-dispatch.yml`.

> **Private fork note:** See [examples/caller-workflows/narada-private-fork.yml](examples/caller-workflows/narada-private-fork.yml).

---

## Gate Modes (`autonomous` vs `gated`)

| Mode | Gate #1 (Blueprint) | Gate #2 (Dual InfoSec) | Gate #3 (Dual Release & Merge) |
|---|---|---|---|
| **`autonomous`** *(default)* | Posts Blueprint + Draft PR, continues immediately | **Always blocks** merge on `ESCALATE` from either reviewer or test tampering | Auto-merges PR when QA=`PASS`, Dual Sec=`PASS`, Release Audit=`APPROVE`, and `auto-merge: true` |
| **`gated`** | Commits Blueprint to Draft PR, labels `narada:awaiting-blueprint-approval`, pauses until `/narada approve` or Gate #1 Environment approval | **Always blocks** merge on `ESCALATE` | Opens ready-for-review PR, labels `narada:awaiting-merge-approval`, merges only on `/narada merge` or Gate #3 approval |

---

## Layer-1 Deterministic Zero-Trust Guardrails

Every Narada stage runs with code-enforced Antigravity SDK `policies` and `@hooks.pre_tool_call_decide` hooks (`src/narada/guardrails.py`):
- Denies destructive shell commands (`rm -rf /|~`, `git push --force/-f/+ref`, `git reset --hard`, `git branch -D`, `chmod 777`, `curl|sh`, `wget|sh`).
- Denies writes to `.env`, `.env.prod`, `*.pem`, `*.key`, `id_rsa`, `id_ed25519` (while allowing `.env.example`).
- Denies writes to frozen paths declared in `frozen-paths` input or target repo's `.narada.yml`.
- Automatically detects Linux AppArmor unprivileged-userns restrictions (`ubuntu-latest`) and falls back gracefully while preserving all Layer-1 policies and hooks.
- Uploads append-only `audit-log.jsonl` as a GitHub Actions artifact on every run.

---

## Local Development & Testing

```bash
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/narada check-config --skip-auth-check
.venv/bin/ruff check src tests webhook
.venv/bin/pytest -v
```
