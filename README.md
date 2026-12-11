# Narada — Autonomous 6-Step Software Factory on Google Antigravity SDK

**Narada** is a GitHub Actions SDLC agent built on the **Google Antigravity Python SDK** (`google-antigravity`). Given a GitHub Issue number (or the `"Narada"` issue label), Narada orchestrates a specialized crew of **8 Antigravity Skills**, **5 parallel PRD review sub-agents**, **isolated Git worktrees**, **zero-context QA and InfoSec sessions**, and **deterministic Layer-1 safety policies** to produce auditable SDLC artifacts, verify the implementation, open a Pull Request, and merge clean code.

---

## 6-Step Software Factory Pipeline

```mermaid
flowchart LR
    I[GitHub Issue #N<br/>+ Attachments] --> S1[Step 01<br/>repo-architect]
    S1 --> S2A[Step 02A<br/>requirements-analyst]
    S2A --> S2B[Step 02B<br/>prd-validator<br/>5 Parallel Sub-Agents]
    S2B --> S2C[Step 02C<br/>system-architect]
    S2C --> G1{Human Gate #1<br/>Blueprint}
    G1 --> S3[Step 03<br/>feature-builder<br/>Parallel Worktrees + OS Sandbox]
    S3 -->|Zero Shared Context| S4[Step 04<br/>blackbox-qa<br/>Independent Verifier]
    S4 -->|FAIL: Bounded Repair| S3
    S4 -->|PASS| S5[Step 05<br/>sec-reviewer<br/>Read-Only Audit + Layer-1 Policies]
    S5 -->|ESCALATE| G2{Human Gate #2<br/>InfoSec Exceptions}
    S5 -->|PASS| S6[Step 06<br/>release-integrator<br/>Walkthrough + Compounding]
    S6 --> G3{Human Gate #3<br/>or Auto-Merge}
```

### Agent & Skill Crew

| Step | Skill (`skills/`) | Execution Model | Committed Artifact (`docs/narada/issue-<N>/`) | Gate |
|---:|---|---|---|---|
| **01** | `repo-architect` | Inspects repo manifests, `AGENTS.md`, `.narada.yml`, test commands, frozen paths | `01-repo-map.md` | — |
| **02A** | `requirements-analyst` | Ingests Issue #N text, comments, and attached screenshots (`types.from_file`) into BRD/PRD | `02A-PRD.md` | — |
| **02B** | `prd-validator` | Spawns 5 read-only specialist sub-agents (`agents/*.md`) in parallel: `security-analyst`, `compliance-analyst`, `senior-it-architect`, `ux-specialist`, `qa-analyst` | `02B-PRD-VALIDATION.md` + `Validated` `02A-PRD.md` | — |
| **02C** | `system-architect` | Generates Functional Spec with Mermaid diagrams + disjoint workstream plan | `02C-FUNCTIONAL-SPEC.md`, `02D-IMPLEMENTATION-PLAN.md` | **Gate #1** |
| **03** | `feature-builder` | Runs disjoint workstreams concurrently in isolated Git worktrees with OS sandbox + Layer-1 guardrails | Commits on `narada/issue-<N>` | — |
| **04** | `blackbox-qa` | **Brand-new zero-context SDK session** (never shares history with `feature-builder`); bounded repair loop if `FAIL` | `04-QA-REPORT.md` | *Shift Left* |
| **05** | `sec-reviewer` | **Brand-new zero-context read-only SDK session** + deterministic Layer-1 diff & test-tampering audit | `05-SECURITY-REVIEW.md` + `audit-log.jsonl` | **Gate #2** |
| **06** | `release-integrator` | Full regression, Release Walkthrough + token telemetry + `AGENTS.md` compounding proposals, PR + merge | `06-WALKTHROUGH.md` | **Gate #3** |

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
```

### Option 2 — Reusable Workflow (`workflow_call`)
Standardize permissions, concurrency locks, and multi-job **GitHub Environment approval gates** (`narada-gate-1`, `narada-gate-3`) centrally. See [examples/caller-workflows/narada-reusable-workflow.yml](examples/caller-workflows/narada-reusable-workflow.yml).

```yaml
jobs:
  sdlc:
    if: github.event_name == 'workflow_dispatch' || github.event.label.name == 'Narada'
    uses: mohan-the-octocat/narada/.github/workflows/narada-sdlc.yml@v1
    with:
      issue_number: ${{ fromJSON(github.event.issue.number || inputs.issue_number) }}
      gate_mode: gated   # or autonomous
    secrets: inherit
```

### Option 3 — Cloud Run Webhook Dispatcher *(Zero YAML in target repos)*
Deploy [webhook/](webhook/README.md) to Google Cloud Run and attach a GitHub Organization or repository Webhook (`Issues` + `Issue comments`). Tagging any issue with **`Narada`** (or commenting `/narada run`, `/narada approve`, `/narada merge`) validates the HMAC-SHA256 signature and triggers `repository_dispatch` on `.github/workflows/narada-dispatch.yml`, which checks out the target repo using a GitHub App installation token and runs Narada centrally.

> **Private fork note:** If you host a private copy of Narada on a non-Enterprise GitHub plan, see [examples/caller-workflows/narada-private-fork.yml](examples/caller-workflows/narada-private-fork.yml).

---

## Gate Modes (`autonomous` vs `gated`)

| Mode | Gate #1 (Blueprint) | Gate #2 (InfoSec) | Gate #3 (Merge) |
|---|---|---|---|
| **`autonomous`** *(default)* | Posts Blueprint summary + Draft PR, continues immediately | **Always blocks** merge on `ESCALATE` or test tampering | Auto-merges PR when QA=`PASS`, Sec=`PASS`, and `auto-merge: true` |
| **`gated`** | Commits Blueprint to Draft PR, labels `narada:awaiting-blueprint-approval`, pauses until `/narada approve` or Gate #1 Environment approval | **Always blocks** merge on `ESCALATE` or test tampering | Opens ready-for-review PR, labels `narada:awaiting-merge-approval`, merges only on `/narada merge` or Gate #3 approval |

---

## Authentication Backends

1. **Gemini Developer API (Default):** Set `gemini-api-key: ${{ secrets.GEMINI_API_KEY }}` (get a key at https://aistudio.google.com/app/api-keys).
2. **Vertex AI Standard Mode (ADC / Workload Identity Federation):** Authenticate via `google-github-actions/auth@v2` and pass `use-vertex: "true"`, `vertex-project`, and `vertex-location`.
3. **Vertex AI Express Mode:** Pass `use-vertex: "true"` and `vertex-api-key: ${{ secrets.VERTEX_API_KEY }}`.

By default, Narada leaves the model unset so the Google Antigravity SDK selects its default model (`gemini-4-hydrogen`). You can optionally override models globally (`model`) or per stage (`model-architect`, `model-builder`, `model-qa`, `model-security`).

---

## Layer-1 Deterministic Zero-Trust Guardrails

Every Narada stage runs with code-enforced Antigravity SDK `policies` and `@hooks.pre_tool_call_decide` hooks (`src/narada/guardrails.py`):
- Denies destructive shell commands (`rm -rf /|~`, `git push --force/-f/+ref`, `git reset --hard`, `git branch -D`, `chmod 777`, `curl|sh`, `wget|sh`).
- Denies writes to `.env`, `.env.prod`, `*.pem`, `*.key`, `id_rsa`, `id_ed25519` (while allowing `.env.example`).
- Denies writes to frozen paths declared in `frozen-paths` input or target repo's `.narada.yml`.
- Confines file operations to the target repo workspace (`policy.workspace_only()` via `workspaces=[...]`) and enables Antigravity OS command sandboxing (`RunCommandConfig(enable_sandbox=True)`).
- Writes an append-only `audit-log.jsonl` uploaded as a GitHub Actions artifact on every run.

---

## Local Development & Testing

```bash
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/narada list-skills
.venv/bin/ruff check src tests webhook
.venv/bin/pytest -v
```
