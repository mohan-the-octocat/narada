"""Structured Pydantic schemas for every Narada SDLC stage and run summary."""

from __future__ import annotations

from typing import Literal

import pydantic


class RepoMapOutput(pydantic.BaseModel):
    """Step 01 output from repo-architect."""

    summary: str
    languages: list[str] = pydantic.Field(default_factory=list)
    test_commands: list[str] = pydantic.Field(default_factory=list)
    lint_commands: list[str] = pydantic.Field(default_factory=list)
    frozen_paths_detected: list[str] = pydantic.Field(default_factory=list)
    artifact_path: str


class PrdOutput(pydantic.BaseModel):
    """Step 02A output from requirements-analyst."""

    title: str
    status: str = "Proposed"
    requirement_ids: list[str] = pydantic.Field(default_factory=list)
    assumptions: list[str] = pydantic.Field(default_factory=list)
    open_questions: list[str] = pydantic.Field(default_factory=list)
    artifact_path: str


class PrdValidationOutput(pydantic.BaseModel):
    """Step 02B output from prd-validator across 5 specialist sub-agents."""

    status: Literal["Validated", "Blocked"] = "Validated"
    blockers_resolved: list[str] = pydantic.Field(default_factory=list)
    majors_resolved: list[str] = pydantic.Field(default_factory=list)
    remaining_gate1_questions: list[str] = pydantic.Field(default_factory=list)
    specialists_invoked: list[str] = pydantic.Field(default_factory=list)
    artifact_path: str


class WorkstreamSpec(pydantic.BaseModel):
    """A single disjoint workstream executed in an isolated Git worktree."""

    slug: str = pydantic.Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    title: str
    description: str
    target_files: list[str] = pydantic.Field(default_factory=list)
    test_commands: list[str] = pydantic.Field(default_factory=list)


class BlueprintOutput(pydantic.BaseModel):
    """Step 02C output from system-architect."""

    summary: str
    spec_path: str
    plan_path: str
    workstreams: list[WorkstreamSpec] = pydantic.Field(min_length=1)
    frozen_paths: list[str] = pydantic.Field(default_factory=list)


class WorkstreamBuildOutput(pydantic.BaseModel):
    """Step 03 output from a single feature-builder worktree."""

    slug: str
    summary: str
    files_changed: list[str] = pydantic.Field(default_factory=list)
    tests_run: list[str] = pydantic.Field(default_factory=list)
    tests_passed: bool = True


class QaReceipt(pydantic.BaseModel):
    """Empirical execution receipt for a verification command."""

    command: str
    exit_code: int
    summary: str


class QaReportOutput(pydantic.BaseModel):
    """Step 04 output from zero-context blackbox-qa."""

    verdict: Literal["PASS", "FAIL"]
    summary: str
    receipts: list[QaReceipt] = pydantic.Field(default_factory=list)
    failing_items: list[str] = pydantic.Field(default_factory=list)
    artifact_path: str


class SecurityFinding(pydantic.BaseModel):
    """Single InfoSec or PR review finding from sec-reviewer."""

    severity: Literal["Critical", "High", "Medium", "Low"]
    category: str
    location: str
    description: str
    remediation: str


class SecurityReviewOutput(pydantic.BaseModel):
    """Step 05 output from zero-context read-only sec-reviewer."""

    verdict: Literal["PASS", "ESCALATE"]
    test_tampering_detected: bool = False
    summary: str
    findings: list[SecurityFinding] = pydantic.Field(default_factory=list)
    artifact_path: str


class WalkthroughOutput(pydantic.BaseModel):
    """Step 06 output from release-integrator."""

    summary: str
    pr_title: str
    pr_body_markdown: str
    compounding_proposals: list[str] = pydantic.Field(default_factory=list)
    artifact_path: str


class StageUsage(pydantic.BaseModel):
    """Token consumption recorded for a single SDK agent session."""

    stage: str
    prompt_tokens: int = 0
    cached_tokens: int = 0
    candidate_tokens: int = 0
    thoughts_tokens: int = 0
    total_tokens: int = 0


class PipelineRunSummary(pydantic.BaseModel):
    """Final run receipt emitted to stdout, $GITHUB_OUTPUT, and $GITHUB_STEP_SUMMARY."""

    issue_number: int
    repository: str
    branch: str
    gate_status: Literal[
        "completed",
        "awaiting_blueprint_approval",
        "qa_failed",
        "security_escalated",
        "awaiting_merge_approval",
        "merged",
    ]
    pr_number: int | None = None
    pr_url: str | None = None
    qa_verdict: str = "NOT_RUN"
    sec_verdict: str = "NOT_RUN"
    merged: bool = False
    artifact_dir: str = ""
    blocked_tool_calls: int = 0
    stage_usages: list[StageUsage] = pydantic.Field(default_factory=list)
    notes: str = ""
