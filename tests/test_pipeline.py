"""End-to-end tests for NaradaPipeline v0.2.1: telemetry, Neon specialists, and 2-sandbox Carbon & Neon reviews."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import pydantic
import pytest
from google.antigravity import LocalAgentConfig, types

from narada.config import (
    CrossReviewConfig,
    CrossReviewMode,
    CrossReviewProvider,
    GateMode,
    NaradaConfig,
    PipelinePhase,
)
from narada.github_client import GitHubIssue, PullRequestInfo
from narada.pipeline import (
    LABEL_AWAITING_BLUEPRINT,
    LABEL_AWAITING_MERGE,
    LABEL_MERGED,
    LABEL_RELEASE_BLOCKED,
    LABEL_SECURITY_ESCALATION,
    NaradaPipeline,
)
from narada.schemas import (
    BlueprintOutput,
    PrdOutput,
    PrdValidationOutput,
    QaReceipt,
    QaReportOutput,
    ReleaseAuditOutput,
    ReleaseAuditRisk,
    RepoMapOutput,
    SecurityFinding,
    SecurityReviewOutput,
    SpecialistFinding,
    SpecialistReviewOutput,
    StageUsage,
    WalkthroughOutput,
    WorkstreamBuildOutput,
    WorkstreamSpec,
)
from narada.subagents import SPECIALIST_AGENT_NAMES
from narada.worktrees import WorktreeManager


def _create_repo_with_origin(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)

    repo = tmp_path / "target"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    (repo / "README.md").write_text("# Target App\n", encoding="utf-8")
    (repo / "ledger").mkdir()
    (repo / "ledger" / "core.py").write_text("FROZEN = True\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=repo, check=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=repo, check=True, capture_output=True)
    return repo


class FakeGitHub:
    def __init__(self, issue_number: int = 10, repository: str = "org/target"):
        self.repository = repository
        self.issue = GitHubIssue(
            number=issue_number,
            title="Add fraud screening endpoint",
            body="Screen suspicious payments before settlement.",
            state="open",
            html_url=f"https://github.com/{repository}/issues/{issue_number}",
            author="dev",
            labels=["Narada"],
        )
        self.comments: list[str] = []
        self.updated_comments: dict[int, list[str]] = {}
        self.labels_added: list[str] = []
        self.labels_removed: list[str] = []
        self.open_pr: PullRequestInfo | None = None
        self.merged_prs: list[int] = []

    def blob_url(self, ref: str, rel_path: str) -> str:
        return f"https://github.com/{self.repository}/blob/{ref}/{rel_path.lstrip('/')}"

    def commit_url(self, sha: str) -> str:
        return f"https://github.com/{self.repository}/commit/{sha}"

    async def get_default_branch(self) -> str:
        return "main"

    async def get_issue(self, issue_number: int) -> GitHubIssue:
        return self.issue

    async def download_attachments(self, issue: GitHubIssue, dest_dir: Path) -> list[Path]:
        return []

    async def post_issue_comment(self, issue_number: int, body: str) -> dict[str, Any]:
        self.comments.append(body)
        return {"id": len(self.comments)}

    async def update_issue_comment(self, comment_id: int, body: str) -> dict[str, Any]:
        self.updated_comments.setdefault(comment_id, []).append(body)
        if 1 <= comment_id <= len(self.comments):
            self.comments[comment_id - 1] = body
        return {"id": comment_id, "body": body}

    async def add_labels(self, issue_number: int, labels: list[str]) -> None:
        self.labels_added.extend(labels)

    async def remove_label(self, issue_number: int, label: str) -> None:
        self.labels_removed.append(label)

    async def find_open_pr(self, head_branch: str) -> PullRequestInfo | None:
        return self.open_pr

    async def create_or_update_pr(
        self,
        *,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
        draft: bool = False,
    ) -> PullRequestInfo:
        self.open_pr = PullRequestInfo(
            number=77,
            html_url=f"https://github.com/{self.repository}/pull/77",
            node_id="PR_77",
            state="open",
            draft=draft,
            head_ref=head_branch,
            base_ref=base_branch,
        )
        return self.open_pr

    async def mark_pr_ready(self, pr: PullRequestInfo) -> None:
        if self.open_pr:
            self.open_pr.draft = False

    async def merge_pr(
        self,
        *,
        pr_number: int,
        merge_method: str = "squash",
        commit_title: str | None = None,
    ) -> dict[str, Any]:
        self.merged_prs.append(pr_number)
        return {"merged": True}


class FakeCrossReviewer:
    """Simulates optional GEAP Model Garden non-1P reviews (when explicitly enabled)."""

    def __init__(
        self,
        *,
        available: bool = True,
        sec_verdict: str = "PASS",
        release_verdict: str = "APPROVE",
    ):
        self.available = available
        self.sec_verdict = sec_verdict
        self.release_verdict = release_verdict
        self.invoked: list[tuple[str, str]] = []

    def is_available(self) -> tuple[bool, str]:
        if self.available:
            return True, "project=demo-gcp, location=global, provider=vertex_anthropic"
        return False, "No GCP ADC configured in test"

    async def review(
        self,
        *,
        stage: str,
        model: str,
        system_instructions: str,
        prompt: str,
        schema: type[pydantic.BaseModel],
    ) -> tuple[Any, StageUsage]:
        self.invoked.append((stage, model))
        usage = StageUsage(
            stage=stage,
            model=model,
            provider="geap:vertex_anthropic",
            prompt_tokens=1200,
            candidate_tokens=150,
            total_tokens=1350,
        )
        if stage == "sec_reviewer_cross":
            findings = (
                [
                    SecurityFinding(
                        severity="High",
                        category="IDOR",
                        location="fraud_service.py:1",
                        description="Missing tenant check on payment record.",
                        remediation="Enforce account ownership check against JWT subject.",
                    )
                ]
                if self.sec_verdict == "ESCALATE"
                else []
            )
            return (
                SecurityReviewOutput(
                    verdict=self.sec_verdict,
                    test_tampering_detected=False,
                    summary=f"Cross-family GEAP audit: {self.sec_verdict}",
                    findings=findings,
                ),
                usage,
            )

        if stage == "release_auditor_cross":
            risks = (
                [
                    ReleaseAuditRisk(
                        severity="High",
                        area="Rollback",
                        description="Destructive migration lacks down-migration.",
                        recommendation="Use expand-and-contract migration pattern.",
                    )
                ]
                if self.release_verdict == "BLOCK"
                else []
            )
            return (
                ReleaseAuditOutput(
                    verdict=self.release_verdict,
                    summary=f"Cross-family GEAP release audit: {self.release_verdict}",
                    spec_drift_items=[],
                    risks=risks,
                    compounding_suggestions=["Document fraud timeout bound in AGENTS.md"],
                ),
                usage,
            )

        raise AssertionError(f"Unexpected cross-review stage: {stage}")


class FakeSdkRunner:
    """Simulates isolated Antigravity SDK sessions while asserting architectural invariants."""

    def __init__(
        self,
        *,
        fail_first_qa: bool = False,
        sec_verdict: str = "PASS",
        sec2_verdict: str = "PASS",
        release2_verdict: str = "APPROVE",
        touch_frozen_path: bool = False,
    ):
        self.fail_first_qa = fail_first_qa
        self.sec_verdict = sec_verdict
        self.sec2_verdict = sec2_verdict
        self.release2_verdict = release2_verdict
        self.touch_frozen_path = touch_frozen_path
        self.invoked_stages: list[str] = []
        self.seen_app_data_dirs: dict[str, str] = {}
        self.seen_workspaces: dict[str, str] = {}
        self.seen_models: dict[str, str] = {}
        self.seen_readonly: dict[str, bool] = {}

    async def run_stage(
        self,
        *,
        stage: str,
        agent_config: LocalAgentConfig,
        prompt: types.Content,
        schema: type[pydantic.BaseModel],
    ) -> tuple[Any, StageUsage]:
        self.invoked_stages.append(stage)
        assert agent_config.app_data_dir is not None
        self.seen_app_data_dirs[stage] = agent_config.app_data_dir
        ws = Path(agent_config.workspaces[0])
        self.seen_workspaces[stage] = str(ws)
        model_name = str(agent_config.model or "")
        self.seen_models[stage] = model_name
        enabled = agent_config.capabilities.enabled_tools or []
        self.seen_readonly[stage] = (
            types.BuiltinTools.CREATE_FILE not in enabled
            and types.BuiltinTools.EDIT_FILE not in enabled
        )
        art_rel = "docs/narada/issue-10"
        art_dir = ws / art_rel
        usage = StageUsage(
            stage=stage,
            model=model_name,
            provider="antigravity-sdk",
            prompt_tokens=100,
            candidate_tokens=50,
            total_tokens=150,
        )

        if stage == "repo_architect":
            art_dir.mkdir(parents=True, exist_ok=True)
            (art_dir / "01-repo-map.md").write_text("# Repo Map\n", encoding="utf-8")
            return RepoMapOutput(
                summary="Python repo with frozen ledger/",
                languages=["python"],
                test_commands=["pytest -q"],
                frozen_paths_detected=["ledger/"],
                artifact_path=f"{art_rel}/01-repo-map.md",
            ), usage

        if stage == "requirements_analyst":
            art_dir.mkdir(parents=True, exist_ok=True)
            (art_dir / "02A-PRD.md").write_text("# PRD\nDocument status: Proposed\n", encoding="utf-8")
            return PrdOutput(
                title="Fraud Screening",
                requirement_ids=["BR-01", "BR-02"],
                assumptions=["Synchronous screening timeout <= 20s"],
                artifact_path=f"{art_rel}/02A-PRD.md",
            ), usage

        if stage.startswith("specialist_"):
            spec_name = stage.removeprefix("specialist_").replace("_", "-")
            return SpecialistReviewOutput(
                agent_name=spec_name,
                job_summary=f"Audited PRD from {spec_name} perspective.",
                majors=[
                    SpecialistFinding(
                        severity="Major",
                        section="BR-01",
                        summary=f"Add {spec_name} acceptance check",
                        mitigation="Document explicit bound in PRD",
                    )
                ],
                markdown_report=f"# Review by {spec_name}\n\nChecked BR-01 and BR-02.",
            ), usage

        if stage == "prd_validator":
            art_dir.mkdir(parents=True, exist_ok=True)
            (art_dir / "02B-PRD-VALIDATION.md").write_text("# Validated\n", encoding="utf-8")
            (art_dir / "02A-PRD.md").write_text("# PRD\nDocument status: Validated\n", encoding="utf-8")
            return PrdValidationOutput(
                status="Validated",
                summary="Synthesized 5 Neon specialist critiques into Validated PRD.",
                specialists_invoked=list(SPECIALIST_AGENT_NAMES),
                artifact_path=f"{art_rel}/02B-PRD-VALIDATION.md",
            ), usage

        if stage == "system_architect":
            art_dir.mkdir(parents=True, exist_ok=True)
            (art_dir / "02C-FUNCTIONAL-SPEC.md").write_text(
                "# Spec\n```mermaid\nflowchart LR\nA-->B\n```\n", encoding="utf-8"
            )
            (art_dir / "02D-IMPLEMENTATION-PLAN.md").write_text("# Plan\n", encoding="utf-8")
            return BlueprintOutput(
                summary="2 disjoint workstreams",
                spec_path=f"{art_rel}/02C-FUNCTIONAL-SPEC.md",
                plan_path=f"{art_rel}/02D-IMPLEMENTATION-PLAN.md",
                workstreams=[
                    WorkstreamSpec(
                        slug="fraud-service",
                        title="Fraud service",
                        description="Add fraud detector",
                        target_files=["fraud/detector.py"],
                        test_commands=["pytest -q"],
                    ),
                    WorkstreamSpec(
                        slug="ui-banner",
                        title="Hold banner",
                        description="Add calm hold UI",
                        target_files=["ui/banner.py"],
                        test_commands=["pytest -q"],
                    ),
                ],
                frozen_paths=["ledger/"],
            ), usage

        if stage.startswith("feature_builder_"):
            slug = stage.removeprefix("feature_builder_")
            target = ws / f"{slug.replace('-', '_')}.py"
            target.write_text(f"IMPLEMENTED = '{slug}'\n", encoding="utf-8")
            if self.touch_frozen_path and slug == "fraud-service":
                (ws / "ledger" / "core.py").write_text("TAMPERED = True\n", encoding="utf-8")
            return WorkstreamBuildOutput(
                slug=slug,
                summary=f"Built {slug}",
                files_changed=[target.name],
                tests_run=["pytest -q"],
                tests_passed=True,
            ), usage

        if stage.startswith("blackbox_qa_attempt_"):
            attempt = int(stage.rsplit("_", 1)[-1])
            verdict = "FAIL" if (self.fail_first_qa and attempt == 1) else "PASS"
            art_dir.mkdir(parents=True, exist_ok=True)
            (art_dir / "04-QA-REPORT.md").write_text(f"# QA ({verdict})\n", encoding="utf-8")
            return QaReportOutput(
                verdict=verdict,
                summary=f"QA attempt {attempt}: {verdict}",
                receipts=[
                    QaReceipt(
                        command="pytest -q",
                        exit_code=0 if verdict == "PASS" else 1,
                        summary=verdict,
                    )
                ],
                failing_items=["timeout fallback missing"] if verdict == "FAIL" else [],
                artifact_path=f"{art_rel}/04-QA-REPORT.md",
            ), usage

        if stage in ("sec_reviewer_primary", "sec_reviewer_cross", "sec_reviewer_cross_fallback"):
            # Verify the read-only sandbox contains committed repo + QA files
            assert (ws / "fraud_service.py").is_file()
            assert (ws / art_rel / "04-QA-REPORT.md").is_file()
            is_primary = stage == "sec_reviewer_primary"
            verdict = self.sec_verdict if is_primary else self.sec2_verdict
            findings = (
                [
                    SecurityFinding(
                        severity="High",
                        category="Auth" if is_primary else "IDOR",
                        location="fraud_service.py:1",
                        description=(
                            "Missing JWT check"
                            if is_primary
                            else "Missing tenant check on payment record."
                        ),
                        remediation="Verify Bearer token and tenant ownership",
                    )
                ]
                if verdict == "ESCALATE"
                else []
            )
            return SecurityReviewOutput(
                verdict=verdict,
                test_tampering_detected=False,
                summary=f"1P sandboxed security review ({model_name}): {verdict}",
                findings=findings,
                artifact_path=f"{art_rel}/05-SECURITY-REVIEW.md",
            ), usage

        if stage in ("release_auditor_cross", "release_auditor_cross_fallback"):
            # Verify the isolated release audit sandbox contains committed Step 05 security review
            assert (ws / art_rel / "05-SECURITY-REVIEW.md").is_file()
            risks = (
                [
                    ReleaseAuditRisk(
                        severity="High",
                        area="Rollback",
                        description="Destructive migration lacks down-migration.",
                        recommendation="Use expand-and-contract migration pattern.",
                    )
                ]
                if self.release2_verdict == "BLOCK"
                else []
            )
            return ReleaseAuditOutput(
                verdict=self.release2_verdict,
                summary=f"1P sandboxed release audit ({model_name}): {self.release2_verdict}",
                spec_drift_items=[],
                risks=risks,
                compounding_suggestions=["Pin release checks in AGENTS.md"],
            ), usage

        if stage == "release_integrator":
            art_dir.mkdir(parents=True, exist_ok=True)
            (art_dir / "06-WALKTHROUGH.md").write_text("# Walkthrough\n", encoding="utf-8")
            return WalkthroughOutput(
                summary="All checks passed and ready to ship.",
                pr_title="[Narada] #10: Add fraud screening endpoint",
                pr_body_markdown="Closes #10\n\nImplemented fraud screening.",
                compounding_proposals=["Document 20s timeout bound in AGENTS.md"],
                artifact_path=f"{art_rel}/06-WALKTHROUGH.md",
            ), usage

        raise AssertionError(f"Unexpected stage: {stage}")


async def test_autonomous_end_to_end_merges_with_two_sandboxes_carbon_and_neon(
    tmp_path: Path,
) -> None:
    repo = _create_repo_with_origin(tmp_path)
    gh = FakeGitHub(issue_number=10)
    runner = FakeSdkRunner(fail_first_qa=True)
    cfg = NaradaConfig(
        issue_number=10,
        repository="org/target",
        target_repo_path=repo,
        base_branch="main",
        github_token="tok",
        gemini_api_key="key",
        gate_mode=GateMode.AUTONOMOUS,
        auto_merge=True,
    )
    wt_mgr = WorktreeManager(repo, 10)
    pipeline = NaradaPipeline(
        config=cfg,
        github=gh,  # type: ignore[arg-type]
        worktrees=wt_mgr,
        runner=runner,
    )
    summary = await pipeline.run()

    assert summary.gate_status == "merged"
    assert summary.merged is True
    assert summary.qa_verdict == "PASS"
    assert summary.sec_verdict == "PASS"
    assert summary.release_audit_verdict == "APPROVE"
    assert summary.tracker_comment_id == 1
    assert gh.merged_prs == [77]
    assert LABEL_MERGED in gh.labels_added

    # Verify explicit pinned 1P model roster across every stage + 5 Neon specialists
    assert runner.seen_models["repo_architect"] == "gemini-4-carbon"
    assert runner.seen_models["requirements_analyst"] == "gemini-4-carbon"
    for spec_name in SPECIALIST_AGENT_NAMES:
        stage_id = f"specialist_{spec_name.replace('-', '_')}"
        assert runner.seen_models[stage_id] == "gemini-4-neon"
        assert (repo / f"docs/narada/issue-10/02B-reviews/{spec_name}.md").is_file()
    assert runner.seen_models["prd_validator"] == "gemini-4-carbon"
    assert runner.seen_models["system_architect"] == "gemini-4-carbon"
    assert runner.seen_models["feature_builder_fraud-service"] == "gemini-4-neon"
    assert runner.seen_models["feature_builder_ui-banner"] == "gemini-4-neon"
    assert runner.seen_models["feature_builder_repair_1"] == "gemini-4-neon"
    assert runner.seen_models["blackbox_qa_attempt_1"] == "gemini-4-hydrogen"
    assert runner.seen_models["blackbox_qa_attempt_2"] == "gemini-4-hydrogen"

    # Step 05: TWO different models (Carbon & Neon) in TWO completely separate read-only sandboxes!
    assert runner.seen_models["sec_reviewer_primary"] == "gemini-4-carbon"
    assert runner.seen_models["sec_reviewer_cross"] == "gemini-4-neon"
    assert runner.seen_readonly["sec_reviewer_primary"] is True
    assert runner.seen_readonly["sec_reviewer_cross"] is True
    sec_ws1 = Path(runner.seen_workspaces["sec_reviewer_primary"])
    sec_ws2 = Path(runner.seen_workspaces["sec_reviewer_cross"])
    assert sec_ws1 != sec_ws2
    assert sec_ws1 != repo and sec_ws2 != repo
    assert not sec_ws1.is_relative_to(repo)
    assert not sec_ws2.is_relative_to(repo)
    assert runner.seen_app_data_dirs["sec_reviewer_primary"] != runner.seen_app_data_dirs["sec_reviewer_cross"]

    # Step 06: TWO different models (Neon & Carbon) in TWO completely separate sandboxes!
    assert runner.seen_models["release_integrator"] == "gemini-4-neon"
    assert runner.seen_models["release_auditor_cross"] == "gemini-4-carbon"
    assert runner.seen_readonly["release_auditor_cross"] is True
    rel_ws1 = Path(runner.seen_workspaces["release_integrator"])
    rel_ws2 = Path(runner.seen_workspaces["release_auditor_cross"])
    assert rel_ws1 != rel_ws2
    assert not rel_ws2.is_relative_to(repo)
    assert runner.seen_app_data_dirs["release_integrator"] != runner.seen_app_data_dirs["release_auditor_cross"]

    # Sandboxes cleaned up cleanly after completion
    assert not wt_mgr.sandboxes_root.exists()

    # Verify live Progress Tracker updates + chronological step-by-step comments
    assert 1 in gh.updated_comments
    assert len(gh.updated_comments[1]) >= 6
    final_tracker = gh.comments[0]
    assert "Finished (merged)" in final_tracker
    assert "gemini-4-carbon" in final_tracker and "gemini-4-neon" in final_tracker

    all_comments_joined = "\n\n".join(gh.comments[1:])
    for heading in (
        "### Step 01 · `repo-architect`",
        "### Step 02A · `requirements-analyst`",
        "### Step 02B · 5 Parallel Specialist Sub-Agents + `prd-validator`",
        "### Step 02C · `system-architect`",
        "### Step 03 · `feature-builder`",
        "### Step 04 · `blackbox-qa`",
        "### Step 05 · Dual `sec-reviewer` (2 Isolated Sandboxes",
        "### Step 06 · Dual `release-integrator` (2 Isolated Sandboxes",
    ):
        assert heading in all_comments_joined, f"Missing chronological comment: {heading}"
    assert "sec-sandbox-1 (read-only)" in all_comments_joined
    assert "sec-sandbox-2 (read-only)" in all_comments_joined
    assert "release-audit-sandbox-2 (read-only)" in all_comments_joined

    # Verify every blob link uses a real 40-char commit SHA that exists in git
    blob_shas = re.findall(r"https://github\.com/org/target/blob/([0-9a-f]{40})/", all_comments_joined)
    assert len(blob_shas) >= 12
    for sha in set(blob_shas):
        chk = subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo)
        assert chk.returncode == 0, f"Referenced SHA {sha} not found in git repo!"

    # Verify dual-panel artifact files exist
    assert (repo / "docs/narada/issue-10/05-SECURITY-REVIEW.md").is_file()
    assert (repo / "docs/narada/issue-10/05-reviews/sec-reviewer-1-gemini-4-carbon.md").is_file()
    assert (repo / "docs/narada/issue-10/05-reviews/sec-reviewer-2-gemini-4-neon.md").is_file()
    assert (repo / "docs/narada/issue-10/06-WALKTHROUGH.md").is_file()
    assert (repo / "docs/narada/issue-10/06-reviews/release-audit-gemini-4-carbon.md").is_file()


async def test_gated_mode_pauses_at_gate1_and_gate3_then_merges(tmp_path: Path) -> None:
    repo = _create_repo_with_origin(tmp_path)
    gh = FakeGitHub(issue_number=10)
    runner = FakeSdkRunner()

    # Phase 1: Blueprint pauses at Human Gate #1
    cfg_bp = NaradaConfig(
        issue_number=10,
        repository="org/target",
        target_repo_path=repo,
        base_branch="main",
        github_token="tok",
        gemini_api_key="key",
        gate_mode=GateMode.GATED,
        phase=PipelinePhase.ALL,
    )
    s1 = await NaradaPipeline(
        config=cfg_bp,
        github=gh,  # type: ignore[arg-type]
        worktrees=WorktreeManager(repo, 10),
        runner=runner,
    ).run()
    assert s1.gate_status == "awaiting_blueprint_approval"
    assert s1.merged is False
    assert LABEL_AWAITING_BLUEPRINT in gh.labels_added
    assert not any(s.startswith("feature_builder") for s in runner.invoked_stages)

    # Phase 2: Implement resumes from persisted 02D-workstreams.json and pauses at Gate #3
    cfg_impl = cfg_bp.model_copy(update={"phase": PipelinePhase.IMPLEMENT})
    s2 = await NaradaPipeline(
        config=cfg_impl,
        github=gh,  # type: ignore[arg-type]
        worktrees=WorktreeManager(repo, 10),
        runner=runner,
    ).run()
    assert s2.gate_status == "awaiting_merge_approval"
    assert s2.merged is False
    assert LABEL_AWAITING_MERGE in gh.labels_added
    assert gh.merged_prs == []

    # Phase 3: Merge after Gate #3 approval
    cfg_merge = cfg_bp.model_copy(update={"phase": PipelinePhase.MERGE})
    s3 = await NaradaPipeline(
        config=cfg_merge,
        github=gh,  # type: ignore[arg-type]
        worktrees=WorktreeManager(repo, 10),
        runner=runner,
    ).run()
    assert s3.gate_status == "merged"
    assert s3.merged is True
    assert gh.merged_prs == [77]


async def test_security_escalation_and_frozen_path_diff_block_automerge(tmp_path: Path) -> None:
    repo = _create_repo_with_origin(tmp_path)
    gh = FakeGitHub(issue_number=10)
    # Even if BOTH sandboxed reviewers say PASS, Layer-1 deterministic diff check catches frozen ledger/ edit!
    runner = FakeSdkRunner(sec_verdict="PASS", sec2_verdict="PASS", touch_frozen_path=True)
    cfg = NaradaConfig(
        issue_number=10,
        repository="org/target",
        target_repo_path=repo,
        base_branch="main",
        github_token="tok",
        gemini_api_key="key",
        gate_mode=GateMode.AUTONOMOUS,
        auto_merge=True,
        frozen_paths=["ledger/"],
    )
    summary = await NaradaPipeline(
        config=cfg,
        github=gh,  # type: ignore[arg-type]
        worktrees=WorktreeManager(repo, 10),
        runner=runner,
    ).run()

    assert summary.gate_status == "security_escalated"
    assert summary.sec_verdict == "ESCALATE"
    assert summary.merged is False
    assert gh.merged_prs == []
    assert LABEL_SECURITY_ESCALATION in gh.labels_added
    sec_md = (repo / "docs/narada/issue-10/05-SECURITY-REVIEW.md").read_text(encoding="utf-8")
    assert "Frozen path modified in diff" in sec_md


async def test_step05_fail_closed_quorum_when_sandbox2_neon_escalates(tmp_path: Path) -> None:
    repo = _create_repo_with_origin(tmp_path)
    gh = FakeGitHub(issue_number=10)
    runner = FakeSdkRunner(sec_verdict="PASS", sec2_verdict="ESCALATE")
    cfg = NaradaConfig(
        issue_number=10,
        repository="org/target",
        target_repo_path=repo,
        base_branch="main",
        github_token="tok",
        gemini_api_key="key",
        gate_mode=GateMode.AUTONOMOUS,
        auto_merge=True,
    )
    summary = await NaradaPipeline(
        config=cfg,
        github=gh,  # type: ignore[arg-type]
        worktrees=WorktreeManager(repo, 10),
        runner=runner,
    ).run()

    assert summary.gate_status == "security_escalated"
    assert summary.sec_verdict == "ESCALATE"
    assert summary.release_audit_verdict == "SKIPPED"
    assert summary.merged is False
    assert gh.merged_prs == []
    assert LABEL_SECURITY_ESCALATION in gh.labels_added
    sec_md = (repo / "docs/narada/issue-10/05-SECURITY-REVIEW.md").read_text(encoding="utf-8")
    assert "gemini-4-neon" in sec_md
    assert "Missing tenant check" in sec_md


async def test_step06_fail_closed_release_audit_blocks_merge(tmp_path: Path) -> None:
    repo = _create_repo_with_origin(tmp_path)
    gh = FakeGitHub(issue_number=10)
    runner = FakeSdkRunner(sec_verdict="PASS", sec2_verdict="PASS", release2_verdict="BLOCK")
    cfg = NaradaConfig(
        issue_number=10,
        repository="org/target",
        target_repo_path=repo,
        base_branch="main",
        github_token="tok",
        gemini_api_key="key",
        gate_mode=GateMode.AUTONOMOUS,
        auto_merge=True,
    )
    summary = await NaradaPipeline(
        config=cfg,
        github=gh,  # type: ignore[arg-type]
        worktrees=WorktreeManager(repo, 10),
        runner=runner,
    ).run()

    assert summary.gate_status == "release_blocked"
    assert summary.sec_verdict == "PASS"
    assert summary.release_audit_verdict == "BLOCK"
    assert summary.merged is False
    assert gh.merged_prs == []
    assert gh.open_pr is not None and gh.open_pr.draft is True
    assert LABEL_RELEASE_BLOCKED in gh.labels_added
    audit_md = (
        repo / "docs/narada/issue-10/06-reviews/release-audit-gemini-4-carbon.md"
    ).read_text(encoding="utf-8")
    assert "Destructive migration lacks down-migration" in audit_md


async def test_optional_geap_provider_and_auto_fallback_into_isolated_sandbox(
    tmp_path: Path,
) -> None:
    repo = _create_repo_with_origin(tmp_path)
    gh = FakeGitHub(issue_number=10)
    runner = FakeSdkRunner()
    cross = FakeCrossReviewer(available=False)
    cfg = NaradaConfig(
        issue_number=10,
        repository="org/target",
        target_repo_path=repo,
        base_branch="main",
        github_token="tok",
        gemini_api_key="key",
        gate_mode=GateMode.AUTONOMOUS,
        auto_merge=True,
        cross_review=CrossReviewConfig(
            mode=CrossReviewMode.AUTO,
            provider=CrossReviewProvider.VERTEX_ANTHROPIC,
            sec_model="claude-opus-5-5",
            release_model="claude-opus-5-5",
        ),
    )
    summary = await NaradaPipeline(
        config=cfg,
        github=gh,  # type: ignore[arg-type]
        worktrees=WorktreeManager(repo, 10),
        runner=runner,
        cross_reviewer=cross,
    ).run()

    assert summary.gate_status == "merged"
    assert cross.invoked == []
    assert runner.seen_models["sec_reviewer_primary"] == "gemini-4-carbon"
    assert runner.seen_models["sec_reviewer_cross_fallback"] == "gemini-4-neon"
    assert runner.seen_workspaces["sec_reviewer_primary"] != runner.seen_workspaces["sec_reviewer_cross_fallback"]
    assert runner.seen_models["release_integrator"] == "gemini-4-neon"
    assert runner.seen_models["release_auditor_cross_fallback"] == "gemini-4-carbon"
    assert any("Fallback to 1P distinct Gemini model" in c for c in gh.comments)


async def test_optional_geap_required_mode_fails_closed_without_creds(tmp_path: Path) -> None:
    repo = _create_repo_with_origin(tmp_path)
    gh = FakeGitHub(issue_number=10)
    runner = FakeSdkRunner()
    cross = FakeCrossReviewer(available=False)
    cfg = NaradaConfig(
        issue_number=10,
        repository="org/target",
        target_repo_path=repo,
        base_branch="main",
        github_token="tok",
        gemini_api_key="key",
        gate_mode=GateMode.AUTONOMOUS,
        auto_merge=True,
        cross_review=CrossReviewConfig(
            mode=CrossReviewMode.REQUIRED,
            provider=CrossReviewProvider.VERTEX_ANTHROPIC,
            sec_model="claude-opus-5-5",
            release_model="claude-opus-5-5",
        ),
    )
    summary = await NaradaPipeline(
        config=cfg,
        github=gh,  # type: ignore[arg-type]
        worktrees=WorktreeManager(repo, 10),
        runner=runner,
        cross_reviewer=cross,
    ).run()

    assert summary.gate_status == "security_escalated"
    assert summary.sec_verdict == "ESCALATE"
    assert summary.merged is False
    assert gh.merged_prs == []


async def test_sdk_agent_runner_reports_clear_error_on_empty_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from narada.pipeline import SdkAgentRunner

    class _EmptyResponse:
        stop_reason = "StopReason.MAX_TOOL_CALLS"

        async def structured_output(self):
            return None

        async def text(self) -> str:
            return ""

    class _FakeAgent:
        def __init__(self, _cfg):
            self.conversation = SimpleNamespace(
                total_usage=SimpleNamespace(
                    prompt_token_count=100,
                    cached_content_token_count=0,
                    candidates_token_count=10,
                    thoughts_token_count=0,
                    total_token_count=110,
                )
            )

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def chat(self, _prompt):
            return _EmptyResponse()

    monkeypatch.setattr("narada.pipeline.Agent", _FakeAgent)
    runner = SdkAgentRunner()
    with pytest.raises(RuntimeError, match="NARADA_MAX_TOOL_CALLS"):
        await runner.run_stage(
            stage="prd_validator",
            agent_config=None,  # type: ignore[arg-type]
            prompt="validate",
            schema=PrdValidationOutput,
        )
