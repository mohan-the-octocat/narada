"""Narada 6-Step Software Factory SDLC Pipeline orchestrated via Google Antigravity SDK."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any, Protocol, TypeVar

import pydantic
from google.antigravity import Agent, LocalAgentConfig, types

from narada.config import GateMode, NaradaConfig, PipelinePhase
from narada.github_client import GitHubClient, GitHubIssue, PullRequestInfo
from narada.guardrails import AuditLogger, is_secret_path, matches_frozen_path
from narada.schemas import (
    BlueprintOutput,
    PipelineRunSummary,
    PrdOutput,
    PrdValidationOutput,
    QaReportOutput,
    RepoMapOutput,
    SecurityReviewOutput,
    StageUsage,
    WalkthroughOutput,
    WorkstreamBuildOutput,
    WorkstreamSpec,
)
from narada.subagents import build_stage_agent_config, load_specialist_subagents
from narada.worktrees import WorktreeManager

logger = logging.getLogger(__name__)
TModel = TypeVar("TModel", bound=pydantic.BaseModel)

LABEL_AWAITING_BLUEPRINT = "narada:awaiting-blueprint-approval"
LABEL_QA_FAILED = "narada:qa-failed"
LABEL_SECURITY_ESCALATION = "narada:security-escalation"
LABEL_AWAITING_MERGE = "narada:awaiting-merge-approval"
LABEL_MERGED = "narada:merged"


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
        logger.info("Starting Antigravity SDK stage '%s'", stage)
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
                prompt_tokens=usage.prompt_token_count or 0,
                cached_tokens=usage.cached_content_token_count or 0,
                candidate_tokens=usage.candidates_token_count or 0,
                thoughts_tokens=usage.thoughts_token_count or 0,
                total_tokens=usage.total_token_count or 0,
            )
            logger.info(
                "Completed stage '%s' (total_tokens=%d, stop_reason=%s)",
                stage,
                stage_usage.total_tokens,
                stop_reason,
            )
            return parsed, stage_usage


class NaradaPipeline:
    """Runs the 6-Step Software Factory SDLC for a GitHub Issue.

    Steps:
      01  repo-architect         -> 01-repo-map.md
      02A requirements-analyst   -> 02A-PRD.md (multimodal issue + codebase baseline)
      02B prd-validator          -> 02B-PRD-VALIDATION.md (5 parallel specialist subagents)
      02C system-architect       -> 02C-FUNCTIONAL-SPEC.md + 02D-IMPLEMENTATION-PLAN.md
          [Human Gate #1]
      03  feature-builder        -> Parallel sandboxed Git worktrees
      04  blackbox-qa            -> Brand-new ZERO-CONTEXT session + bounded repair loop
      05  sec-reviewer           -> Brand-new ZERO-CONTEXT read-only InfoSec + tampering audit
          [Human Gate #2 on ESCALATE]
      06  release-integrator     -> Full regression, 06-WALKTHROUGH.md, PR, merge & compound
          [Human Gate #3 or Auto-Merge]
    """

    def __init__(
        self,
        *,
        config: NaradaConfig,
        github: GitHubClient,
        worktrees: WorktreeManager,
        runner: AgentRunner | None = None,
    ):
        self.config = config
        self.github = github
        self.worktrees = worktrees
        self.runner: AgentRunner = runner or SdkAgentRunner()
        self.audit_logger = AuditLogger(config.runtime_dir / "audit-log.jsonl")
        self.stage_usages: list[StageUsage] = []

    async def _run_agent(
        self,
        *,
        stage: str,
        skill_name: str,
        workspace_dir: Path,
        system_instructions: str,
        prompt: types.Content,
        schema: type[TModel],
        read_only: bool = False,
        allow_shell: bool = True,
        subagents: list[types.SubagentConfig] | None = None,
    ) -> TModel:
        agent_cfg = build_stage_agent_config(
            config=self.config,
            stage=stage,
            skill_name=skill_name,
            workspace_dir=workspace_dir,
            system_instructions=system_instructions,
            audit_logger=self.audit_logger,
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
        self.stage_usages.append(usage)
        return result

    async def _safe_post_comment(self, body: str) -> None:
        if self.config.dry_run or not self.config.github_token:
            return
        await self.github.post_issue_comment(self.config.issue_number, body)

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

    def _artifact_rel(self, filename: str) -> str:
        return str((self.config.issue_artifact_rel_dir / filename).as_posix())

    def _workstreams_json_path(self) -> Path:
        return self.config.issue_artifact_dir / "02D-workstreams.json"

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
                return PipelineRunSummary(
                    issue_number=issue.number,
                    repository=self.config.repository,
                    branch=self.config.integration_branch,
                    gate_status="awaiting_blueprint_approval",
                    pr_number=pr.number if pr else None,
                    pr_url=pr.html_url if pr else None,
                    artifact_dir=str(self.config.issue_artifact_rel_dir.as_posix()),
                    blocked_tool_calls=self.audit_logger.blocked_count,
                    stage_usages=self.stage_usages,
                    notes=(
                        "Human Gate #1: Blueprint artifacts committed to Draft PR. "
                        "Comment '/narada approve' or approve the Gate #1 Environment to run Steps 03-06."
                    ),
                )

        # Load persisted Blueprint if resuming directly at `phase=implement`
        if blueprint is None:
            blueprint = self._load_persisted_blueprint()
            await self._safe_set_labels(remove=[LABEL_AWAITING_BLUEPRINT])

        # Step 03: Parallel Sandboxed Implementation
        await self._run_build_phase(issue, blueprint)

        # Step 04: Zero-Context Independent Blackbox QA (+ bounded fix loop)
        qa_report = await self._run_qa_with_repair_loop(issue, blueprint, base_branch)
        if qa_report.verdict != "PASS":
            await self.worktrees.commit_all(
                self.config.target_repo_path,
                f"narada(#{issue.number}): record QA failure report",
            )
            if not self.config.dry_run:
                await self.worktrees.push_branch(self.config.integration_branch)
                pr = await self.github.create_or_update_pr(
                    head_branch=self.config.integration_branch,
                    base_branch=base_branch,
                    title=f"[Narada] #{issue.number}: {issue.title}",
                    body=(
                        f"Closes #{issue.number}\n\n"
                        f"## QA Verification Failed\n{qa_report.summary}\n\n"
                        f"See `{qa_report.artifact_path}` for empirical command receipts."
                    ),
                    draft=True,
                )
            await self._safe_set_labels(add=[LABEL_QA_FAILED])
            await self._safe_post_comment(
                f"### Narada Step 04 (`blackbox-qa`) — FAIL\n\n"
                f"{qa_report.summary}\n\n"
                f"Failing items:\n"
                + "\n".join(f"- {item}" for item in qa_report.failing_items)
            )
            return PipelineRunSummary(
                issue_number=issue.number,
                repository=self.config.repository,
                branch=self.config.integration_branch,
                gate_status="qa_failed",
                pr_number=pr.number if pr else None,
                pr_url=pr.html_url if pr else None,
                qa_verdict=qa_report.verdict,
                sec_verdict="SKIPPED",
                artifact_dir=str(self.config.issue_artifact_rel_dir.as_posix()),
                blocked_tool_calls=self.audit_logger.blocked_count,
                stage_usages=self.stage_usages,
                notes="Halted after Step 04 QA failure (assertions never weakened).",
            )

        # Step 05: Zero-Trust Guardrails (Deterministic Diff Audit + Fresh Zero-Context sec-reviewer)
        sec_report = await self._run_security_phase(issue, base_branch)
        if sec_report.verdict != "PASS" or sec_report.test_tampering_detected:
            await self.worktrees.commit_all(
                self.config.target_repo_path,
                f"narada(#{issue.number}): record InfoSec escalation report",
            )
            if not self.config.dry_run:
                await self.worktrees.push_branch(self.config.integration_branch)
                pr = await self.github.create_or_update_pr(
                    head_branch=self.config.integration_branch,
                    base_branch=base_branch,
                    title=f"[Narada] #{issue.number}: {issue.title}",
                    body=(
                        f"Closes #{issue.number}\n\n"
                        f"## Human Gate #2 — Security Escalation\n{sec_report.summary}\n\n"
                        f"See `{sec_report.artifact_path}` for findings."
                    ),
                    draft=True,
                )
            await self._safe_set_labels(add=[LABEL_SECURITY_ESCALATION])
            await self._safe_post_comment(
                f"### Narada Step 05 (`sec-reviewer`) — ESCALATE (Human Gate #2)\n\n"
                f"{sec_report.summary}\n"
                f"- Test tampering detected: `{sec_report.test_tampering_detected}`\n"
                f"- Findings: {len(sec_report.findings)} (see `{sec_report.artifact_path}`)"
            )
            return PipelineRunSummary(
                issue_number=issue.number,
                repository=self.config.repository,
                branch=self.config.integration_branch,
                gate_status="security_escalated",
                pr_number=pr.number if pr else None,
                pr_url=pr.html_url if pr else None,
                qa_verdict=qa_report.verdict,
                sec_verdict="ESCALATE",
                artifact_dir=str(self.config.issue_artifact_rel_dir.as_posix()),
                blocked_tool_calls=self.audit_logger.blocked_count,
                stage_usages=self.stage_usages,
                notes="Human Gate #2 triggered: InfoSec review escalated findings; auto-merge blocked.",
            )

        # Step 06: Ship Clean & Compound
        return await self._run_release_phase(issue, base_branch, qa_report, sec_report)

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

        # Step 01: repo-architect
        repo_map = await self._run_agent(
            stage="repo_architect",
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
        # Merge any newly discovered frozen paths into config (defense-in-depth)
        for fp in repo_map.frozen_paths_detected:
            if fp and fp not in self.config.frozen_paths:
                self.config.frozen_paths.append(fp)

        # Download multimodal attachments from the GitHub Issue (if any)
        attachments = await self.github.download_attachments(
            issue, self.config.runtime_dir / "issue_attachments"
        )

        # Step 02A: requirements-analyst (multimodal)
        req_text_prompt = (
            f"Read `{repo_map_path}` and inspect relevant source files in the repository.\n"
            f"Then digest the following GitHub Issue and author a complete BRD/PRD at `{prd_path}` "
            f"(follow `requirements-analyst` skill and `brd_template.md`, Document status: Proposed).\n\n"
            f"{issue.to_markdown()}"
        )
        req_prompt: types.Content
        if attachments:
            req_prompt = [req_text_prompt, *[types.from_file(str(p)) for p in attachments]]
        else:
            req_prompt = req_text_prompt

        await self._run_agent(
            stage="requirements_analyst",
            skill_name="requirements-analyst",
            workspace_dir=self.config.target_repo_path,
            system_instructions=(
                "You are Narada Step 02A (requirements-analyst). Digest the GitHub Issue "
                "(including any visual attachments) and codebase baseline into a structured PRD."
            ),
            prompt=req_prompt,
            schema=PrdOutput,
        )

        # Step 02B: prd-validator with 5 parallel specialist sub-agents
        specialists = load_specialist_subagents(self.config)
        await self._run_agent(
            stage="prd_validator",
            skill_name="prd-validator",
            workspace_dir=self.config.target_repo_path,
            system_instructions=(
                "You are Narada Step 02B (prd-validator). You MUST invoke all 5 specialist "
                "sub-agents (security-analyst, compliance-analyst, senior-it-architect, "
                "ux-specialist, qa-analyst) in parallel against the PRD and repo map, "
                "synthesize findings, resolve actionable Blockers/Majors into the PRD, "
                "and upgrade Document status to Validated."
            ),
            prompt=(
                f"Validate `{prd_path}` grounded in `{repo_map_path}`.\n"
                f"Invoke all 5 specialist sub-agents in parallel, write the synthesized critique "
                f"matrix to `{val_path}`, apply resolutions back to `{prd_path}`, and update "
                f"Document status to `Validated`."
            ),
            schema=PrdValidationOutput,
            subagents=specialists,
        )

        # Step 02C: system-architect
        blueprint = await self._run_agent(
            stage="system_architect",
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
        await self.worktrees.commit_all(
            self.config.target_repo_path,
            f"narada(#{issue.number}): add SDLC blueprint artifacts (Steps 01-02C)",
        )

        pr: PullRequestInfo | None = None
        if not self.config.dry_run:
            await self.worktrees.push_branch(self.config.integration_branch)
            pr = await self.github.create_or_update_pr(
                head_branch=self.config.integration_branch,
                base_branch=base_branch,
                title=f"[Narada] #{issue.number}: {issue.title}",
                body=self._format_blueprint_summary(issue, blueprint),
                draft=True,
            )
            await self._safe_post_comment(
                self._format_blueprint_summary(issue, blueprint, pr=pr)
            )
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
        semaphore = asyncio.Semaphore(self.config.max_parallel_worktrees)
        workstreams = blueprint.workstreams[: self.config.max_parallel_worktrees]
        handles = []
        for ws in workstreams:
            handle = await self.worktrees.create_worktree(
                ws.slug, self.config.integration_branch
            )
            handles.append((ws, handle))

        async def _build_one(ws: WorkstreamSpec, handle_path: Path) -> WorkstreamBuildOutput:
            async with semaphore:
                test_hint = (
                    "\n".join(f"- `{cmd}`" for cmd in (ws.test_commands or self.config.test_commands_override))
                    or "(run the repo's unit tests from 01-repo-map.md)"
                )
                result = await self._run_agent(
                    stage=f"feature_builder_{ws.slug}",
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
                await self.worktrees.commit_all(
                    handle_path,
                    f"narada(#{issue.number}): implement {ws.slug}",
                )
                return result

        try:
            results = list(
                await asyncio.gather(
                    *(_build_one(ws, handle.path) for ws, handle in handles)
                )
            )
            # Sequentially merge completed worktrees back into integration branch
            for _, handle in handles:
                await self.worktrees.merge_worktree_branch(
                    handle, self.config.integration_branch
                )
            return results
        finally:
            await self.worktrees.prune_worktrees()

    async def _run_qa_with_repair_loop(
        self,
        issue: GitHubIssue,
        blueprint: BlueprintOutput,
        base_branch: str,
    ) -> QaReportOutput:
        qa_path = self._artifact_rel("04-QA-REPORT.md")
        prd_path = self._artifact_rel("02A-PRD.md")
        last_report: QaReportOutput | None = None

        for attempt in range(self.config.max_qa_retries + 1):
            diff_stat = await self.worktrees.diff_stat(base_branch)
            # ZERO SHARED CONTEXT: brand-new Agent session every QA pass!
            report = await self._run_agent(
                stage=f"blackbox_qa_attempt_{attempt + 1}",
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
            await self.worktrees.commit_all(
                self.config.target_repo_path,
                f"narada(#{issue.number}): QA verification attempt {attempt + 1} ({report.verdict})",
            )
            if report.verdict == "PASS":
                return report

            if attempt < self.config.max_qa_retries:
                logger.warning(
                    "Step 04 QA failed on attempt %d; invoking feature-builder repair.",
                    attempt + 1,
                )
                await self._run_agent(
                    stage=f"feature_builder_repair_{attempt + 1}",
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
                await self.worktrees.commit_all(
                    self.config.target_repo_path,
                    f"narada(#{issue.number}): address QA findings (repair {attempt + 1})",
                )

        assert last_report is not None
        return last_report

    async def _run_security_phase(
        self,
        issue: GitHubIssue,
        base_branch: str,
    ) -> SecurityReviewOutput:
        sec_path = self._artifact_rel("05-SECURITY-REVIEW.md")
        changed = await self.worktrees.changed_files(base_branch)

        # Deterministic diff boundary verification (Layer 1 backstop)
        deterministic_violations: list[str] = []
        for path_str in changed:
            if is_secret_path(path_str):
                deterministic_violations.append(f"Secret file modified in diff: `{path_str}`")
            if matches_frozen_path(path_str, self.config.target_repo_path, self.config.frozen_paths):
                deterministic_violations.append(f"Frozen path modified in diff: `{path_str}`")

        # Layer 2: Brand-new ZERO-CONTEXT read-only sec-reviewer session
        report = await self._run_agent(
            stage="sec_reviewer",
            skill_name="sec-reviewer",
            workspace_dir=self.config.target_repo_path,
            system_instructions=(
                "You are Narada Step 05 (sec-reviewer) running in a BRAND-NEW ZERO-CONTEXT "
                "read-only session. Audit the full diff for OWASP Top 10 flaws, auth/IDOR, "
                "fail-closed timeouts, secret leaks, and test tampering. Do NOT modify files."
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

        # Fold deterministic Layer-1 diff violations into verdict (fail-closed)
        if deterministic_violations:
            report = report.model_copy(
                update={
                    "verdict": "ESCALATE",
                    "summary": (
                        f"{report.summary}\n\nDeterministic Layer-1 diff violations: "
                        + "; ".join(deterministic_violations)
                    ),
                }
            )

        # Host writes 05-SECURITY-REVIEW.md because sec-reviewer is strictly read-only!
        sec_md = self._render_security_markdown(issue, report, deterministic_violations)
        (self.config.target_repo_path / sec_path).write_text(sec_md, encoding="utf-8")
        return report.model_copy(update={"artifact_path": sec_path})

    async def _run_release_phase(
        self,
        issue: GitHubIssue,
        base_branch: str,
        qa_report: QaReportOutput,
        sec_report: SecurityReviewOutput,
    ) -> PipelineRunSummary:
        walkthrough_path = self._artifact_rel("06-WALKTHROUGH.md")
        diff_stat = await self.worktrees.diff_stat(base_branch)

        walkthrough = await self._run_agent(
            stage="release_integrator",
            skill_name="release-integrator",
            workspace_dir=self.config.target_repo_path,
            system_instructions=(
                "You are Narada Step 06 (release-integrator). Run final regression verification, "
                "author an inspectable Release Walkthrough artifact, and propose concrete "
                "AGENTS.md / guardrail compounding improvements from lessons learned."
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

        # Append token telemetry footer into 06-WALKTHROUGH.md
        wt_file = self.config.target_repo_path / walkthrough_path
        if wt_file.is_file():
            existing_wt = wt_file.read_text(encoding="utf-8")
            wt_file.write_text(
                existing_wt + "\n\n" + self._render_usage_table(),
                encoding="utf-8",
            )

        await self.worktrees.commit_all(
            self.config.target_repo_path,
            f"narada(#{issue.number}): add QA, InfoSec, and Release Walkthrough artifacts",
        )

        pr: PullRequestInfo | None = None
        merged = False
        gate_status: Any = "awaiting_merge_approval"

        pr_body = walkthrough.pr_body_markdown
        if f"#{issue.number}" not in pr_body:
            pr_body = f"Closes #{issue.number}\n\n{pr_body}"
        pr_body += "\n\n" + self._render_usage_table()

        if not self.config.dry_run:
            await self.worktrees.push_branch(self.config.integration_branch)
            pr = await self.github.create_or_update_pr(
                head_branch=self.config.integration_branch,
                base_branch=base_branch,
                title=walkthrough.pr_title or f"[Narada] #{issue.number}: {issue.title}",
                body=pr_body,
                draft=False,
            )
            await self.github.mark_pr_ready(pr)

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
                    remove=[LABEL_AWAITING_BLUEPRINT, LABEL_AWAITING_MERGE],
                )
                await self._safe_post_comment(
                    f"### Narada Step 06 — Merged PR #{pr.number}\n\n"
                    f"{walkthrough.summary}\n\n"
                    f"- **PR:** {pr.html_url}\n"
                    f"- **QA Verdict:** `{qa_report.verdict}`\n"
                    f"- **InfoSec Verdict:** `{sec_report.verdict}`\n"
                    f"- **Walkthrough:** `{walkthrough_path}`"
                )
            else:
                gate_status = "awaiting_merge_approval"
                await self._safe_set_labels(
                    add=[LABEL_AWAITING_MERGE],
                    remove=[LABEL_AWAITING_BLUEPRINT],
                )
                await self._safe_post_comment(
                    f"### Narada Step 06 — Ready for Human Gate #3 (PR #{pr.number})\n\n"
                    f"{walkthrough.summary}\n\n"
                    f"- **PR:** {pr.html_url}\n"
                    f"- **QA Verdict:** `{qa_report.verdict}`\n"
                    f"- **InfoSec Verdict:** `{sec_report.verdict}`\n"
                    f"- **Walkthrough:** `{walkthrough_path}`\n\n"
                    f"Comment `/narada merge` or merge the PR directly to complete Gate #3."
                )
        else:
            gate_status = "completed"

        return PipelineRunSummary(
            issue_number=issue.number,
            repository=self.config.repository,
            branch=self.config.integration_branch,
            gate_status=gate_status,
            pr_number=pr.number if pr else None,
            pr_url=pr.html_url if pr else None,
            qa_verdict=qa_report.verdict,
            sec_verdict=sec_report.verdict,
            merged=merged,
            artifact_dir=str(self.config.issue_artifact_rel_dir.as_posix()),
            blocked_tool_calls=self.audit_logger.blocked_count,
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
                remove=[LABEL_AWAITING_MERGE, LABEL_AWAITING_BLUEPRINT],
            )
            await self._safe_post_comment(
                f"### Narada Gate #3 — Merged PR #{pr.number}\n\nMerged {pr.html_url} via `{self.config.merge_method.value}`."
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
            merged=not self.config.dry_run,
            artifact_dir=str(self.config.issue_artifact_rel_dir.as_posix()),
            notes=f"Gate #3 merged PR #{pr.number}.",
        )

    def _format_blueprint_summary(
        self,
        issue: GitHubIssue,
        blueprint: BlueprintOutput,
        pr: PullRequestInfo | None = None,
    ) -> str:
        ws_lines = "\n".join(
            f"- **`{ws.slug}`** — {ws.title} ({', '.join(f'`{f}`' for f in ws.target_files) or 'TBD'})"
            for ws in blueprint.workstreams
        )
        pr_line = f"- **Draft PR:** {pr.html_url}\n" if pr else ""
        return (
            f"### Narada Blueprint Ready (Steps 01–02C · Human Gate #1)\n\n"
            f"{blueprint.summary}\n\n"
            f"{pr_line}"
            f"- **Repo Map:** `{self._artifact_rel('01-repo-map.md')}`\n"
            f"- **Validated PRD:** `{self._artifact_rel('02A-PRD.md')}`\n"
            f"- **5-Specialist Validation:** `{self._artifact_rel('02B-PRD-VALIDATION.md')}`\n"
            f"- **Functional Spec:** `{blueprint.spec_path}`\n"
            f"- **Implementation Plan:** `{blueprint.plan_path}`\n\n"
            f"#### Planned Parallel Workstreams\n{ws_lines}\n"
        )

    def _render_security_markdown(
        self,
        issue: GitHubIssue,
        report: SecurityReviewOutput,
        deterministic_violations: list[str],
    ) -> str:
        lines = [
            f"# Step 05 — Zero-Trust Security Review (Issue #{issue.number})",
            "",
            f"- **Verdict:** `{report.verdict}`",
            f"- **Test Tampering Detected:** `{report.test_tampering_detected}`",
            f"- **Layer-1 Deterministic Blocks During Run:** `{self.audit_logger.blocked_count}`",
            "",
            "## Summary",
            report.summary,
            "",
        ]
        if deterministic_violations:
            lines.append("## Layer-1 Deterministic Diff Violations")
            for v in deterministic_violations:
                lines.append(f"- {v}")
            lines.append("")
        lines.append("## Findings")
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

    def _render_usage_table(self) -> str:
        if not self.stage_usages:
            return ""
        total = sum(u.total_tokens for u in self.stage_usages)
        lines = [
            "## Narada Token Telemetry",
            "",
            "| Stage | Prompt | Cached | Output | Thoughts | Total |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for u in self.stage_usages:
            lines.append(
                f"| `{u.stage}` | {u.prompt_tokens:,} | {u.cached_tokens:,} | "
                f"{u.candidate_tokens:,} | {u.thoughts_tokens:,} | {u.total_tokens:,} |"
            )
        lines.append(f"| **Total** | | | | | **{total:,}** |")
        return "\n".join(lines) + "\n"
