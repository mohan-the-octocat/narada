"""CLI entrypoint for Narada (invoked by GitHub Actions or local operators)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from narada.config import NaradaConfig, PipelinePhase, resolve_narada_root
from narada.github_client import GitHubClient
from narada.pipeline import NaradaPipeline
from narada.schemas import PipelineRunSummary
from narada.subagents import SPECIALIST_AGENT_NAMES, list_available_skills
from narada.worktrees import WorktreeManager


def _write_github_outputs(summary: PipelineRunSummary) -> None:
    out_file = os.environ.get("GITHUB_OUTPUT")
    if out_file:
        pairs = {
            "issue_number": str(summary.issue_number),
            "branch": summary.branch,
            "gate_status": summary.gate_status,
            "pr_number": str(summary.pr_number or ""),
            "pr_url": summary.pr_url or "",
            "qa_verdict": summary.qa_verdict,
            "sec_verdict": summary.sec_verdict,
            "release_audit_verdict": summary.release_audit_verdict,
            "merged": "true" if summary.merged else "false",
            "artifact_dir": summary.artifact_dir,
            "blocked_tool_calls": str(summary.blocked_tool_calls),
            "tracker_comment_id": str(summary.tracker_comment_id or ""),
        }
        with Path(out_file).open("a", encoding="utf-8") as fh:
            for k, v in pairs.items():
                fh.write(f"{k}={v}\n")

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        md = (
            f"## Narada Software Factory Run — Issue #{summary.issue_number}\n\n"
            f"| Field | Value |\n|---|---|\n"
            f"| **Repository** | `{summary.repository}` |\n"
            f"| **Branch** | `{summary.branch}` |\n"
            f"| **Gate Status** | `{summary.gate_status}` |\n"
            f"| **Pull Request** | {summary.pr_url or 'N/A'} |\n"
            f"| **QA Verdict** | `{summary.qa_verdict}` |\n"
            f"| **Dual Security Verdict** | `{summary.sec_verdict}` |\n"
            f"| **Cross-Family Release Audit** | `{summary.release_audit_verdict}` |\n"
            f"| **Merged** | `{summary.merged}` |\n"
            f"| **Layer-1 Guardrail Blocks** | `{summary.blocked_tool_calls}` |\n"
            f"| **Artifacts** | `{summary.artifact_dir}` |\n\n"
            f"{summary.notes}\n"
        )
        with Path(summary_file).open("a", encoding="utf-8") as fh:
            fh.write(md)


async def _cmd_run(args: argparse.Namespace) -> int:
    config = NaradaConfig.from_env(
        issue_number=args.issue,
        repository=args.repo,
        target_repo_path=args.workspace,
        gate_mode=args.gate_mode,
        phase=args.phase,
        auto_merge=args.auto_merge,
        merge_method=args.merge_method,
        base_branch=args.base_branch,
        dry_run=args.dry_run,
    )
    if config.phase != PipelinePhase.MERGE:
        config.validate_auth_present()

    worktrees = WorktreeManager(config.target_repo_path, config.issue_number)
    async with GitHubClient(
        repository=config.repository,
        token=config.github_token,
        api_url=config.github_api_url,
        server_url=config.github_server_url,
    ) as github:
        pipeline = NaradaPipeline(config=config, github=github, worktrees=worktrees)
        summary = await pipeline.run()

    _write_github_outputs(summary)
    print(summary.model_dump_json(indent=2))

    if summary.gate_status in ("qa_failed", "security_escalated", "release_blocked"):
        return 2
    return 0


def _cmd_list_skills() -> int:
    root = resolve_narada_root()
    skills = list_available_skills(root / "skills")
    payload = {
        "narada_root": str(root),
        "skills": skills,
        "specialist_subagents": list(SPECIALIST_AGENT_NAMES),
    }
    print(json.dumps(payload, indent=2))
    return 0


def _cmd_check_config(args: argparse.Namespace) -> int:
    config = NaradaConfig.from_env(
        issue_number=args.issue or 1,
        repository=args.repo or "owner/repo",
        target_repo_path=args.workspace,
        gate_mode=args.gate_mode,
        phase=args.phase,
    )
    skills = list_available_skills(config.skills_dir)
    if not args.skip_auth_check:
        config.validate_auth_present()
    print(
        json.dumps(
            {
                "status": "ok",
                "narada_root": str(config.narada_root),
                "skills_found": [s["name"] for s in skills],
                "specialists_expected": list(SPECIALIST_AGENT_NAMES),
                "gate_mode": config.gate_mode.value,
                "phase": config.phase.value,
                "use_vertex": config.use_vertex,
                "post_step_updates": config.post_step_updates,
                "pinned_models": config.models.as_resolved_map(),
                "cross_review": config.cross_review.model_dump(mode="json"),
                "frozen_paths": config.frozen_paths,
            },
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="narada",
        description="Narada — Autonomous 6-Step Software Factory SDLC Agent (Antigravity SDK)",
    )
    parser.add_argument("--log-level", default=os.environ.get("NARADA_LOG_LEVEL", "INFO"))
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run the Narada SDLC pipeline for a GitHub issue")
    run_p.add_argument("--issue", type=int, default=None, help="GitHub Issue number")
    run_p.add_argument("--repo", type=str, default=None, help="Target repo (owner/repo)")
    run_p.add_argument("--workspace", type=str, default=None, help="Path to target repo checkout")
    run_p.add_argument(
        "--gate-mode",
        choices=("autonomous", "gated"),
        default=None,
        help="autonomous (end-to-end) or gated (pause at Gate #1 / Gate #3)",
    )
    run_p.add_argument(
        "--phase",
        choices=("all", "blueprint", "implement", "merge"),
        default=None,
        help="Pipeline phase to execute",
    )
    run_p.add_argument(
        "--auto-merge",
        type=lambda s: s.lower() in ("1", "true", "yes"),
        default=None,
        help="Auto-merge PR when QA & Dual Reviews pass in autonomous mode",
    )
    run_p.add_argument(
        "--merge-method",
        choices=("squash", "merge", "rebase"),
        default=None,
    )
    run_p.add_argument("--base-branch", type=str, default=None)
    run_p.add_argument("--dry-run", action="store_true", default=None)

    sub.add_parser("list-skills", help="List bundled SDLC skills and specialist sub-agents")

    chk_p = sub.add_parser("check-config", help="Validate Narada config, skills, and auth")
    chk_p.add_argument("--issue", type=int, default=1)
    chk_p.add_argument("--repo", type=str, default=None)
    chk_p.add_argument("--workspace", type=str, default=None)
    chk_p.add_argument("--gate-mode", choices=("autonomous", "gated"), default=None)
    chk_p.add_argument("--phase", choices=("all", "blueprint", "implement", "merge"), default=None)
    chk_p.add_argument("--skip-auth-check", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    if args.command == "list-skills":
        return _cmd_list_skills()
    if args.command == "check-config":
        return _cmd_check_config(args)
    if args.command == "run":
        return asyncio.run(_cmd_run(args))
    return 1


if __name__ == "__main__":
    sys.exit(main())
