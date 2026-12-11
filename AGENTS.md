# AGENTS.md — Narada Repository Guide

Narada is an autonomous 6-step Software Factory SDLC agent powered by the **Google Antigravity Python SDK** (`google-antigravity`) and packaged as a GitHub Action, Reusable Workflow, and Cloud Run Webhook Dispatcher.

## Repository Layout
- `src/narada/` — Core Python package (`cli.py`, `config.py`, `pipeline.py`, `guardrails.py`, `subagents.py`, `schemas.py`, `worktrees.py`, `github_client.py`)
- `skills/` — 8 SDLC Antigravity Skills (`SKILL.md`) loaded via `LocalAgentConfig(skills_paths=...)`
- `agents/` — 5 Specialist PRD Review Sub-Agent personas (`security-analyst`, `compliance-analyst`, `senior-it-architect`, `ux-specialist`, `qa-analyst`)
- `action.yml` — Composite GitHub Action entrypoint (`uses: mohan-the-octocat/narada@v1`)
- `.github/workflows/` — Reusable Workflow (`narada-sdlc.yml`), Webhook `repository_dispatch` runner (`narada-dispatch.yml`), and CI (`ci.yml`)
- `webhook/` — Standalone Cloud Run webhook dispatcher for `"Narada"` label triggers across repos
- `examples/caller-workflows/` — Copy-paste caller workflow templates and `.narada.yml.example`
- `tests/` — Unit and integration test suite (`pytest`)

## Build & Verification Commands
- Install dev dependencies: `uv pip install -e ".[dev]"`
- Run tests: `.venv/bin/pytest -q`
- Lint: `.venv/bin/ruff check src tests webhook`
- Validate config CLI: `.venv/bin/narada list-skills`

## Architectural Invariants
1. **Zero-Context Verification:** Step 04 (`blackbox-qa`) and Step 05 (`sec-reviewer`) MUST ALWAYS run in brand-new `Agent` sessions with zero shared conversation history from Step 03 (`feature-builder`).
2. **Fail-Closed Deterministic Guardrails:** Destructive shell commands, secret files (`.env`, `*.pem`, SSH keys), and target-repo frozen paths are enforced deterministically via Antigravity SDK `policies` + `@hooks.pre_tool_call_decide` — never rely on prompt text alone.
3. **Never Guess Model IDs:** Leave `model=None` unless explicitly configured by caller inputs/env so the Antigravity SDK's default model (`gemini-4-hydrogen`) is used cleanly.
4. **Workspace Containment:** Always scope `LocalAgentConfig(workspaces=[target_repo])` to the target repository while loading Narada's skills via `skills_paths=[NARADA_SKILLS_DIR]`.
