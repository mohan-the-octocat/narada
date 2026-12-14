# AGENTS.md — Narada Repository Guide

Narada is an autonomous 6-step Software Factory SDLC agent powered by the **Google Antigravity Python SDK** (`google-antigravity`) and **GEAP / Vertex AI Model Garden**, packaged as a GitHub Action, Reusable Workflow, and Cloud Run Webhook Dispatcher.

## Repository Layout
- `src/narada/` — Core Python package (`cli.py`, `config.py`, `pipeline.py`, `model_garden.py`, `guardrails.py`, `subagents.py`, `schemas.py`, `worktrees.py`, `github_client.py`)
- `skills/` — 8 SDLC Antigravity Skills (`SKILL.md`) loaded via `LocalAgentConfig(skills_paths=...)`
- `agents/` — 5 Specialist PRD Review Sub-Agent personas (`security-analyst`, `compliance-analyst`, `senior-it-architect`, `ux-specialist`, `qa-analyst`) pinned to `gemini-4-neon`
- `docs/assets/` — Nano Banana end-to-end architecture flow diagram (`narada-end-to-end-flow.jpg`)
- `action.yml` — Composite GitHub Action entrypoint (`uses: mohan-the-octocat/narada@v1`)
- `.github/workflows/` — Reusable Workflow (`narada-sdlc.yml`), Webhook `repository_dispatch` runner (`narada-dispatch.yml`), and CI (`ci.yml`)
- `webhook/` — Standalone Cloud Run webhook dispatcher for `"Narada"` label triggers across repos
- `examples/caller-workflows/` — Copy-paste caller workflow templates and `.narada.yml.example`
- `tests/` — Unit and integration test suite (`pytest`)

## Build & Verification Commands
- Install dev dependencies: `uv pip install -e ".[dev]"`
- Run tests: `.venv/bin/pytest -q`
- Lint: `.venv/bin/ruff check src tests webhook`
- Validate config & pinned models: `.venv/bin/narada check-config --skip-auth-check`

## Architectural Invariants
1. **Zero-Context Verification:** Step 04 (`blackbox-qa`) and Step 05 (`sec-reviewer`) MUST ALWAYS run in brand-new `Agent` sessions with zero shared conversation history from Step 03 (`feature-builder`).
2. **Fail-Closed Dual-Sandbox Quorum:** Step 05 (`sec-reviewer`) and Step 06 (`release-integrator`) run two concurrent independent reviewers in two separate isolated sandboxes (detached read-only Git worktrees + distinct `app_data_dir`s) using two different models (default 1P `gemini-4-carbon` + `gemini-4-neon`; optional GEAP Model Garden `vertex_anthropic`/`vertex_openapi`). Either reviewer escalating/blocking halts merge.
3. **Fail-Closed Deterministic Guardrails:** Destructive shell commands, secret files (`.env`, `*.pem`, SSH keys), and target-repo frozen paths are enforced deterministically via Antigravity SDK `policies` + `@hooks.pre_tool_call_decide`.
4. **Live Step-by-Step Issue Telemetry:** Commit and push artifacts before posting each step's GitHub Issue update so every `blob/<commit_sha>/<path>` link resolves immediately without 404.
5. **Explicit `model_key` Resolution:** Always pass `model_key` to `build_stage_agent_config()` so dynamic stage IDs (`feature_builder_<slug>`, `blackbox_qa_attempt_<n>`) resolve against curated Gemini 4 pins.
6. **Workspace Containment:** Scope `LocalAgentConfig(workspaces=[target_repo])` to the target repository while loading Narada's skills via `skills_paths=[NARADA_SKILLS_DIR]`.
