---
name: repo-architect
description: Maps target repository structure, languages, service boundaries, build/test commands, AGENTS.md rules, and frozen paths into a concise repo context map before blueprint authoring.
---

# repo-architect — Step 01: Wire the Factory Floor

Orient the SDLC factory to the target repository so every downstream agent starts with exact knowledge of the codebase, commands, and safety boundaries.

## Workflow
1. **Inspect Repo Conventions:** Read root `AGENTS.md`, `README.md`, `.narada.yml`, `.agents/hooks.json`, and top-level manifests (`pyproject.toml`, `package.json`, `go.mod`, `pom.xml`, `Cargo.toml`, `docker-compose.yml`, `Makefile`, `.github/workflows/`).
2. **Map Architecture & Boundaries:** Identify modules/services, entry points, data stores, shared auth/API contracts, and any frozen/legacy paths that must not be edited without explicit security approval.
3. **Discover Verification Commands:** Record the exact commands to build, lint, and run unit/integration tests in this repository. Never invent commands — verify config files directly.
4. **Emit Repo Map Artifact:** Write a crisp markdown report to the assigned `01-repo-map.md` path containing:
   - Tech stack & package layout
   - Module/service boundaries & contracts
   - Exact build, lint, and test commands
   - Existing `AGENTS.md` / `.agents/` rules and frozen paths
   - Risks or constraints relevant to the target GitHub Issue
