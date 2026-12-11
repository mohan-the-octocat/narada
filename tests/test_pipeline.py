"""End-to-end tests for NaradaPipeline across Autonomous, Gated, QA-Retry, and InfoSec-Escalate flows."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pydantic
import pytest
from google.antigravity import LocalAgentConfig, types

from narada.config import GateMode, NaradaConfig, PipelinePhase
from narada.github_client import GitHubIssue, PullRequestInfo
from narada.pipeline import (
    LABEL_AWAITING_BLUEPRINT,
    LABEL_AWAITING_MERGE,
    LABEL_MERGED,
    LABEL_SECURITY_ESCALATION,
    NaradaPipeline,
)
from narada.schemas import (
    BlueprintOutput,
    PrdOutput,
    PrdValidationOutput,
    QaReceipt,
    QaReportOutput,
    RepoMapOutput,
    SecurityFinding,
    SecurityReviewOutput,
    StageUsage,
    WalkthroughOutput,
    WorkstreamBuildOutput,
    WorkstreamSpec,
)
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
    def __init__(self, issue_number: int = 10):
        self.issue = GitHubIssue(
            number=issue_number,
            title="Add fraud screening endpoint",
            body="Screen suspicious payments before settlement.",
            state="open",
            html_url=f"https://github.com/org/target/issues/{issue_number}",
            author="dev",
            labels=["Narada"],
        )
        self.comments: list[str] = []
        self.labels_added: list[str] = []
        self.labels_removed: list[str] = []
        self.open_pr: PullRequestInfo | None = None
        self.merged_prs: list[int] = []

    async def get_default_branch(self) -> str:
        return "main"

    async def get_issue(self, issue_number: int) -> GitHubIssue:
        return self.issue

    async def download_attachments(self, issue: GitHubIssue, dest_dir: Path) -> list[Path]:
        return []

    async def post_issue_comment(self, issue_number: int, body: str) -> dict[str, Any]:
        self.comments.append(body)
        return {"id": len(self.comments)}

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
            html_url="https://github.com/org/target/pull/77",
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


class FakeSdkRunner:
    """Simulates isolated Antigravity SDK sessions while asserting architectural invariants."""

    def __init__(
        self,
        *,
        fail_first_qa: bool = False,
        sec_verdict: str = "PASS",
        touch_frozen_path: bool = False,
    ):
        self.fail_first_qa = fail_first_qa
        self.sec_verdict = sec_verdict
        self.touch_frozen_path = touch_frozen_path
        self.invoked_stages: list[str] = []
        self.seen_app_data_dirs: dict[str, str] = {}
        self.prd_validator_subagent_count = 0
        self.sec_reviewer_was_readonly = False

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
        art_rel = "docs/narada/issue-10"
        art_dir = ws / art_rel
        art_dir.mkdir(parents=True, exist_ok=True)
        usage = StageUsage(stage=stage, prompt_tokens=100, candidate_tokens=50, total_tokens=150)

        if stage == "repo_architect":
            (art_dir / "01-repo-map.md").write_text("# Repo Map\n", encoding="utf-8")
            return RepoMapOutput(
                summary="Python repo",
                languages=["python"],
                test_commands=["pytest -q"],
                frozen_paths_detected=["ledger/"],
                artifact_path=f"{art_rel}/01-repo-map.md",
            ), usage

        if stage == "requirements_analyst":
            (art_dir / "02A-PRD.md").write_text("# PRD\nDocument status: Proposed\n", encoding="utf-8")
            return PrdOutput(
                title="Fraud Screening",
                requirement_ids=["BR-01"],
                artifact_path=f"{art_rel}/02A-PRD.md",
            ), usage

        if stage == "prd_validator":
            self.prd_validator_subagent_count = len(agent_config.subagents)
            (art_dir / "02B-PRD-VALIDATION.md").write_text("# Validated\n", encoding="utf-8")
            (art_dir / "02A-PRD.md").write_text("# PRD\nDocument status: Validated\n", encoding="utf-8")
            return PrdValidationOutput(
                status="Validated",
                specialists_invoked=[s.name for s in agent_config.subagents],
                artifact_path=f"{art_rel}/02B-PRD-VALIDATION.md",
            ), usage

        if stage == "system_architect":
            (art_dir / "02C-FUNCTIONAL-SPEC.md").write_text("# Spec\n```mermaid\nflowchart LR\nA-->B\n```\n", encoding="utf-8")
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
            (art_dir / "04-QA-REPORT.md").write_text(f"# QA ({verdict})\n", encoding="utf-8")
            return QaReportOutput(
                verdict=verdict,
                summary=f"QA attempt {attempt}: {verdict}",
                receipts=[QaReceipt(command="pytest -q", exit_code=0 if verdict == "PASS" else 1, summary=verdict)],
                failing_items=["timeout fallback missing"] if verdict == "FAIL" else [],
                artifact_path=f"{art_rel}/04-QA-REPORT.md",
            ), usage

        if stage == "sec_reviewer":
            self.sec_reviewer_was_readonly = (
                types.BuiltinTools.CREATE_FILE not in (agent_config.capabilities.enabled_tools or [])
                and types.BuiltinTools.EDIT_FILE not in (agent_config.capabilities.enabled_tools or [])
            )
            findings = (
                [
                    SecurityFinding(
                        severity="High",
                        category="Auth",
                        location="fraud_service.py:1",
                        description="Missing JWT check",
                        remediation="Verify Bearer token",
                    )
                ]
                if self.sec_verdict == "ESCALATE"
                else []
            )
            return SecurityReviewOutput(
                verdict=self.sec_verdict,
                test_tampering_detected=False,
                summary=f"Security review: {self.sec_verdict}",
                findings=findings,
                artifact_path=f"{art_rel}/05-SECURITY-REVIEW.md",
            ), usage

        if stage == "release_integrator":
            (art_dir / "06-WALKTHROUGH.md").write_text("# Walkthrough\n", encoding="utf-8")
            return WalkthroughOutput(
                summary="All checks passed and merged.",
                pr_title="[Narada] #10: Add fraud screening endpoint",
                pr_body_markdown="Closes #10\n\nImplemented fraud screening.",
                compounding_proposals=["Document 20s timeout bound in AGENTS.md"],
                artifact_path=f"{art_rel}/06-WALKTHROUGH.md",
            ), usage

        raise AssertionError(f"Unexpected stage: {stage}")


async def test_autonomous_end_to_end_merges_with_zero_context_isolation(tmp_path: Path) -> None:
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

    pipeline = NaradaPipeline(
        config=cfg,
        github=gh,  # type: ignore[arg-type]
        worktrees=WorktreeManager(repo, 10),
        runner=runner,
    )
    summary = await pipeline.run()

    assert summary.gate_status == "merged"
    assert summary.merged is True
    assert summary.qa_verdict == "PASS"
    assert summary.sec_verdict == "PASS"
    assert gh.merged_prs == [77]
    assert LABEL_MERGED in gh.labels_added

    # Verify architectural invariants
    assert runner.prd_validator_subagent_count == 5
    assert runner.sec_reviewer_was_readonly is True
    # Zero shared context: distinct app_data_dir between builder, QA, and security
    assert runner.seen_app_data_dirs["feature_builder_fraud-service"] != runner.seen_app_data_dirs["blackbox_qa_attempt_1"]
    assert runner.seen_app_data_dirs["blackbox_qa_attempt_1"] != runner.seen_app_data_dirs["sec_reviewer"]
    # Verify QA repair loop executed cleanly
    assert "feature_builder_repair_1" in runner.invoked_stages
    assert "blackbox_qa_attempt_2" in runner.invoked_stages
    # Verify parallel worktree files both landed on integration branch
    assert (repo / "fraud_service.py").is_file()
    assert (repo / "ui_banner.py").is_file()
    assert (repo / "docs/narada/issue-10/05-SECURITY-REVIEW.md").is_file()
    assert (repo / "docs/narada/issue-10/06-WALKTHROUGH.md").is_file()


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
        config=cfg_bp, github=gh, worktrees=WorktreeManager(repo, 10), runner=runner  # type: ignore[arg-type]
    ).run()
    assert s1.gate_status == "awaiting_blueprint_approval"
    assert s1.merged is False
    assert LABEL_AWAITING_BLUEPRINT in gh.labels_added
    assert not any(s.startswith("feature_builder") for s in runner.invoked_stages)

    # Phase 2: Implement resumes from persisted 02D-workstreams.json and pauses at Gate #3
    cfg_impl = cfg_bp.model_copy(update={"phase": PipelinePhase.IMPLEMENT})
    s2 = await NaradaPipeline(
        config=cfg_impl, github=gh, worktrees=WorktreeManager(repo, 10), runner=runner  # type: ignore[arg-type]
    ).run()
    assert s2.gate_status == "awaiting_merge_approval"
    assert s2.merged is False
    assert LABEL_AWAITING_MERGE in gh.labels_added
    assert gh.merged_prs == []

    # Phase 3: Merge after Gate #3 approval
    cfg_merge = cfg_bp.model_copy(update={"phase": PipelinePhase.MERGE})
    s3 = await NaradaPipeline(
        config=cfg_merge, github=gh, worktrees=WorktreeManager(repo, 10), runner=runner  # type: ignore[arg-type]
    ).run()
    assert s3.gate_status == "merged"
    assert s3.merged is True
    assert gh.merged_prs == [77]


async def test_security_escalation_and_frozen_path_diff_block_automerge(tmp_path: Path) -> None:
    repo = _create_repo_with_origin(tmp_path)
    gh = FakeGitHub(issue_number=10)
    # Even if LLM sec-reviewer said PASS, Layer-1 deterministic diff check catches frozen ledger/ edit!
    runner = FakeSdkRunner(sec_verdict="PASS", touch_frozen_path=True)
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
        config=cfg, github=gh, worktrees=WorktreeManager(repo, 10), runner=runner  # type: ignore[arg-type]
    ).run()

    assert summary.gate_status == "security_escalated"
    assert summary.sec_verdict == "ESCALATE"
    assert summary.merged is False
    assert gh.merged_prs == []
    assert LABEL_SECURITY_ESCALATION in gh.labels_added
    sec_md = (repo / "docs/narada/issue-10/05-SECURITY-REVIEW.md").read_text(encoding="utf-8")
    assert "Frozen path modified in diff" in sec_md


async def test_sdk_agent_runner_reports_clear_error_on_empty_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from narada.pipeline import SdkAgentRunner
    from narada.schemas import PrdValidationOutput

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
