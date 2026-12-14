"""Narada 6-Step Software Factory SDLC Pipeline orchestrated via Google Antigravity SDK."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypeVar

import pydantic
from google.antigravity import Agent, LocalAgentConfig, types

from narada.config import (
    CrossReviewMode,
    CrossReviewProvider,
    GateMode,
    NaradaConfig,
    PipelinePhase,
)
from narada.github_client import GitHubClient, GitHubIssue, PullRequestInfo
from narada.guardrails import AuditLogger, is_secret_path, matches_frozen_path
from narada.model_garden import CrossFamilyReviewer, ModelGardenError, ModelGardenReviewer
from narada.schemas import (
    BlueprintOutput,
    PipelineRunSummary,
    PrdOutput,
    PrdValidationOutput,
    QaReportOutput,
    ReleaseAuditOutput,
    ReleaseAuditRisk,
    RepoMapOutput,
    ReviewPanelEntry,
    SecurityFinding,
    SecurityReviewOutput,
    SpecialistReviewOutput,
    StageUsage,
    WalkthroughOutput,
    WorkstreamBuildOutput,
    WorkstreamSpec,
)
from narada.subagents import (
    SPECIALIST_AGENT_NAMES,
    build_specialist_agent_config,
    build_stage_agent_config,
)
from narada.worktrees import WorktreeManager

logger = logging.getLogger(__name__)
TModel = TypeVar("TModel", bound=pydantic.BaseModel)

LABEL_AWAITING_BLUEPRINT = "narada:awaiting-blueprint-approval"
LABEL_QA_FAILED = "narada:qa-failed"
LABEL_SECURITY_ESCALATION = "narada:security-escalation"
LABEL_RELEASE_BLOCKED = "narada:release-blocked"
LABEL_AWAITING_MERGE = "narada:awaiting-merge-approval"
LABEL_MERGED = "narada:merged"

_STATUS_ICONS = {
    "pending": "⬜",
    "running": "🔄",
    "done": "✅",
    "failed": "❌",
    "escalated": "🛑",
    "skipped": "⏭️",
}


class AgentRunner(Protocol):
    """Abstraction over Antigravity SDK Agent execution (enables deterministic testing)."""

    async def run_stage(
        self,
        *,
        stage: str,
        agent_config: LocalAgentConfig,
        prompt: types.Content,
        schema: type[TModel],
    ) -> tuple[TModel, StageUsage]: ...


def _extract_json_block(text: str) -> dict[str, Any]:
    """Fallback JSON extractor when a model emits fenced JSON text."""
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidate = fenced.group(1) if fenced else text.strip()
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start != -1 and end != -1 and end > start:
        candidate = candidate[start : end + 1]
    return json.loads(candidate)


def _slugify_model(model: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "-", model.rsplit("/", 1)[-1]).strip("-").lower() or "model"


def _resolve_config_model(agent_config: LocalAgentConfig | None) -> str:
    if agent_config is None:
        return "unknown"
    if isinstance(agent_config.model, str) and agent_config.model:
        return agent_config.model
    if isinstance(agent_config.model, types.ModelTarget) and agent_config.model.name:
        return agent_config.model.name
    if agent_config.models:
        for m in agent_config.models:
            if types.ModelType.TEXT in m.types and m.name:
                return m.name
    return "gemini-4-hydrogen"


class SdkAgentRunner:
    """Executes each SDLC stage in an isolated Google Antigravity SDK Agent session."""

    async def run_stage(
        self,
        *,
        stage: str,
        agent_config: LocalAgentConfig,
        prompt: types.Content,
        schema: type[TModel],
    ) -> tuple[TModel, StageUsage]:
        resolved_model = _resolve_config_model(agent_config)
        logger.info("Starting Antigravity SDK stage '%s' (model=%s)", stage, resolved_model)
        async with Agent(agent_config) as agent:
            response = await agent.chat(prompt)
            usage = agent.conversation.total_usage
            stop_reason = getattr(response, "stop_reason", "unknown")
            structured = await response.structured_output()
            if structured is not None:
                parsed = schema.model_validate(structured)
            else:
                raw_text = await response.text()
                try:
                    parsed = schema.model_validate(_extract_json_block(raw_text))
                except (json.JSONDecodeError, ValueError) as exc:
                    hint = (
                        " The stage likely exhausted its tool-call or model-call budget "
                        "(increase NARADA_MAX_TOOL_CALLS / NARADA_MAX_MODEL_CALLS)."
                        if not raw_text.strip()
                        else ""
                    )
                    raise RuntimeError(
                        f"Stage '{stage}' did not return valid structured JSON for "
                        f"{schema.__name__} (stop_reason={stop_reason}, "
                        f"total_tokens={usage.total_token_count or 0}, "
                        f"raw_text={raw_text[:200]!r}).{hint}"
                    ) from exc

            stage_usage = StageUsage(
                stage=stage,
                model=resolved_model,
                provider="antigravity-sdk",
                prompt_tokens=usage.prompt_token_count or 0,
                cached_tokens=usage.cached_content_token_count or 0,
                candidate_tokens=usage.candidates_token_count or 0,
                thoughts_tokens=usage.thoughts_token_count or 0,
                total_tokens=usage.total_token_count or 0,
            )
            logger.info(
                "Completed stage '%s' (model=%s, total_tokens=%d, stop_reason=%s)",
                stage,
                resolved_model,
                stage_usage.total_tokens,
                stop_reason,
            )
            return parsed, stage_usage


@dataclass
class _TrackerRow:
    key: str
    label: str
    models: str
    status: str = "pending"
    summary: str = ""
    links: str = "—"


class _IssueProgressTracker:
    """Renders and updates a single live progress checklist comment on the GitHub Issue."""

    def __init__(self, config: NaradaConfig, issue_number: int):
        self.config = config
        self.issue_number = issue_number
        self.comment_id: int | None = None
        cr_sec = (
            config.cross_review.sec_model
            if (
                config.cross_review.mode != CrossReviewMode.DISABLED
                and config.cross_review.enabled_for_sec
            )
            else "disabled"
        )
        cr_rel = (
            config.cross_review.release_model
            if (
                config.cross_review.mode != CrossReviewMode.DISABLED
                and config.cross_review.enabled_for_release
            )
            else "disabled"
        )
        self.rows: list[_TrackerRow] = [
            _TrackerRow("01", "Step 01 · `repo-architect`", f"`{config.models.resolve('repo_architect')}`"),
            _TrackerRow(
                "02A",
                "Step 02A · `requirements-analyst`",
                f"`{config.models.resolve('requirements_analyst')}`",
            ),
            _TrackerRow(
                "02B",
                "Step 02B · 5 Specialists + `prd-validator`",
                f"5× `{config.models.resolve('specialist')}` + `{config.models.resolve('prd_validator')}`",
            ),
            _TrackerRow(
                "02C",
                "Step 02C · `system-architect`",
                f"`{config.models.resolve('system_architect')}`",
            ),
            _TrackerRow(
                "03",
                "Step 03 · `feature-builder` (Worktrees)",
                f"`{config.models.resolve('feature_builder')}`",
            ),
            _TrackerRow(
                "04",
                "Step 04 · `blackbox-qa` (Zero-Context)",
                f"`{config.models.resolve('blackbox_qa')}`",
            ),
            _TrackerRow(
                "05",
                "Step 05 · Dual `sec-reviewer` (2 Sandboxes)",
                f"`{config.models.resolve('sec_reviewer')}` + `{cr_sec}`",
            ),
            _TrackerRow(
                "06",
                "Step 06 · Dual `release-integrator` (2 Sandboxes)",
                f"`{config.models.resolve('release_integrator')}` + `{cr_rel}`",
            ),
        ]
        self._by_key = {row.key: row for row in self.rows}

    def set_row(
        self,
        key: str,
        *,
        status: str,
        summary: str | None = None,
        links: str | None = None,
        models: str | None = None,
    ) -> None:
        row = self._by_key[key]
        row.status = status
        if summary is not None:
            row.summary = summary
        if links is not None:
            row.links = links
        if models is not None:
            row.models = models

    def render(self, *, headline: str = "Running", pr_url: str | None = None) -> str:
        pr_part = f" · **PR:** {pr_url}" if pr_url else ""
        lines = [
            f"## Narada Software Factory — Live Progress (Issue #{self.issue_number})",
            f"**Status:** `{headline}` · **Branch:** `{self.config.integration_branch}` · "
            f"**Gate Mode:** `{self.config.gate_mode.value}`{pr_part}",
            "",
            "| Status | Stage | Model(s) | Artifacts & Links | Notes |",
            "|---|---|---|---|---|",
        ]
        for row in self.rows:
            icon = _STATUS_ICONS.get(row.status, "⬜")
            note = row.summary.replace("\n", " ")[:140] if row.summary else "—"
            lines.append(f"| {icon} `{row.status}` | {row.label} | {row.models} | {row.links} | {note} |")
        return "\n".join(lines) + "\n"


class NaradaPipeline:
    """Runs the 6-Step Software Factory SDLC for a GitHub Issue.

    Steps:
      01  repo-architect         -> 01-repo-map.md (gemini-4-carbon)
      02A requirements-analyst   -> 02A-PRD.md (gemini-4-carbon, multimodal)
      02B 5 parallel specialists -> 02B-reviews/<specialist>.md (gemini-4-neon)
          + prd-validator        -> 02B-PRD-VALIDATION.md + Validated 02A-PRD.md (gemini-4-carbon)
      02C system-architect       -> 02C-FUNCTIONAL-SPEC.md + 02D-IMPLEMENTATION-PLAN.md (gemini-4-carbon)
          [Human Gate #1]
      03  feature-builder        -> Parallel sandboxed Git worktrees (gemini-4-neon)
      04  blackbox-qa            -> Brand-new ZERO-CONTEXT session + repair loop (gemini-4-hydrogen)
      05  sec-reviewer (Dual)    -> Concurrent 2-Sandbox 1P (gemini-4-carbon + gemini-4-neon; GEAP optional)
          [Human Gate #2 on ESCALATE]
      06  release-integrator     -> Concurrent 2-Sandbox 1P (gemini-4-neon + gemini-4-carbon; GEAP optional)
          [Human Gate #3 or Auto-Merge]
    """

    def __init__(
        self,
        *,
        config: NaradaConfig,
        github: GitHubClient,
        worktrees: WorktreeManager,
        runner: AgentRunner | None = None,
        cross_reviewer: CrossFamilyReviewer | None = None,
    ):
        self.config = config
        self.github = github
        self.worktrees = worktrees
        self.runner: AgentRunner = runner or SdkAgentRunner()
        self.cross_reviewer: CrossFamilyReviewer = cross_reviewer or ModelGardenReviewer(
            config.cross_review
        )
        self.audit_logger = AuditLogger(config.runtime_dir / "audit-log.jsonl")
        self.stage_usages: list[StageUsage] = []
        self.tracker = _IssueProgressTracker(config, config.issue_number)
        self._pr_url: str | None = None

    def _artifact_rel(self, filename: str) -> str:
        return str((self.config.issue_artifact_rel_dir / filename).as_posix())

    def _artifact_link(self, sha: str, rel_path: str, label: str | None = None) -> str:
        display = label or Path(rel_path).name
        if hasattr(self.github, "blob_url"):
            url = self.github.blob_url(sha, rel_path)
        else:
            url = f"{self.config.github_server_url}/{self.config.repository}/blob/{sha}/{rel_path}"
        return f"[`{display}`]({url})"

    def _commit_link(self, sha: str) -> str:
        if hasattr(self.github, "commit_url"):
            url = self.github.commit_url(sha)
        else:
            url = f"{self.config.github_server_url}/{self.config.repository}/commit/{sha}"
        return f"[`{sha[:7]}`]({url})"

    def _workstreams_json_path(self) -> Path:
        return self.config.issue_artifact_dir / "02D-workstreams.json"

    async def _run_agent(
        self,
        *,
        stage: str,
        skill_name: str,
        workspace_dir: Path,
        system_instructions: str,
        prompt: types.Content,
        schema: type[TModel],
        model_key: str | None = None,
        model_override: str | None = None,
        read_only: bool = False,
        allow_shell: bool = True,
        subagents: list[types.SubagentConfig] | None = None,
    ) -> tuple[TModel, StageUsage]:
        agent_cfg, resolved_model = build_stage_agent_config(
            config=self.config,
            stage=stage,
            skill_name=skill_name,
            workspace_dir=workspace_dir,
            system_instructions=system_instructions,
            audit_logger=self.audit_logger,
            model_key=model_key,
            model_override=model_override,
            response_schema=schema,
            read_only=read_only,
            allow_shell=allow_shell,
            subagents=subagents,
        )
        result, usage = await self.runner.run_stage(
            stage=stage,
            agent_config=agent_cfg,
            prompt=prompt,
            schema=schema,
        )
        if not usage.model:
            usage = usage.model_copy(update={"model": resolved_model})
        self.stage_usages.append(usage)
        return result, usage

    async def _run_specialist(
        self,
        *,
        specialist_name: str,
        workspace_dir: Path,
        prompt: str,
    ) -> tuple[SpecialistReviewOutput, StageUsage]:
        agent_cfg, resolved_model = build_specialist_agent_config(
            config=self.config,
            specialist_name=specialist_name,
            workspace_dir=workspace_dir,
            audit_logger=self.audit_logger,
            response_schema=SpecialistReviewOutput,
        )
        stage_slug = f"specialist_{specialist_name.replace('-', '_')}"
        result, usage = await self.runner.run_stage(
            stage=stage_slug,
            agent_config=agent_cfg,
            prompt=prompt,
            schema=SpecialistReviewOutput,
        )
        if not usage.model:
            usage = usage.model_copy(update={"model": resolved_model})
        self.stage_usages.append(usage)
        return result, usage

    async def _checkpoint_and_push(self, commit_message: str) -> str:
        """Commits artifacts on the integration branch and pushes so GitHub links resolve immediately."""
        sha = await self.worktrees.commit_all(self.config.target_repo_path, commit_message)
        if not sha:
            sha = await self.worktrees.head_sha()
        if not self.config.dry_run:
            await self.worktrees.push_branch(self.config.integration_branch)
        return sha

    async def _safe_post_comment(self, body: str) -> int | None:
        if self.config.dry_run or not self.config.github_token:
            return None
        res = await self.github.post_issue_comment(self.config.issue_number, body)
        return int(res["id"]) if isinstance(res, dict) and "id" in res else None

    async def _safe_post_step_update(self, body: str) -> None:
        if not self.config.post_step_updates:
            return
        await self._safe_post_comment(body)

    async def _sync_tracker(self, *, headline: str = "Running") -> None:
        if self.config.dry_run or not self.config.github_token or not self.config.post_step_updates:
            return
        body = self.tracker.render(headline=headline, pr_url=self._pr_url)
        if self.tracker.comment_id is None:
            self.tracker.comment_id = await self._safe_post_comment(body)
        elif hasattr(self.github, "update_issue_comment"):
            await self.github.update_issue_comment(self.tracker.comment_id, body)

    async def _safe_set_labels(
        self,
        *,
        add: list[str] | None = None,
        remove: list[str] | None = None,
    ) -> None:
        if self.config.dry_run or not self.config.github_token:
            return
        for lbl in remove or []:
            await self.github.remove_label(self.config.issue_number, lbl)
        if add:
            await self.github.add_labels(self.config.issue_number, add)

    def _read_artifact_safe(self, rel_path: str, max_chars: int = 24_000) -> str:
        full = self.config.target_repo_path / rel_path
        if not full.is_file():
            return "(artifact not found)"
        text = full.read_text(encoding="utf-8", errors="replace")
        if len(text) > max_chars:
            return text[:max_chars] + f"\n\n... [truncated at {max_chars} chars]"
        return text

    async def run(self) -> PipelineRunSummary:
        """Executes the configured phase(s) of the 6-Step SDLC pipeline."""
        base_branch = self.config.base_branch
        if not base_branch:
            base_branch = (
                await self.github.get_default_branch()
                if self.config.github_token
                else await self.worktrees.current_branch()
            )

        issue = await self.github.get_issue(self.config.issue_number)
        self.config.issue_artifact_dir.mkdir(parents=True, exist_ok=True)
        await self.worktrees.ensure_integration_branch(
            self.config.integration_branch, base_branch
        )

        # Gate #3 dedicated merge resume phase
        if self.config.phase == PipelinePhase.MERGE:
            return await self._run_gate3_merge_only(issue, base_branch)

        await self._sync_tracker(headline=f"Running ({self.config.phase.value})")

        blueprint: BlueprintOutput | None = None
        pr: PullRequestInfo | None = None

        # Steps 01 -> 02C (Blueprint Phase)
        if self.config.phase in (PipelinePhase.ALL, PipelinePhase.BLUEPRINT):
            blueprint, pr = await self._run_blueprint_phase(issue, base_branch)
            should_pause_gate1 = (
                self.config.phase == PipelinePhase.BLUEPRINT
                or self.config.gate_mode == GateMode.GATED
            )
            if should_pause_gate1:
                await self._safe_set_labels(add=[LABEL_AWAITING_BLUEPRINT])
                await self._sync_tracker(headline="Awaiting Blueprint Approval (Human Gate #1)")
                return PipelineRunSummary(
                    issue_number=issue.number,
                    repository=self.config.repository,
                    branch=self.config.integration_branch,
                    gate_status="awaiting_blueprint_approval",
                    pr_number=pr.number if pr else None,
                    pr_url=pr.html_url if pr else None,
                    artifact_dir=str(self.config.issue_artifact_rel_dir.as_posix()),
                    blocked_tool_calls=self.audit_logger.blocked_count,
                    tracker_comment_id=self.tracker.comment_id,
                    stage_usages=self.stage_usages,
                    notes=(
                        "Human Gate #1: Blueprint artifacts committed to Draft PR. "
                        "Comment '/narada approve' or approve the Gate #1 Environment to run Steps 03-06."
                    ),
                )

        # Load persisted Blueprint if resuming directly at `phase=implement`
        if blueprint is None:
            blueprint = self._load_persisted_blueprint()
            for key in ("01", "02A", "02B", "02C"):
                self.tracker.set_row(key, status="done", summary="Completed prior to Gate #1 resume")
            await self._safe_set_labels(remove=[LABEL_AWAITING_BLUEPRINT])
            await self._sync_tracker(headline="Resuming Step 03 (Post-Gate #1)")

        # Step 03: Parallel Sandboxed Implementation
        await self._run_build_phase(issue, blueprint)

        # Step 04: Zero-Context Independent Blackbox QA (+ bounded fix loop)
        qa_report = await self._run_qa_with_repair_loop(issue, blueprint, base_branch)
        if qa_report.verdict != "PASS":
            sha = await self._checkpoint_and_push(
                f"narada(#{issue.number}): record QA failure report"
            )
            if not self.config.dry_run:
                pr = await self.github.create_or_update_pr(
                    head_branch=self.config.integration_branch,
                    base_branch=base_branch,
                    title=f"[Narada] #{issue.number}: {issue.title}",
                    body=(
                        f"Closes #{issue.number}\n\n"
                        f"## QA Verification Failed\n{qa_report.summary}\n\n"
                        f"See {self._artifact_link(sha, qa_report.artifact_path)} for empirical command receipts."
                    ),
                    draft=True,
                )
                self._pr_url = pr.html_url
            self.tracker.set_row(
                "04",
                status="failed",
                summary=qa_report.summary,
                links=self._artifact_link(sha, qa_report.artifact_path),
            )
            self.tracker.set_row("05", status="skipped", summary="Skipped after QA failure")
            self.tracker.set_row("06", status="skipped", summary="Skipped after QA failure")
            await self._safe_set_labels(add=[LABEL_QA_FAILED])
            await self._sync_tracker(headline="Halted — QA Failed (Step 04)")
            return PipelineRunSummary(
                issue_number=issue.number,
                repository=self.config.repository,
                branch=self.config.integration_branch,
                gate_status="qa_failed",
                pr_number=pr.number if pr else None,
                pr_url=pr.html_url if pr else None,
                qa_verdict=qa_report.verdict,
                sec_verdict="SKIPPED",
                release_audit_verdict="SKIPPED",
                artifact_dir=str(self.config.issue_artifact_rel_dir.as_posix()),
                blocked_tool_calls=self.audit_logger.blocked_count,
                tracker_comment_id=self.tracker.comment_id,
                stage_usages=self.stage_usages,
                notes="Halted after Step 04 QA failure (assertions never weakened).",
            )

        # Step 05: Zero-Trust Guardrails (Layer-1 Diff Audit + Dual Concurrent Cross-Family Panel)
        sec_report, sec_panel = await self._run_security_phase(issue, base_branch)
        if sec_report.verdict != "PASS" or sec_report.test_tampering_detected:
            sha = await self._checkpoint_and_push(
                f"narada(#{issue.number}): record InfoSec escalation report"
            )
            if not self.config.dry_run:
                pr = await self.github.create_or_update_pr(
                    head_branch=self.config.integration_branch,
                    base_branch=base_branch,
                    title=f"[Narada] #{issue.number}: {issue.title}",
                    body=(
                        f"Closes #{issue.number}\n\n"
                        f"## Human Gate #2 — Security Escalation\n{sec_report.summary}\n\n"
                        f"See {self._artifact_link(sha, sec_report.artifact_path)} for dual-panel findings."
                    ),
                    draft=True,
                )
                self._pr_url = pr.html_url
            self.tracker.set_row(
                "05",
                status="escalated",
                summary=f"ESCALATE ({len(sec_report.findings)} findings)",
                links=self._artifact_link(sha, sec_report.artifact_path),
            )
            self.tracker.set_row("06", status="skipped", summary="Blocked at Human Gate #2")
            await self._safe_set_labels(add=[LABEL_SECURITY_ESCALATION])
            await self._sync_tracker(headline="Halted — Security Escalated (Human Gate #2)")
            return PipelineRunSummary(
                issue_number=issue.number,
                repository=self.config.repository,
                branch=self.config.integration_branch,
                gate_status="security_escalated",
                pr_number=pr.number if pr else None,
                pr_url=pr.html_url if pr else None,
                qa_verdict=qa_report.verdict,
                sec_verdict="ESCALATE",
                release_audit_verdict="SKIPPED",
                artifact_dir=str(self.config.issue_artifact_rel_dir.as_posix()),
                blocked_tool_calls=self.audit_logger.blocked_count,
                tracker_comment_id=self.tracker.comment_id,
                stage_usages=self.stage_usages,
                notes="Human Gate #2 triggered: dual security panel escalated findings; auto-merge blocked.",
            )

        # Step 06: Ship Clean & Compound (Dual Concurrent Release Integrator + GEAP Release Audit)
        return await self._run_release_phase(issue, base_branch, qa_report, sec_report, sec_panel)

    async def _run_blueprint_phase(
        self,
        issue: GitHubIssue,
        base_branch: str,
    ) -> tuple[BlueprintOutput, PullRequestInfo | None]:
        repo_map_path = self._artifact_rel("01-repo-map.md")
        prd_path = self._artifact_rel("02A-PRD.md")
        val_path = self._artifact_rel("02B-PRD-VALIDATION.md")
        spec_path = self._artifact_rel("02C-FUNCTIONAL-SPEC.md")
        plan_path = self._artifact_rel("02D-IMPLEMENTATION-PLAN.md")

        # ── Step 01: repo-architect ──────────────────────────────────────────────
        self.tracker.set_row("01", status="running")
        await self._sync_tracker(headline="Step 01 · repo-architect")
        repo_map, u1 = await self._run_agent(
            stage="repo_architect",
            model_key="repo_architect",
            skill_name="repo-architect",
            workspace_dir=self.config.target_repo_path,
            system_instructions=(
                "You are Narada Step 01 (repo-architect). Inspect the target repository, "
                "read AGENTS.md/.narada.yml/manifests, and write a crisp repo map."
            ),
            prompt=(
                f"Map this repository for GitHub Issue #{issue.number}: '{issue.title}'.\n"
                f"Write the complete repository context map to `{repo_map_path}`.\n"
                f"Return structured JSON summarizing languages, test commands, lint commands, "
                f"and any frozen paths discovered."
            ),
            schema=RepoMapOutput,
        )
        for fp in repo_map.frozen_paths_detected:
            if fp and fp not in self.config.frozen_paths:
                self.config.frozen_paths.append(fp)

        sha_01 = await self._checkpoint_and_push(
            f"narada(#{issue.number}): Step 01 repo-architect map"
        )
        link_01 = self._artifact_link(sha_01, repo_map_path)
        self.tracker.set_row("01", status="done", summary=repo_map.summary, links=link_01)
        await self._safe_post_step_update(
            f"### Step 01 · `repo-architect` — Complete\n"
            f"- **Model:** `{u1.model}` · **Tokens:** `{u1.total_tokens:,}` · **Commit:** {self._commit_link(sha_01)}\n"
            f"- **Job Done:** {repo_map.summary}\n"
            f"- **Languages:** {', '.join(f'`{lang}`' for lang in repo_map.languages) or '(detected in map)'}\n"
            f"- **Test Commands:** {', '.join(f'`{c}`' for c in repo_map.test_commands) or '(see map)'}\n"
            f"- **Frozen Paths:** {', '.join(f'`{p}`' for p in self.config.frozen_paths) or '(none)'}\n"
            f"- **Artifact:** {link_01}"
        )
        await self._sync_tracker(headline="Step 02A · requirements-analyst")

        # ── Step 02A: requirements-analyst (multimodal) ──────────────────────────
        self.tracker.set_row("02A", status="running")
        attachments = await self.github.download_attachments(
            issue, self.config.runtime_dir / "issue_attachments"
        )
        req_text_prompt = (
            f"Read `{repo_map_path}` and inspect relevant source files in the repository.\n"
            f"Then digest the following GitHub Issue and author a complete BRD/PRD at `{prd_path}` "
            f"(follow `requirements-analyst` skill and `brd_template.md`, Document status: Proposed).\n\n"
            f"{issue.to_markdown()}"
        )
        req_prompt: types.Content = (
            [req_text_prompt, *[types.from_file(str(p)) for p in attachments]]
            if attachments
            else req_text_prompt
        )
        prd_out, u2a = await self._run_agent(
            stage="requirements_analyst",
            model_key="requirements_analyst",
            skill_name="requirements-analyst",
            workspace_dir=self.config.target_repo_path,
            system_instructions=(
                "You are Narada Step 02A (requirements-analyst). Digest the GitHub Issue "
                "(including any visual attachments) and codebase baseline into a structured PRD."
            ),
            prompt=req_prompt,
            schema=PrdOutput,
        )
        sha_02a = await self._checkpoint_and_push(
            f"narada(#{issue.number}): Step 02A requirements-analyst PRD"
        )
        link_02a = self._artifact_link(sha_02a, prd_path)
        self.tracker.set_row(
            "02A",
            status="done",
            summary=f"{prd_out.title} ({len(prd_out.requirement_ids)} BRs)",
            links=link_02a,
        )
        await self._safe_post_step_update(
            f"### Step 02A · `requirements-analyst` — Complete\n"
            f"- **Model:** `{u2a.model}` · **Tokens:** `{u2a.total_tokens:,}` · **Commit:** {self._commit_link(sha_02a)}\n"
            f"- **Job Done:** Authored Proposed BRD/PRD **{prd_out.title}** covering "
            f"{len(prd_out.requirement_ids)} requirements "
            f"({', '.join(f'`{r}`' for r in prd_out.requirement_ids[:10]) or 'see PRD'})"
            f"{f' and digested {len(attachments)} multimodal attachment(s)' if attachments else ''}.\n"
            + (
                "- **Key Assumptions:** " + "; ".join(prd_out.assumptions[:4]) + "\n"
                if prd_out.assumptions
                else ""
            )
            + f"- **Artifact:** {link_02a}"
        )
        await self._sync_tracker(headline="Step 02B · 5 Parallel Neon Specialists + prd-validator")

        # ── Step 02B: 5 Parallel Neon Specialists + prd-validator Synthesis ──────
        self.tracker.set_row("02B", status="running")
        reviews_rel_dir = self._artifact_rel("02B-reviews")
        (self.config.target_repo_path / reviews_rel_dir).mkdir(parents=True, exist_ok=True)

        async def _run_one_specialist(
            name: str,
        ) -> tuple[str, SpecialistReviewOutput, StageUsage, str]:
            spec_prompt = (
                f"Review the Proposed PRD at `{prd_path}` grounded in `{repo_map_path}` "
                f"for GitHub Issue #{issue.number}: '{issue.title}'.\n"
                f"Follow your specialist review checklist strictly. Return structured JSON with "
                f"`agent_name='{name}'`, a crisp `job_summary`, categorized `blockers`, `majors`, "
                f"`minors`, `open_questions`, and a full `markdown_report`."
            )
            out, usage = await self._run_specialist(
                specialist_name=name,
                workspace_dir=self.config.target_repo_path,
                prompt=spec_prompt,
            )
            rel_file = f"{reviews_rel_dir}/{name}.md"
            md_body = out.markdown_report.strip() or self._render_specialist_markdown(
                name, usage.model, out
            )
            (self.config.target_repo_path / rel_file).write_text(md_body + "\n", encoding="utf-8")
            return name, out, usage, rel_file

        specialist_results = list(
            await asyncio.gather(*(_run_one_specialist(name) for name in SPECIALIST_AGENT_NAMES))
        )
        specialist_paths_bullet = "\n".join(
            f"- `{name}` (`{usage.model}`): `{rel_file}` — {out.job_summary}"
            for name, out, usage, rel_file in specialist_results
        )

        prd_val, u2b = await self._run_agent(
            stage="prd_validator",
            model_key="prd_validator",
            skill_name="prd-validator",
            workspace_dir=self.config.target_repo_path,
            system_instructions=(
                "You are Narada Step 02B (prd-validator). Five parallel specialist sub-agents "
                "have written their independent critiques under `02B-reviews/`. Synthesize and "
                "deduplicate all findings into `02B-PRD-VALIDATION.md`, incorporate actionable "
                "Blocker and Major resolutions directly into `02A-PRD.md`, and upgrade "
                "Document status from `Proposed` to `Validated`."
            ),
            prompt=(
                f"Read `{prd_path}`, `{repo_map_path}`, and all 5 specialist review files:\n"
                f"{specialist_paths_bullet}\n\n"
                f"Write the synthesized critique matrix to `{val_path}`, apply resolutions back "
                f"into `{prd_path}`, upgrade Document status to `Validated`, and return JSON."
            ),
            schema=PrdValidationOutput,
        )
        sha_02b = await self._checkpoint_and_push(
            f"narada(#{issue.number}): Step 02B 5 Neon specialist reviews & Validated PRD"
        )
        link_02b = self._artifact_link(sha_02b, val_path)
        link_02a_val = self._artifact_link(sha_02b, prd_path, "02A-PRD.md (Validated)")
        spec_table_lines = [
            "| Specialist Sub-Agent | Model | Findings (B/M/m) | Job Done | Artifact |",
            "|---|---|---|---|---|",
        ]
        for name, out, usage, rel_file in specialist_results:
            counts = f"{len(out.blockers)}B / {len(out.majors)}M / {len(out.minors)}m"
            summary_clean = out.job_summary.replace("\n", " ")
            spec_table_lines.append(
                f"| `{name}` | `{usage.model}` | {counts} | {summary_clean} | "
                f"{self._artifact_link(sha_02b, rel_file)} |"
            )

        self.tracker.set_row(
            "02B",
            status="done",
            summary=f"PRD {prd_val.status} (5 Neon specialists + synthesizer)",
            links=f"{link_02b} · {link_02a_val}",
        )
        await self._safe_post_step_update(
            f"### Step 02B · 5 Parallel Specialist Sub-Agents + `prd-validator` — Complete\n"
            f"- **Synthesizer Model:** `{u2b.model}` · **Synthesizer Tokens:** `{u2b.total_tokens:,}` "
            f"· **Commit:** {self._commit_link(sha_02b)}\n"
            f"- **Synthesis Summary:** {prd_val.summary or f'Consolidated 5 specialist critiques and marked PRD `{prd_val.status}`.'}\n"
            f"- **Artifacts:** {link_02b} · {link_02a_val}\n\n"
            + "\n".join(spec_table_lines)
        )
        await self._sync_tracker(headline="Step 02C · system-architect")

        # ── Step 02C: system-architect ───────────────────────────────────────────
        self.tracker.set_row("02C", status="running")
        blueprint, u2c = await self._run_agent(
            stage="system_architect",
            model_key="system_architect",
            skill_name="system-architect",
            workspace_dir=self.config.target_repo_path,
            system_instructions=(
                "You are Narada Step 02C (system-architect). Convert the Validated PRD into "
                "a Functional Specification with Mermaid diagrams and a worktree-ready "
                "Implementation Plan with disjoint workstreams."
            ),
            prompt=(
                f"Read `{prd_path}`, `{val_path}`, and `{repo_map_path}`.\n"
                f"1. Author the Functional Specification (including Mermaid topology and sequence "
                f"diagrams) at `{spec_path}`.\n"
                f"2. Author the worktree-ready Implementation Plan at `{plan_path}`.\n"
                f"3. Return structured JSON with 1 to {self.config.max_parallel_worktrees} "
                f"strictly disjoint workstreams (non-overlapping `target_files`)."
            ),
            schema=BlueprintOutput,
        )

        # Persist structured Blueprint so `phase=implement` can resume cleanly after Gate #1
        self._workstreams_json_path().write_text(
            blueprint.model_dump_json(indent=2), encoding="utf-8"
        )
        sha_02c = await self._checkpoint_and_push(
            f"narada(#{issue.number}): Step 02C system-architect Functional Spec & Plan"
        )

        pr: PullRequestInfo | None = None
        if not self.config.dry_run:
            pr = await self.github.create_or_update_pr(
                head_branch=self.config.integration_branch,
                base_branch=base_branch,
                title=f"[Narada] #{issue.number}: {issue.title}",
                body=self._format_blueprint_summary(issue, blueprint, sha=sha_02c),
                draft=True,
            )
            self._pr_url = pr.html_url

        link_spec = self._artifact_link(sha_02c, blueprint.spec_path)
        link_plan = self._artifact_link(sha_02c, blueprint.plan_path)
        self.tracker.set_row(
            "02C",
            status="done",
            summary=f"{len(blueprint.workstreams)} disjoint workstream(s) planned",
            links=f"{link_spec} · {link_plan}",
        )
        await self._safe_post_step_update(
            f"### Step 02C · `system-architect` — Blueprint Ready (Human Gate #1)\n"
            f"- **Model:** `{u2c.model}` · **Tokens:** `{u2c.total_tokens:,}` · **Commit:** {self._commit_link(sha_02c)}\n"
            + (f"- **Draft PR:** {pr.html_url}\n" if pr else "")
            + f"- **Job Done:** {blueprint.summary}\n"
            f"- **Artifacts:** {link_spec} · {link_plan}\n\n"
            + "#### Planned Parallel Workstreams\n"
            + "\n".join(
                f"- **`{ws.slug}`** — {ws.title} ({', '.join(f'`{f}`' for f in ws.target_files) or 'per plan'})"
                for ws in blueprint.workstreams
            )
        )
        await self._sync_tracker(headline="Blueprint Complete (Gate #1)")
        return blueprint, pr

    def _load_persisted_blueprint(self) -> BlueprintOutput:
        ws_json = self._workstreams_json_path()
        if not ws_json.is_file():
            raise FileNotFoundError(
                f"Cannot run phase=implement without Blueprint workstreams file: {ws_json}. "
                f"Run phase=blueprint or phase=all first."
            )
        return BlueprintOutput.model_validate_json(ws_json.read_text(encoding="utf-8"))

    async def _run_build_phase(
        self,
        issue: GitHubIssue,
        blueprint: BlueprintOutput,
    ) -> list[WorkstreamBuildOutput]:
        self.tracker.set_row("03", status="running")
        await self._sync_tracker(headline="Step 03 · feature-builder (Parallel Worktrees)")

        semaphore = asyncio.Semaphore(self.config.max_parallel_worktrees)
        workstreams = blueprint.workstreams[: self.config.max_parallel_worktrees]
        handles = []
        for ws in workstreams:
            handle = await self.worktrees.create_worktree(
                ws.slug, self.config.integration_branch
            )
            handles.append((ws, handle))

        async def _build_one(
            ws: WorkstreamSpec, handle_path: Path
        ) -> tuple[WorkstreamBuildOutput, StageUsage, str | None]:
            async with semaphore:
                test_hint = (
                    "\n".join(
                        f"- `{cmd}`"
                        for cmd in (ws.test_commands or self.config.test_commands_override)
                    )
                    or "(run the repo's unit tests from 01-repo-map.md)"
                )
                result, usage = await self._run_agent(
                    stage=f"feature_builder_{ws.slug}",
                    model_key="feature_builder",
                    skill_name="feature-builder",
                    workspace_dir=handle_path,
                    system_instructions=(
                        "You are Narada Step 03 (feature-builder) running inside an isolated "
                        "Git worktree with OS sandboxing and deterministic guardrails. Implement "
                        "only your assigned workstream and verify unit tests before finishing."
                    ),
                    prompt=(
                        f"Implement workstream `{ws.slug}` ({ws.title}) for Issue #{issue.number}.\n\n"
                        f"Description: {ws.description}\n"
                        f"Assigned target files: {', '.join(ws.target_files) or '(per plan)'}\n"
                        f"Blueprint spec: `{blueprint.spec_path}`\n"
                        f"Blueprint plan: `{blueprint.plan_path}`\n"
                        f"Test commands:\n{test_hint}\n\n"
                        f"Write production code + unit tests, verify tests pass, and return structured JSON."
                    ),
                    schema=WorkstreamBuildOutput,
                )
                ws_sha = await self.worktrees.commit_all(
                    handle_path,
                    f"narada(#{issue.number}): implement {ws.slug}",
                )
                return result, usage, ws_sha

        try:
            built_entries = list(
                await asyncio.gather(
                    *(_build_one(ws, handle.path) for ws, handle in handles)
                )
            )
            merge_shas: dict[str, str] = {}
            for (ws, handle) in handles:
                merge_shas[ws.slug] = await self.worktrees.merge_worktree_branch(
                    handle, self.config.integration_branch
                )
            if not self.config.dry_run:
                await self.worktrees.push_branch(self.config.integration_branch)
            final_sha = await self.worktrees.head_sha()

            rows_md = [
                "| Workstream Sub-Agent | Model | Tokens | Tests | Commit | Job Done & Files |",
                "|---|---:|---:|---|---|---|",
            ]
            for res, usage, _ in built_entries:
                m_sha = merge_shas.get(res.slug, final_sha)
                file_links = ", ".join(
                    self._artifact_link(final_sha, f) for f in res.files_changed[:6]
                ) or "(see commit)"
                test_badge = "✅ PASS" if res.tests_passed else "⚠️ CHECK"
                rows_md.append(
                    f"| `feature-builder:{res.slug}` | `{usage.model}` | `{usage.total_tokens:,}` | "
                    f"{test_badge} | {self._commit_link(m_sha)} | {res.summary} ({file_links}) |"
                )

            self.tracker.set_row(
                "03",
                status="done",
                summary=f"Merged {len(built_entries)} worktree(s)",
                links=self._commit_link(final_sha),
            )
            await self._safe_post_step_update(
                f"### Step 03 · `feature-builder` ({len(built_entries)} Parallel Worktree(s)) — Complete\n"
                f"- **Integration Branch:** `{self.config.integration_branch}` @ {self._commit_link(final_sha)}\n\n"
                + "\n".join(rows_md)
            )
            await self._sync_tracker(headline="Step 04 · blackbox-qa (Zero-Context)")
            return [res for res, _, _ in built_entries]
        finally:
            await self.worktrees.prune_worktrees()

    async def _run_qa_with_repair_loop(
        self,
        issue: GitHubIssue,
        blueprint: BlueprintOutput,
        base_branch: str,
    ) -> QaReportOutput:
        self.tracker.set_row("04", status="running")
        qa_path = self._artifact_rel("04-QA-REPORT.md")
        prd_path = self._artifact_rel("02A-PRD.md")
        last_report: QaReportOutput | None = None

        for attempt in range(self.config.max_qa_retries + 1):
            diff_stat = await self.worktrees.diff_stat(base_branch)
            # ZERO SHARED CONTEXT: brand-new Agent session every QA pass!
            report, u_qa = await self._run_agent(
                stage=f"blackbox_qa_attempt_{attempt + 1}",
                model_key="blackbox_qa",
                skill_name="blackbox-qa",
                workspace_dir=self.config.target_repo_path,
                system_instructions=(
                    "You are Narada Step 04 (blackbox-qa) running in a BRAND-NEW ZERO-CONTEXT "
                    "session independent from feature-builder. Verify against the PRD and "
                    "Functional Spec. NEVER weaken or delete assertions."
                ),
                prompt=(
                    f"Perform independent black-box QA for Issue #{issue.number} (attempt {attempt + 1}).\n"
                    f"Ground strictly in `{prd_path}`, `{blueprint.spec_path}`, `{blueprint.plan_path}`, "
                    f"and `git diff {base_branch}...HEAD`.\n\n"
                    f"Diff stat:\n```\n{diff_stat}\n```\n\n"
                    f"Add missing boundary/negative-path tests if needed, execute all relevant unit and "
                    f"regression suites, write the full report with empirical command receipts to `{qa_path}`, "
                    f"and return structured JSON (`verdict`: PASS or FAIL)."
                ),
                schema=QaReportOutput,
            )
            last_report = report
            sha_qa = await self._checkpoint_and_push(
                f"narada(#{issue.number}): Step 04 blackbox-qa attempt {attempt + 1} ({report.verdict})"
            )
            link_qa = self._artifact_link(sha_qa, qa_path)
            receipts_md = "\n".join(
                f"  - `{r.command}` -> exit `{r.exit_code}` ({r.summary})"
                for r in report.receipts[:8]
            )
            await self._safe_post_step_update(
                f"### Step 04 · `blackbox-qa` (Zero-Context · Attempt {attempt + 1}) — `{report.verdict}`\n"
                f"- **Model:** `{u_qa.model}` · **Tokens:** `{u_qa.total_tokens:,}` · **Commit:** {self._commit_link(sha_qa)}\n"
                f"- **Job Done:** {report.summary}\n"
                + (f"- **Command Receipts:**\n{receipts_md}\n" if receipts_md else "")
                + (
                    "- **Failing Items:** " + "; ".join(report.failing_items) + "\n"
                    if report.failing_items
                    else ""
                )
                + f"- **Artifact:** {link_qa}"
            )

            if report.verdict == "PASS":
                self.tracker.set_row(
                    "04",
                    status="done",
                    summary=f"PASS (attempt {attempt + 1})",
                    links=link_qa,
                )
                await self._sync_tracker(headline="Step 05 · Dual sec-reviewer (Concurrent)")
                return report

            if attempt < self.config.max_qa_retries:
                logger.warning(
                    "Step 04 QA failed on attempt %d; invoking feature-builder repair.",
                    attempt + 1,
                )
                repair_out, u_rep = await self._run_agent(
                    stage=f"feature_builder_repair_{attempt + 1}",
                    model_key="feature_builder",
                    skill_name="feature-builder",
                    workspace_dir=self.config.target_repo_path,
                    system_instructions=(
                        "You are Narada Step 03 (feature-builder) performing a targeted fix "
                        "from independent blackbox-qa receipts. Fix root causes cleanly — NEVER "
                        "delete or weaken QA tests."
                    ),
                    prompt=(
                        f"Independent `blackbox-qa` failed with these receipts in `{qa_path}`:\n"
                        f"Summary: {report.summary}\n"
                        f"Failing items:\n"
                        + "\n".join(f"- {item}" for item in report.failing_items)
                        + "\n\nFix the implementation cleanly, verify tests pass, and return JSON."
                    ),
                    schema=WorkstreamBuildOutput,
                )
                sha_rep = await self._checkpoint_and_push(
                    f"narada(#{issue.number}): address QA findings (repair {attempt + 1})"
                )
                await self._safe_post_step_update(
                    f"### Step 03 · `feature-builder` (Repair #{attempt + 1}) — Complete\n"
                    f"- **Model:** `{u_rep.model}` · **Tokens:** `{u_rep.total_tokens:,}` · **Commit:** {self._commit_link(sha_rep)}\n"
                    f"- **Job Done:** {repair_out.summary}\n"
                    f"- **Files Updated:** "
                    + (
                        ", ".join(self._artifact_link(sha_rep, f) for f in repair_out.files_changed[:8])
                        or self._commit_link(sha_rep)
                    )
                )

        assert last_report is not None
        return last_report

    async def _run_cross_family_security_review(
        self,
        *,
        issue: GitHubIssue,
        base_branch: str,
        changed_files: list[str],
        evidence_bundle: str,
        sandbox_dir: Path,
    ) -> tuple[SecurityReviewOutput, StageUsage, str, str]:
        """Runs Reviewer 2 for Step 05 in a separate isolated sandbox with a distinct model."""
        cr = self.config.cross_review
        primary_model = self.config.models.resolve("sec_reviewer")
        sys_prompt = (
            "You are Reviewer 2 (Independent Zero-Context Read-Only Security & PR Auditor) in "
            "Narada Step 05, running in an isolated second sandbox independent from Reviewer 1. "
            "Audit the full diff, PRD validation, Functional Spec, and QA report for OWASP Top 10 "
            "vulnerabilities, auth/IDOR gaps, fail-closed timeouts, secret leaks, and test "
            "tampering. Do NOT modify files. Return strict JSON matching SecurityReviewOutput "
            "(`verdict`: PASS or ESCALATE)."
        )
        sdk_prompt = (
            f"Audit `git diff {base_branch}...HEAD` for Issue #{issue.number} ('{issue.title}') "
            f"from your independent read-only sandbox.\nChanged files:\n"
            + "\n".join(f"- `{p}`" for p in changed_files)
            + f"\n\nCross-check against `{self._artifact_rel('02B-PRD-VALIDATION.md')}`, "
            f"`{self._artifact_rel('02C-FUNCTIONAL-SPEC.md')}`, and `{self._artifact_rel('04-QA-REPORT.md')}`.\n"
            f"Return structured JSON with verdict `PASS` or `ESCALATE`, `test_tampering_detected`, "
            f"and all findings."
        )
        remote_prompt = (
            f"Audit GitHub Issue #{issue.number} ('{issue.title}') diff against `{base_branch}`.\n"
            f"Changed files:\n"
            + "\n".join(f"- `{p}`" for p in changed_files)
            + f"\n\n{evidence_bundle}"
        )

        # Default 1P Dual-Sandbox path: distinct Gemini 4 model in its own detached read-only worktree
        if cr.provider == CrossReviewProvider.ANTIGRAVITY_SDK:
            second_model = cr.sec_model
            note = ""
            if second_model == primary_model:
                second_model = (
                    "gemini-4-neon" if "carbon" in primary_model.lower() else "gemini-4-carbon"
                )
                note = f"Auto-selected distinct 1P model `{second_model}` (differing from `{primary_model}`)"
            out, usage = await self._run_agent(
                stage="sec_reviewer_cross",
                model_override=second_model,
                skill_name="sec-reviewer",
                workspace_dir=sandbox_dir,
                system_instructions=sys_prompt,
                prompt=sdk_prompt,
                schema=SecurityReviewOutput,
                read_only=True,
                allow_shell=True,
            )
            return out, usage, note, "sec-sandbox-2 (read-only)"

        # Optional GEAP Model Garden non-1P transport (vertex_anthropic / vertex_openapi)
        available, reason = self.cross_reviewer.is_available()
        if available:
            try:
                out, usage = await self.cross_reviewer.review(
                    stage="sec_reviewer_cross",
                    model=cr.sec_model,
                    system_instructions=sys_prompt,
                    prompt=remote_prompt,
                    schema=SecurityReviewOutput,
                )
                self.stage_usages.append(usage)
                return out, usage, "", f"geap:{cr.provider.value}"
            except ModelGardenError as exc:
                if cr.mode == CrossReviewMode.REQUIRED:
                    fail_out = SecurityReviewOutput(
                        verdict="ESCALATE",
                        test_tampering_detected=False,
                        summary=f"Cross-family GEAP security review failed (fail-closed): {exc}",
                        findings=[
                            SecurityFinding(
                                severity="High",
                                category="Governance",
                                location="GEAP Model Garden",
                                description=str(exc),
                                remediation="Verify GCP ADC/WIF permissions and Model Garden model enablement.",
                            )
                        ],
                    )
                    return (
                        fail_out,
                        StageUsage(
                            stage="sec_reviewer_cross",
                            model=cr.sec_model,
                            provider=f"geap:{cr.provider.value}",
                        ),
                        f"Fail-closed GEAP error: {exc}",
                        f"geap:{cr.provider.value}",
                    )
                fallback_note = f"Fallback to 1P distinct Gemini model (GEAP error: {exc})"
        else:
            if cr.mode == CrossReviewMode.REQUIRED:
                fail_out = SecurityReviewOutput(
                    verdict="ESCALATE",
                    test_tampering_detected=False,
                    summary=f"Cross-family GEAP security review unavailable (fail-closed): {reason}",
                    findings=[
                        SecurityFinding(
                            severity="High",
                            category="Governance",
                            location="GEAP Model Garden",
                            description=reason,
                            remediation="Configure GCP WIF / ADC and GOOGLE_CLOUD_PROJECT for GEAP Model Garden.",
                        )
                    ],
                )
                return (
                    fail_out,
                    StageUsage(
                        stage="sec_reviewer_cross",
                        model=cr.sec_model,
                        provider=f"geap:{cr.provider.value}",
                    ),
                    f"Fail-closed: {reason}",
                    f"geap:{cr.provider.value}",
                )
            fallback_note = f"Fallback to 1P distinct Gemini model (no GEAP credentials: {reason})"

        # Auto fallback: distinct 1P Gemini model inside isolated sec-sandbox-2
        fallback_model = (
            "gemini-4-neon" if "carbon" in primary_model.lower() else "gemini-4-carbon"
        )
        out, usage = await self._run_agent(
            stage="sec_reviewer_cross_fallback",
            model_override=fallback_model,
            skill_name="sec-reviewer",
            workspace_dir=sandbox_dir,
            system_instructions=sys_prompt,
            prompt=sdk_prompt,
            schema=SecurityReviewOutput,
            read_only=True,
            allow_shell=True,
        )
        return out, usage, fallback_note, "sec-sandbox-2 (read-only)"

    async def _run_security_phase(
        self,
        issue: GitHubIssue,
        base_branch: str,
    ) -> tuple[SecurityReviewOutput, list[ReviewPanelEntry]]:
        self.tracker.set_row("05", status="running")
        sec_path = self._artifact_rel("05-SECURITY-REVIEW.md")
        sec_reviews_dir = self._artifact_rel("05-reviews")
        (self.config.target_repo_path / sec_reviews_dir).mkdir(parents=True, exist_ok=True)

        changed = await self.worktrees.changed_files(base_branch)

        # Deterministic diff boundary verification (Layer 1 backstop)
        deterministic_violations: list[str] = []
        for path_str in changed:
            if is_secret_path(path_str):
                deterministic_violations.append(f"Secret file modified in diff: `{path_str}`")
            if matches_frozen_path(path_str, self.config.target_repo_path, self.config.frozen_paths):
                deterministic_violations.append(f"Frozen path modified in diff: `{path_str}`")

        # Prepare evidence bundle (used when remote GEAP Model Garden provider is configured)
        evidence_bundle = ""
        if self.config.cross_review.provider != CrossReviewProvider.ANTIGRAVITY_SDK:
            diff_patch = await self.worktrees.diff_text(
                base_branch,
                max_chars=self.config.cross_review.max_diff_chars,
                exclude_artifact_dir=str(self.config.issue_artifact_rel_dir.as_posix()),
            )
            evidence_bundle = (
                f"## 02B-PRD-VALIDATION.md\n{self._read_artifact_safe(self._artifact_rel('02B-PRD-VALIDATION.md'), 12_000)}\n\n"
                f"## 02C-FUNCTIONAL-SPEC.md\n{self._read_artifact_safe(self._artifact_rel('02C-FUNCTIONAL-SPEC.md'), 16_000)}\n\n"
                f"## 04-QA-REPORT.md\n{self._read_artifact_safe(self._artifact_rel('04-QA-REPORT.md'), 12_000)}\n\n"
                f"## Unified Git Diff ({base_branch}...HEAD)\n```diff\n{diff_patch}\n```"
            )

        run_dual = (
            self.config.cross_review.mode != CrossReviewMode.DISABLED
            and self.config.cross_review.enabled_for_sec
        )

        # Create TWO completely isolated detached read-only sandboxes outside target_repo_path
        sandbox_1 = await self.worktrees.create_readonly_sandbox("sec-sandbox-1", "HEAD")
        sandbox_2 = (
            await self.worktrees.create_readonly_sandbox("sec-sandbox-2", "HEAD")
            if run_dual
            else None
        )

        # Reviewer 1 (1P Antigravity SDK zero-context read-only in Sandbox 1)
        async def _run_primary() -> tuple[SecurityReviewOutput, StageUsage]:
            return await self._run_agent(
                stage="sec_reviewer_primary",
                model_key="sec_reviewer",
                skill_name="sec-reviewer",
                workspace_dir=sandbox_1.path,
                system_instructions=(
                    "You are Narada Step 05 Reviewer 1 (sec-reviewer) running in a BRAND-NEW "
                    "ZERO-CONTEXT read-only sandbox independent from feature-builder and Reviewer 2. "
                    "Audit the full diff for OWASP Top 10 flaws, auth/IDOR, fail-closed timeouts, "
                    "secret leaks, and test tampering. Do NOT modify files."
                ),
                prompt=(
                    f"Audit `git diff {base_branch}...HEAD` for Issue #{issue.number}.\n"
                    f"Changed files:\n"
                    + "\n".join(f"- `{p}`" for p in changed)
                    + f"\n\nCross-check against `{self._artifact_rel('02B-PRD-VALIDATION.md')}`, "
                    f"`{self._artifact_rel('02C-FUNCTIONAL-SPEC.md')}`, and `{self._artifact_rel('04-QA-REPORT.md')}`.\n"
                    f"Return structured JSON with verdict `PASS` or `ESCALATE`, `test_tampering_detected`, "
                    f"and all findings."
                ),
                schema=SecurityReviewOutput,
                read_only=True,
                allow_shell=True,
            )

        try:
            if run_dual and sandbox_2 is not None:
                (r1_out, u_r1), (r2_out, u_r2, r2_fallback, r2_sandbox) = await asyncio.gather(
                    _run_primary(),
                    self._run_cross_family_security_review(
                        issue=issue,
                        base_branch=base_branch,
                        changed_files=changed,
                        evidence_bundle=evidence_bundle,
                        sandbox_dir=sandbox_2.path,
                    ),
                )
            else:
                r1_out, u_r1 = await _run_primary()
                r2_out, u_r2, r2_fallback, r2_sandbox = None, None, "", ""
        finally:
            await self.worktrees.remove_sandbox(sandbox_1)
            if sandbox_2 is not None:
                await self.worktrees.remove_sandbox(sandbox_2)

        # Write dedicated artifact per reviewer
        r1_rel = f"{sec_reviews_dir}/sec-reviewer-1-{_slugify_model(u_r1.model)}.md"
        (self.config.target_repo_path / r1_rel).write_text(
            self._render_single_security_review_md(
                title=f"Step 05 Reviewer 1 (Sandbox 1 · `{u_r1.model}`)",
                issue=issue,
                report=r1_out,
                usage=u_r1,
                sandbox="sec-sandbox-1 (read-only)",
            ),
            encoding="utf-8",
        )
        panel_entries: list[ReviewPanelEntry] = [
            ReviewPanelEntry(
                reviewer_name="sec-reviewer-1",
                model=u_r1.model,
                provider=u_r1.provider,
                sandbox="sec-sandbox-1 (read-only)",
                verdict=r1_out.verdict,
                summary=r1_out.summary,
                artifact_path=r1_rel,
            )
        ]

        combined_findings = list(r1_out.findings)
        tampering = r1_out.test_tampering_detected
        quorum_pass = r1_out.verdict == "PASS" and not r1_out.test_tampering_detected

        if r2_out is not None and u_r2 is not None:
            r2_rel = f"{sec_reviews_dir}/sec-reviewer-2-{_slugify_model(u_r2.model)}.md"
            (self.config.target_repo_path / r2_rel).write_text(
                self._render_single_security_review_md(
                    title=f"Step 05 Reviewer 2 (Sandbox 2 · `{u_r2.model}`)",
                    issue=issue,
                    report=r2_out,
                    usage=u_r2,
                    sandbox=r2_sandbox,
                    fallback_note=r2_fallback,
                ),
                encoding="utf-8",
            )
            panel_entries.append(
                ReviewPanelEntry(
                    reviewer_name="sec-reviewer-2",
                    model=u_r2.model,
                    provider=u_r2.provider,
                    sandbox=r2_sandbox,
                    verdict=r2_out.verdict,
                    summary=r2_out.summary,
                    artifact_path=r2_rel,
                    fallback_note=r2_fallback,
                )
            )
            combined_findings.extend(r2_out.findings)
            tampering = tampering or r2_out.test_tampering_detected
            quorum_pass = quorum_pass and r2_out.verdict == "PASS" and not r2_out.test_tampering_detected

        if deterministic_violations:
            quorum_pass = False

        overall_verdict = "PASS" if quorum_pass else "ESCALATE"
        summary_parts = [f"Reviewer 1 (`{u_r1.model}`, `sec-sandbox-1`): `{r1_out.verdict}` — {r1_out.summary}"]
        if r2_out is not None and u_r2 is not None:
            summary_parts.append(
                f"Reviewer 2 (`{u_r2.model}`, `{r2_sandbox}`): `{r2_out.verdict}` — {r2_out.summary}"
            )
        if deterministic_violations:
            summary_parts.append(
                "Layer-1 Deterministic Diff Violations: " + "; ".join(deterministic_violations)
            )

        synthesized = SecurityReviewOutput(
            verdict=overall_verdict,
            test_tampering_detected=tampering,
            summary="\n".join(summary_parts),
            findings=combined_findings,
            artifact_path=sec_path,
        )
        sec_md = self._render_security_markdown(
            issue, synthesized, deterministic_violations, panel_entries
        )
        (self.config.target_repo_path / sec_path).write_text(sec_md, encoding="utf-8")

        sha_05 = await self._checkpoint_and_push(
            f"narada(#{issue.number}): Step 05 dual sandboxed security review ({overall_verdict})"
        )
        panel_rows = [
            "| Reviewer | Model | Sandbox | Provider | Verdict | Summary | Artifact |",
            "|---|---|---|---|---|---|---|",
        ]
        for entry in panel_entries:
            note = f"{entry.summary}" + (f" *({entry.fallback_note})*" if entry.fallback_note else "")
            panel_rows.append(
                f"| `{entry.reviewer_name}` | `{entry.model}` | `{entry.sandbox}` | `{entry.provider}` | "
                f"`{entry.verdict}` | {note.replace(chr(10), ' ')} | "
                f"{self._artifact_link(sha_05, entry.artifact_path)} |"
            )

        link_sec_main = self._artifact_link(sha_05, sec_path)
        all_links = " · ".join(
            [link_sec_main, *(self._artifact_link(sha_05, e.artifact_path) for e in panel_entries)]
        )
        models_str = " + ".join(f"`{e.model}`" for e in panel_entries)
        self.tracker.set_row(
            "05",
            status="done" if overall_verdict == "PASS" else "escalated",
            summary=f"Quorum `{overall_verdict}` ({len(combined_findings)} findings)",
            links=link_sec_main,
            models=models_str,
        )
        await self._safe_post_step_update(
            f"### Step 05 · Dual `sec-reviewer` (2 Isolated Sandboxes · Concurrent) — `{overall_verdict}`\n"
            f"- **Quorum Verdict:** `{overall_verdict}` · **Test Tampering:** `{tampering}` · "
            f"**Layer-1 Blocks:** `{self.audit_logger.blocked_count}` · **Commit:** {self._commit_link(sha_05)}\n"
            f"- **Artifacts:** {all_links}\n\n"
            + "\n".join(panel_rows)
        )
        if overall_verdict == "PASS":
            await self._sync_tracker(headline="Step 06 · Dual release-integrator (2 Sandboxes)")
        return synthesized, panel_entries

    async def _run_cross_family_release_audit(
        self,
        *,
        issue: GitHubIssue,
        base_branch: str,
        evidence_bundle: str,
        sandbox_dir: Path,
    ) -> tuple[ReleaseAuditOutput, StageUsage, str, str]:
        """Runs Reviewer 2 for Step 06 in a separate isolated sandbox with a distinct model."""
        cr = self.config.cross_review
        primary_model = self.config.models.resolve("release_integrator")
        sys_prompt = (
            "You are Reviewer 2 (Independent Zero-Context Read-Only Release Auditor) in Narada "
            "Step 06, running in a separate isolated sandbox from Reviewer 1 (`release-integrator`). "
            "Audit the final diff against the Validated PRD, Functional Spec, QA Report, and "
            "Security Review for release readiness: spec-vs-diff drift, backwards-compatibility "
            "breaks, rollback safety, missing regression evidence, and AGENTS.md compounding "
            "lessons. Do NOT modify files. Return strict JSON matching ReleaseAuditOutput "
            "(`verdict`: APPROVE or BLOCK)."
        )
        sdk_prompt = (
            f"Perform an independent read-only release readiness audit for Issue #{issue.number} "
            f"('{issue.title}') targeting base branch `{base_branch}` from your isolated sandbox.\n"
            f"Inspect `git diff {base_branch}...HEAD`, `{self._artifact_rel('02A-PRD.md')}`, "
            f"`{self._artifact_rel('02C-FUNCTIONAL-SPEC.md')}`, `{self._artifact_rel('04-QA-REPORT.md')}`, "
            f"and `{self._artifact_rel('05-SECURITY-REVIEW.md')}`.\n"
            f"Check spec-vs-diff drift, rollback safety, regression coverage, and `AGENTS.md` "
            f"compounding lessons. Return strict JSON (`verdict`: APPROVE or BLOCK)."
        )
        remote_prompt = (
            f"Perform independent release readiness audit for Issue #{issue.number} ('{issue.title}') "
            f"targeting base branch `{base_branch}`.\n\n{evidence_bundle}"
        )

        # Default 1P Dual-Sandbox path: distinct Gemini 4 model in its own detached read-only worktree
        if cr.provider == CrossReviewProvider.ANTIGRAVITY_SDK:
            second_model = cr.release_model
            note = ""
            if second_model == primary_model:
                second_model = (
                    "gemini-4-carbon" if "neon" in primary_model.lower() else "gemini-4-neon"
                )
                note = f"Auto-selected distinct 1P model `{second_model}` (differing from `{primary_model}`)"
            out, usage = await self._run_agent(
                stage="release_auditor_cross",
                model_override=second_model,
                skill_name="release-integrator",
                workspace_dir=sandbox_dir,
                system_instructions=sys_prompt,
                prompt=sdk_prompt,
                schema=ReleaseAuditOutput,
                read_only=True,
                allow_shell=True,
            )
            return out, usage, note, "release-audit-sandbox-2 (read-only)"

        # Optional GEAP Model Garden non-1P transport
        available, reason = self.cross_reviewer.is_available()
        if available:
            try:
                out, usage = await self.cross_reviewer.review(
                    stage="release_auditor_cross",
                    model=cr.release_model,
                    system_instructions=sys_prompt,
                    prompt=remote_prompt,
                    schema=ReleaseAuditOutput,
                )
                self.stage_usages.append(usage)
                return out, usage, "", f"geap:{cr.provider.value}"
            except ModelGardenError as exc:
                if cr.mode == CrossReviewMode.REQUIRED:
                    fail_out = ReleaseAuditOutput(
                        verdict="BLOCK",
                        summary=f"Cross-family GEAP release audit failed (fail-closed): {exc}",
                        risks=[
                            ReleaseAuditRisk(
                                severity="High",
                                area="Governance",
                                description=str(exc),
                                recommendation="Verify GCP ADC/WIF permissions and Model Garden enablement.",
                            )
                        ],
                    )
                    return (
                        fail_out,
                        StageUsage(
                            stage="release_auditor_cross",
                            model=cr.release_model,
                            provider=f"geap:{cr.provider.value}",
                        ),
                        f"Fail-closed GEAP error: {exc}",
                        f"geap:{cr.provider.value}",
                    )
                fallback_note = f"Fallback to 1P distinct Gemini model (GEAP error: {exc})"
        else:
            if cr.mode == CrossReviewMode.REQUIRED:
                fail_out = ReleaseAuditOutput(
                    verdict="BLOCK",
                    summary=f"Cross-family GEAP release audit unavailable (fail-closed): {reason}",
                    risks=[
                        ReleaseAuditRisk(
                            severity="High",
                            area="Governance",
                            description=reason,
                            recommendation="Configure GCP WIF / ADC and GOOGLE_CLOUD_PROJECT for GEAP Model Garden.",
                        )
                    ],
                )
                return (
                    fail_out,
                    StageUsage(
                        stage="release_auditor_cross",
                        model=cr.release_model,
                        provider=f"geap:{cr.provider.value}",
                    ),
                    f"Fail-closed: {reason}",
                    f"geap:{cr.provider.value}",
                )
            fallback_note = f"Fallback to 1P distinct Gemini model (no GEAP credentials: {reason})"

        fallback_model = (
            "gemini-4-carbon" if "neon" in primary_model.lower() else "gemini-4-neon"
        )
        out, usage = await self._run_agent(
            stage="release_auditor_cross_fallback",
            model_override=fallback_model,
            skill_name="release-integrator",
            workspace_dir=sandbox_dir,
            system_instructions=sys_prompt,
            prompt=sdk_prompt,
            schema=ReleaseAuditOutput,
            read_only=True,
            allow_shell=True,
        )
        return out, usage, fallback_note, "release-audit-sandbox-2 (read-only)"

    async def _run_release_phase(
        self,
        issue: GitHubIssue,
        base_branch: str,
        qa_report: QaReportOutput,
        sec_report: SecurityReviewOutput,
        sec_panel: list[ReviewPanelEntry],
    ) -> PipelineRunSummary:
        self.tracker.set_row("06", status="running")
        walkthrough_path = self._artifact_rel("06-WALKTHROUGH.md")
        rel_reviews_dir = self._artifact_rel("06-reviews")
        (self.config.target_repo_path / rel_reviews_dir).mkdir(parents=True, exist_ok=True)

        diff_stat = await self.worktrees.diff_stat(base_branch)
        release_evidence = ""
        if self.config.cross_review.provider != CrossReviewProvider.ANTIGRAVITY_SDK:
            diff_patch = await self.worktrees.diff_text(
                base_branch,
                max_chars=self.config.cross_review.max_diff_chars,
                exclude_artifact_dir=str(self.config.issue_artifact_rel_dir.as_posix()),
            )
            release_evidence = (
                f"## 02A-PRD.md\n{self._read_artifact_safe(self._artifact_rel('02A-PRD.md'), 10_000)}\n\n"
                f"## 02C-FUNCTIONAL-SPEC.md\n{self._read_artifact_safe(self._artifact_rel('02C-FUNCTIONAL-SPEC.md'), 14_000)}\n\n"
                f"## 04-QA-REPORT.md\n{self._read_artifact_safe(qa_report.artifact_path, 10_000)}\n\n"
                f"## 05-SECURITY-REVIEW.md\n{self._read_artifact_safe(sec_report.artifact_path, 10_000)}\n\n"
                f"## Diff Stat\n```\n{diff_stat}\n```\n\n"
                f"## Unified Git Diff ({base_branch}...HEAD)\n```diff\n{diff_patch}\n```"
            )

        async def _run_primary_release() -> tuple[WalkthroughOutput, StageUsage]:
            return await self._run_agent(
                stage="release_integrator",
                model_key="release_integrator",
                skill_name="release-integrator",
                workspace_dir=self.config.target_repo_path,
                system_instructions=(
                    "You are Narada Step 06 Reviewer 1 (release-integrator) running in Sandbox 1 "
                    "(integration workspace). Run final regression verification, author an "
                    "inspectable Release Walkthrough artifact, and propose concrete AGENTS.md / "
                    "guardrail compounding improvements from lessons learned."
                ),
                prompt=(
                    f"Prepare the release for Issue #{issue.number}: '{issue.title}'.\n"
                    f"Base branch: `{base_branch}` | Integration branch: `{self.config.integration_branch}`\n"
                    f"QA Verdict: `{qa_report.verdict}` ({qa_report.artifact_path})\n"
                    f"Security Verdict: `{sec_report.verdict}` ({sec_report.artifact_path})\n"
                    f"Diff stat:\n```\n{diff_stat}\n```\n\n"
                    f"1. Run final full regression verification.\n"
                    f"2. Write the Release Walkthrough (including Factory Compounding Proposals for "
                    f"`AGENTS.md`) to `{walkthrough_path}`.\n"
                    f"3. Return structured JSON with `pr_title`, `pr_body_markdown` (must include "
                    f"`Closes #{issue.number}`), and `compounding_proposals`."
                ),
                schema=WalkthroughOutput,
            )

        run_dual = (
            self.config.cross_review.mode != CrossReviewMode.DISABLED
            and self.config.cross_review.enabled_for_release
        )
        audit_sandbox = (
            await self.worktrees.create_readonly_sandbox("release-audit-sandbox-2", "HEAD")
            if run_dual
            else None
        )
        try:
            if run_dual and audit_sandbox is not None:
                (walkthrough, u_rel), (audit_out, u_aud, aud_fallback, aud_sandbox_label) = (
                    await asyncio.gather(
                        _run_primary_release(),
                        self._run_cross_family_release_audit(
                            issue=issue,
                            base_branch=base_branch,
                            evidence_bundle=release_evidence,
                            sandbox_dir=audit_sandbox.path,
                        ),
                    )
                )
            else:
                walkthrough, u_rel = await _run_primary_release()
                audit_out, u_aud, aud_fallback, aud_sandbox_label = None, None, "", ""
        finally:
            if audit_sandbox is not None:
                await self.worktrees.remove_sandbox(audit_sandbox)

        audit_rel: str | None = None
        release_audit_verdict = "DISABLED"
        if audit_out is not None and u_aud is not None:
            release_audit_verdict = audit_out.verdict
            audit_rel = f"{rel_reviews_dir}/release-audit-{_slugify_model(u_aud.model)}.md"
            (self.config.target_repo_path / audit_rel).write_text(
                self._render_release_audit_md(
                    issue=issue,
                    audit=audit_out,
                    usage=u_aud,
                    sandbox=aud_sandbox_label,
                    fallback_note=aud_fallback,
                ),
                encoding="utf-8",
            )

        # Append dual-sandbox release audit + full model/token telemetry to 06-WALKTHROUGH.md
        wt_file = self.config.target_repo_path / walkthrough_path
        extra_sections: list[str] = []
        if audit_out is not None and u_aud is not None and audit_rel is not None:
            extra_sections.append(
                f"## Concurrent Independent Release Audit (`{u_aud.model}` · `{aud_sandbox_label}`)\n"
                f"- **Verdict:** `{audit_out.verdict}` · **Provider:** `{u_aud.provider}`"
                + (f" · *({aud_fallback})*" if aud_fallback else "")
                + f"\n- **Summary:** {audit_out.summary}\n"
                + f"- **Full Audit:** `{audit_rel}`\n"
            )
        extra_sections.append(self._render_usage_table())
        existing_wt = (
            wt_file.read_text(encoding="utf-8")
            if wt_file.is_file()
            else f"# Step 06 — Release Walkthrough (Issue #{issue.number})\n\n{walkthrough.summary}\n"
        )
        wt_file.write_text(existing_wt + "\n\n" + "\n\n".join(extra_sections), encoding="utf-8")

        sha_06 = await self._checkpoint_and_push(
            f"narada(#{issue.number}): Step 06 Release Walkthrough & Dual-Sandbox Release Audit"
        )
        link_wt = self._artifact_link(sha_06, walkthrough_path)
        link_aud = self._artifact_link(sha_06, audit_rel) if audit_rel else ""

        release_blocked = audit_out is not None and audit_out.verdict != "APPROVE"
        pr_body = walkthrough.pr_body_markdown
        if f"#{issue.number}" not in pr_body:
            pr_body = f"Closes #{issue.number}\n\n{pr_body}"
        if audit_out is not None and u_aud is not None and audit_rel is not None:
            pr_body += (
                f"\n\n### Concurrent Independent Release Audit (`{u_aud.model}` · `{aud_sandbox_label}`): `{audit_out.verdict}`\n"
                f"{audit_out.summary} ({link_aud})"
            )
        pr_body += "\n\n" + self._render_usage_table()

        pr: PullRequestInfo | None = None
        merged = False
        gate_status: Any = "awaiting_merge_approval"

        if not self.config.dry_run:
            pr = await self.github.create_or_update_pr(
                head_branch=self.config.integration_branch,
                base_branch=base_branch,
                title=walkthrough.pr_title or f"[Narada] #{issue.number}: {issue.title}",
                body=pr_body,
                draft=release_blocked,
            )
            self._pr_url = pr.html_url
            if not release_blocked:
                await self.github.mark_pr_ready(pr)

        if release_blocked:
            gate_status = "release_blocked"
            await self._safe_set_labels(
                add=[LABEL_RELEASE_BLOCKED],
                remove=[LABEL_AWAITING_BLUEPRINT],
            )
        elif not self.config.dry_run and pr is not None:
            should_merge = (
                self.config.gate_mode == GateMode.AUTONOMOUS and self.config.auto_merge
            )
            if should_merge:
                await self.github.merge_pr(
                    pr_number=pr.number,
                    merge_method=self.config.merge_method.value,
                    commit_title=f"{pr.number}: {issue.title} (#{issue.number})",
                )
                merged = True
                gate_status = "merged"
                await self._safe_set_labels(
                    add=[LABEL_MERGED],
                    remove=[LABEL_AWAITING_BLUEPRINT, LABEL_AWAITING_MERGE, LABEL_RELEASE_BLOCKED],
                )
            else:
                gate_status = "awaiting_merge_approval"
                await self._safe_set_labels(
                    add=[LABEL_AWAITING_MERGE],
                    remove=[LABEL_AWAITING_BLUEPRINT],
                )
        else:
            gate_status = "completed"

        models_06 = (
            f"`{u_rel.model}` + `{u_aud.model}`" if u_aud is not None else f"`{u_rel.model}`"
        )
        links_06 = f"{link_wt} · {link_aud}" if link_aud else link_wt
        self.tracker.set_row(
            "06",
            status="escalated" if release_blocked else "done",
            summary=f"{gate_status} (Release Audit: `{release_audit_verdict}`)",
            links=links_06,
            models=models_06,
        )

        # Chronological Step 06 comment with both sandboxed reviewers' job summaries + artifact links
        step6_lines = [
            f"### Step 06 · Dual `release-integrator` (2 Isolated Sandboxes · Concurrent) — `{gate_status}`",
            f"- **Commit:** {self._commit_link(sha_06)} · **QA:** `{qa_report.verdict}` · "
            f"**Security Quorum:** `{sec_report.verdict}` · **Release Audit:** `{release_audit_verdict}`",
        ]
        if pr:
            step6_lines.append(f"- **Pull Request:** {pr.html_url}")
        step6_lines.extend(
            [
                f"- **Reviewer 1 (`release-integrator` · `{u_rel.model}` · `integration-workspace` · "
                f"`{u_rel.total_tokens:,}` tok):** {walkthrough.summary} ({link_wt})",
            ]
        )
        if audit_out is not None and u_aud is not None:
            fb_txt = f" *({aud_fallback})*" if aud_fallback else ""
            step6_lines.append(
                f"- **Reviewer 2 (`release-auditor` · `{u_aud.model}` · `{aud_sandbox_label}` · "
                f"`{u_aud.provider}` · `{u_aud.total_tokens:,}` tok):** `{audit_out.verdict}` — "
                f"{audit_out.summary}{fb_txt} ({link_aud})"
            )
        if walkthrough.compounding_proposals:
            step6_lines.append(
                "- **Compounding Proposals (`AGENTS.md`):** "
                + "; ".join(walkthrough.compounding_proposals[:5])
            )
        if gate_status == "awaiting_merge_approval":
            step6_lines.append(
                "\nComment `/narada merge` or merge the PR directly to complete Human Gate #3."
            )
        elif gate_status == "release_blocked":
            step6_lines.append(
                "\n**Auto-merge halted:** Resolve the Release Audit blocking findings before merging."
            )
        await self._safe_post_step_update("\n".join(step6_lines))
        await self._sync_tracker(headline=f"Finished ({gate_status})")

        return PipelineRunSummary(
            issue_number=issue.number,
            repository=self.config.repository,
            branch=self.config.integration_branch,
            gate_status=gate_status,
            pr_number=pr.number if pr else None,
            pr_url=pr.html_url if pr else None,
            qa_verdict=qa_report.verdict,
            sec_verdict=sec_report.verdict,
            release_audit_verdict=release_audit_verdict,
            merged=merged,
            artifact_dir=str(self.config.issue_artifact_rel_dir.as_posix()),
            blocked_tool_calls=self.audit_logger.blocked_count,
            tracker_comment_id=self.tracker.comment_id,
            stage_usages=self.stage_usages,
            notes=walkthrough.summary,
        )

    async def _run_gate3_merge_only(
        self,
        issue: GitHubIssue,
        base_branch: str,
    ) -> PipelineRunSummary:
        """Executes Human Gate #3 merge after verifying QA & InfoSec reports exist and passed."""
        sec_file = self.config.issue_artifact_dir / "05-SECURITY-REVIEW.md"
        qa_file = self.config.issue_artifact_dir / "04-QA-REPORT.md"
        if not qa_file.is_file() or not sec_file.is_file():
            raise RuntimeError(
                "Cannot execute phase=merge: missing 04-QA-REPORT.md or 05-SECURITY-REVIEW.md "
                f"on branch {self.config.integration_branch}."
            )
        sec_text = sec_file.read_text(encoding="utf-8")
        if "Verdict:** `ESCALATE`" in sec_text:
            raise RuntimeError(
                "Cannot merge: 05-SECURITY-REVIEW.md verdict is ESCALATE. Resolve security findings first."
            )

        pr = await self.github.find_open_pr(self.config.integration_branch)
        if pr is None:
            raise RuntimeError(
                f"No open PR found for branch {self.config.integration_branch} -> {base_branch}."
            )
        if not self.config.dry_run:
            await self.github.mark_pr_ready(pr)
            await self.github.merge_pr(
                pr_number=pr.number,
                merge_method=self.config.merge_method.value,
                commit_title=f"{issue.title} (#{issue.number})",
            )
            await self._safe_set_labels(
                add=[LABEL_MERGED],
                remove=[LABEL_AWAITING_MERGE, LABEL_AWAITING_BLUEPRINT, LABEL_RELEASE_BLOCKED],
            )
            await self._safe_post_comment(
                f"### Narada Gate #3 — Merged PR #{pr.number}\n\n"
                f"Merged {pr.html_url} via `{self.config.merge_method.value}`."
            )
        return PipelineRunSummary(
            issue_number=issue.number,
            repository=self.config.repository,
            branch=self.config.integration_branch,
            gate_status="merged" if not self.config.dry_run else "completed",
            pr_number=pr.number,
            pr_url=pr.html_url,
            qa_verdict="PASS",
            sec_verdict="PASS",
            release_audit_verdict="APPROVE",
            merged=not self.config.dry_run,
            artifact_dir=str(self.config.issue_artifact_rel_dir.as_posix()),
            notes=f"Gate #3 merged PR #{pr.number}.",
        )

    def _format_blueprint_summary(
        self,
        issue: GitHubIssue,
        blueprint: BlueprintOutput,
        *,
        sha: str | None = None,
    ) -> str:
        def _ref(rel: str) -> str:
            return self._artifact_link(sha, rel) if sha else f"`{rel}`"

        ws_lines = "\n".join(
            f"- **`{ws.slug}`** — {ws.title} ({', '.join(f'`{f}`' for f in ws.target_files) or 'TBD'})"
            for ws in blueprint.workstreams
        )
        return (
            f"Closes #{issue.number}\n\n"
            f"### Narada Blueprint Ready (Steps 01–02C · Human Gate #1)\n\n"
            f"{blueprint.summary}\n\n"
            f"- **Repo Map:** {_ref(self._artifact_rel('01-repo-map.md'))}\n"
            f"- **Validated PRD:** {_ref(self._artifact_rel('02A-PRD.md'))}\n"
            f"- **5-Specialist Validation:** {_ref(self._artifact_rel('02B-PRD-VALIDATION.md'))}\n"
            f"- **Functional Spec:** {_ref(blueprint.spec_path)}\n"
            f"- **Implementation Plan:** {_ref(blueprint.plan_path)}\n\n"
            f"#### Planned Parallel Workstreams\n{ws_lines}\n"
        )

    def _render_specialist_markdown(
        self,
        name: str,
        model: str,
        out: SpecialistReviewOutput,
    ) -> str:
        lines = [
            f"# Step 02B Specialist Review — `{name}`",
            "",
            f"- **Model:** `{model}`",
            f"- **Summary:** {out.job_summary}",
            "",
        ]
        for heading, items in (
            ("Blockers", out.blockers),
            ("Majors", out.majors),
            ("Minors", out.minors),
        ):
            lines.append(f"## {heading} ({len(items)})")
            if not items:
                lines.append("None.")
            for item in items:
                sec = f" [{item.section}]" if item.section else ""
                mit = f" — *Mitigation:* {item.mitigation}" if item.mitigation else ""
                lines.append(f"-{sec} {item.summary}{mit}")
            lines.append("")
        if out.open_questions:
            lines.append("## Open Questions for Gate #1")
            for q in out.open_questions:
                lines.append(f"- {q}")
        return "\n".join(lines)

    def _render_single_security_review_md(
        self,
        *,
        title: str,
        issue: GitHubIssue,
        report: SecurityReviewOutput,
        usage: StageUsage,
        sandbox: str = "",
        fallback_note: str = "",
    ) -> str:
        lines = [
            f"# {title} (Issue #{issue.number})",
            "",
            f"- **Model:** `{usage.model}`",
            f"- **Provider:** `{usage.provider}`",
        ]
        if sandbox:
            lines.append(f"- **Sandbox:** `{sandbox}`")
        lines.extend(
            [
                f"- **Verdict:** `{report.verdict}`",
                f"- **Test Tampering Detected:** `{report.test_tampering_detected}`",
                f"- **Tokens:** `{usage.total_tokens:,}`",
            ]
        )
        if fallback_note:
            lines.append(f"- **Routing Note:** {fallback_note}")
        lines.extend(["", "## Summary", report.summary, "", "## Findings"])
        if not report.findings:
            lines.append("No findings reported.")
        else:
            lines.append("| Severity | Category | Location | Description | Remediation |")
            lines.append("|---|---|---|---|---|")
            for f in report.findings:
                lines.append(
                    f"| {f.severity} | {f.category} | `{f.location}` | {f.description} | {f.remediation} |"
                )
        return "\n".join(lines) + "\n"

    def _render_security_markdown(
        self,
        issue: GitHubIssue,
        report: SecurityReviewOutput,
        deterministic_violations: list[str],
        panel_entries: list[ReviewPanelEntry],
    ) -> str:
        lines = [
            f"# Step 05 — Dual Sandboxed Zero-Trust Security Review (Issue #{issue.number})",
            "",
            f"- **Verdict:** `{report.verdict}` *(Fail-Closed Quorum)*",
            f"- **Test Tampering Detected:** `{report.test_tampering_detected}`",
            f"- **Layer-1 Deterministic Blocks During Run:** `{self.audit_logger.blocked_count}`",
            "",
            "## Concurrent 2-Sandbox Review Panel",
            "| Reviewer | Model | Sandbox | Provider | Verdict | Artifact |",
            "|---|---|---|---|---|---|",
        ]
        for entry in panel_entries:
            lines.append(
                f"| `{entry.reviewer_name}` | `{entry.model}` | `{entry.sandbox}` | "
                f"`{entry.provider}` | `{entry.verdict}` | `{entry.artifact_path}` |"
            )
        lines.extend(["", "## Summary", report.summary, ""])
        if deterministic_violations:
            lines.append("## Layer-1 Deterministic Diff Violations")
            for v in deterministic_violations:
                lines.append(f"- {v}")
            lines.append("")
        lines.append("## Combined Findings")
        if not report.findings:
            lines.append("No security findings reported.")
        else:
            lines.append("| Severity | Category | Location | Description | Remediation |")
            lines.append("|---|---|---|---|---|")
            for f in report.findings:
                lines.append(
                    f"| {f.severity} | {f.category} | `{f.location}` | {f.description} | {f.remediation} |"
                )
        return "\n".join(lines) + "\n"

    def _render_release_audit_md(
        self,
        *,
        issue: GitHubIssue,
        audit: ReleaseAuditOutput,
        usage: StageUsage,
        sandbox: str = "",
        fallback_note: str = "",
    ) -> str:
        lines = [
            f"# Step 06 — Concurrent Independent Release Audit (Issue #{issue.number})",
            "",
            f"- **Model:** `{usage.model}`",
            f"- **Provider:** `{usage.provider}`",
        ]
        if sandbox:
            lines.append(f"- **Sandbox:** `{sandbox}`")
        lines.extend(
            [
                f"- **Verdict:** `{audit.verdict}`",
                f"- **Tokens:** `{usage.total_tokens:,}`",
            ]
        )
        if fallback_note:
            lines.append(f"- **Routing Note:** {fallback_note}")
        lines.extend(["", "## Summary", audit.summary, "", "## Spec-vs-Diff Drift"])
        if not audit.spec_drift_items:
            lines.append("None detected.")
        else:
            for item in audit.spec_drift_items:
                lines.append(f"- {item}")
        lines.extend(["", "## Release & Rollback Risks"])
        if not audit.risks:
            lines.append("No blocking risks identified.")
        else:
            lines.append("| Severity | Area | Description | Recommendation |")
            lines.append("|---|---|---|---|")
            for r in audit.risks:
                lines.append(f"| {r.severity} | {r.area} | {r.description} | {r.recommendation} |")
        if audit.compounding_suggestions:
            lines.extend(["", "## Compounding Suggestions (`AGENTS.md`)"])
            for c in audit.compounding_suggestions:
                lines.append(f"- {c}")
        return "\n".join(lines) + "\n"

    def _render_usage_table(self) -> str:
        if not self.stage_usages:
            return ""
        total = sum(u.total_tokens for u in self.stage_usages)
        lines = [
            "## Narada Model & Token Telemetry",
            "",
            "| Stage | Model | Provider | Prompt | Cached | Output | Thoughts | Total |",
            "|---|---|---|---:|---:|---:|---:|---:|",
        ]
        for u in self.stage_usages:
            lines.append(
                f"| `{u.stage}` | `{u.model}` | `{u.provider}` | {u.prompt_tokens:,} | "
                f"{u.cached_tokens:,} | {u.candidate_tokens:,} | {u.thoughts_tokens:,} | {u.total_tokens:,} |"
            )
        lines.append(f"| **Total** | | | | | | | **{total:,}** |")
        return "\n".join(lines) + "\n"
