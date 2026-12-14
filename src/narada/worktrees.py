"""Git branch and parallel worktree manager for Step 03 and Step 06."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

_EXCLUDE_STAGE_PATHSPECS = (
    ":(exclude).narada-worktrees",
    ":(exclude).narada-runtime",
    ":(exclude).narada-app-data",
)


class GitError(RuntimeError):
    """Raised when a Git subprocess fails unexpectedly."""


@dataclass
class WorktreeHandle:
    slug: str
    branch: str
    path: Path


class WorktreeManager:
    """Manages integration branches and isolated Git worktrees for parallel builders."""

    def __init__(self, repo_path: Path, issue_number: int):
        self.repo_path = repo_path.resolve()
        self.issue_number = issue_number
        self.worktrees_root = self.repo_path / ".narada-worktrees"
        runner_temp = os.environ.get("RUNNER_TEMP")
        sandbox_parent = Path(runner_temp).resolve() if runner_temp else self.repo_path.parent
        self.sandboxes_root = (
            sandbox_parent / f".narada-sandboxes-{self.repo_path.name}-issue-{self.issue_number}"
        )
        self._active_worktrees: list[WorktreeHandle] = []
        self._active_sandboxes: list[WorktreeHandle] = []

    async def _run_git(
        self,
        *args: str,
        cwd: Path | None = None,
        check: bool = True,
    ) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            "git",
            *args,
            cwd=str(cwd or self.repo_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_b, stderr_b = await proc.communicate()
        stdout = stdout_b.decode("utf-8", errors="replace").strip()
        stderr = stderr_b.decode("utf-8", errors="replace").strip()
        if check and proc.returncode != 0:
            raise GitError(
                f"git {' '.join(args)} failed (rc={proc.returncode}): {stderr or stdout}"
            )
        return proc.returncode or 0, stdout, stderr

    async def ensure_bot_identity(self) -> None:
        """Sets a local git author identity if none is configured on the CI runner."""
        rc_name, name, _ = await self._run_git("config", "user.name", check=False)
        if rc_name != 0 or not name:
            await self._run_git("config", "user.name", "narada-bot[bot]")
        rc_email, email, _ = await self._run_git("config", "user.email", check=False)
        if rc_email != 0 or not email:
            await self._run_git(
                "config", "user.email", "narada-bot[bot]@users.noreply.github.com"
            )

    async def current_branch(self) -> str:
        _, out, _ = await self._run_git("rev-parse", "--abbrev-ref", "HEAD")
        return out

    async def head_sha(self, cwd: Path | None = None) -> str:
        """Returns the current HEAD commit SHA."""
        _, out, _ = await self._run_git("rev-parse", "HEAD", cwd=cwd)
        return out

    async def ensure_integration_branch(self, integration_branch: str, base_branch: str) -> None:
        """Checks out or creates `narada/issue-<N>` cleanly from remote or base_branch."""
        await self.ensure_bot_identity()
        # Check if integration branch already exists locally
        rc_local, _, _ = await self._run_git(
            "show-ref", "--verify", "--quiet", f"refs/heads/{integration_branch}", check=False
        )
        if rc_local == 0:
            await self._run_git("checkout", integration_branch)
            return

        # Try fetching existing remote branch (for gated Gate #1 -> Implement resume!)
        rc_fetch, _, _ = await self._run_git(
            "fetch", "origin", f"{integration_branch}:{integration_branch}", check=False
        )
        if rc_fetch == 0:
            await self._run_git("checkout", integration_branch)
            return

        # Otherwise branch cleanly from base_branch (or HEAD if local test repo)
        rc_base, _, _ = await self._run_git(
            "rev-parse", "--verify", base_branch, check=False
        )
        if rc_base == 0:
            await self._run_git("checkout", "-b", integration_branch, base_branch)
        else:
            rc_origin_base, _, _ = await self._run_git(
                "rev-parse", "--verify", f"origin/{base_branch}", check=False
            )
            if rc_origin_base == 0:
                await self._run_git(
                    "checkout", "-b", integration_branch, f"origin/{base_branch}"
                )
            else:
                await self._run_git("checkout", "-b", integration_branch)

    async def create_worktree(self, slug: str, base_ref: str) -> WorktreeHandle:
        """Creates an isolated Git worktree for a parallel feature-builder workstream."""
        self.worktrees_root.mkdir(parents=True, exist_ok=True)
        wt_branch = f"narada/issue-{self.issue_number}-{slug}"
        wt_path = self.worktrees_root / slug

        if wt_path.exists():
            await self._run_git("worktree", "remove", "--force", str(wt_path), check=False)
            if wt_path.exists():
                shutil.rmtree(wt_path, ignore_errors=True)

        # Clean up stale branch if re-running after a failed attempt
        await self._run_git("branch", "-D", wt_branch, check=False)
        await self._run_git("worktree", "add", "-b", wt_branch, str(wt_path), base_ref)

        handle = WorktreeHandle(slug=slug, branch=wt_branch, path=wt_path)
        self._active_worktrees.append(handle)
        return handle

    async def create_readonly_sandbox(self, slug: str, ref: str = "HEAD") -> WorktreeHandle:
        """Creates an isolated detached Git worktree outside `repo_path` for concurrent reviews."""
        self.sandboxes_root.mkdir(parents=True, exist_ok=True)
        sb_path = self.sandboxes_root / slug

        if sb_path.exists():
            await self._run_git("worktree", "remove", "--force", str(sb_path), check=False)
            if sb_path.exists():
                shutil.rmtree(sb_path, ignore_errors=True)

        await self._run_git("worktree", "add", "--detach", str(sb_path), ref)
        handle = WorktreeHandle(slug=slug, branch="", path=sb_path)
        self._active_sandboxes.append(handle)
        return handle

    async def remove_sandbox(self, handle: WorktreeHandle) -> None:
        """Removes a single detached review sandbox cleanly."""
        await self._run_git("worktree", "remove", "--force", str(handle.path), check=False)
        if handle.path.exists():
            shutil.rmtree(handle.path, ignore_errors=True)
        self._active_sandboxes = [h for h in self._active_sandboxes if h.path != handle.path]
        await self._run_git("worktree", "prune", check=False)
        if not self._active_sandboxes and self.sandboxes_root.exists():
            shutil.rmtree(self.sandboxes_root, ignore_errors=True)

    async def commit_all(self, workdir: Path, message: str) -> str | None:
        """Stages all tracked/untracked repo changes (excluding Narada runtime dirs) and commits."""
        await self.ensure_bot_identity()
        await self._run_git("add", "-A", "--", ".", *_EXCLUDE_STAGE_PATHSPECS, cwd=workdir)
        rc_diff, _, _ = await self._run_git("diff", "--cached", "--quiet", cwd=workdir, check=False)
        if rc_diff == 0:
            return None
        await self._run_git("commit", "-m", message, cwd=workdir)
        _, sha, _ = await self._run_git("rev-parse", "HEAD", cwd=workdir)
        return sha

    async def merge_worktree_branch(
        self,
        handle: WorktreeHandle,
        integration_branch: str,
    ) -> str:
        """Merges a completed workstream branch onto the integration branch and returns HEAD SHA."""
        await self._run_git("checkout", integration_branch)
        await self._run_git(
            "merge",
            "--no-ff",
            handle.branch,
            "-m",
            f"narada(#{self.issue_number}): integrate workstream {handle.slug}",
        )
        return await self.head_sha()

    async def prune_worktrees(self) -> None:
        """Removes all temporary Narada worktrees and deletes their local branches."""
        for handle in list(self._active_worktrees):
            await self._run_git("worktree", "remove", "--force", str(handle.path), check=False)
            if handle.branch:
                await self._run_git("branch", "-d", handle.branch, check=False)
        self._active_worktrees.clear()
        await self._run_git("worktree", "prune", check=False)
        if self.worktrees_root.exists():
            shutil.rmtree(self.worktrees_root, ignore_errors=True)

    async def push_branch(self, branch: str) -> None:
        """Pushes the integration branch to origin (never force-pushes)."""
        await self._run_git("push", "-u", "origin", branch)

    async def changed_files(self, base_branch: str) -> list[str]:
        """Returns paths modified between base_branch and HEAD."""
        for ref in (base_branch, f"origin/{base_branch}"):
            rc, out, _ = await self._run_git("diff", "--name-only", f"{ref}...HEAD", check=False)
            if rc == 0:
                return [line.strip() for line in out.splitlines() if line.strip()]
        _, out, _ = await self._run_git("status", "--porcelain", check=False)
        return [line[3:].strip() for line in out.splitlines() if len(line) > 3]

    async def diff_stat(self, base_branch: str) -> str:
        """Returns compact `git diff --stat` against base_branch."""
        for ref in (base_branch, f"origin/{base_branch}"):
            rc, out, _ = await self._run_git("diff", "--stat", f"{ref}...HEAD", check=False)
            if rc == 0:
                return out
        return ""

    async def diff_text(
        self,
        base_branch: str,
        *,
        max_chars: int = 80_000,
        exclude_artifact_dir: str | None = None,
    ) -> str:
        """Returns unified git diff against base_branch (truncated cleanly to max_chars)."""
        extra_specs: list[str] = []
        if exclude_artifact_dir:
            extra_specs.extend(["--", ".", f":(exclude){exclude_artifact_dir}"])
        for ref in (base_branch, f"origin/{base_branch}"):
            rc, out, _ = await self._run_git("diff", f"{ref}...HEAD", *extra_specs, check=False)
            if rc == 0:
                if len(out) > max_chars:
                    return out[:max_chars] + f"\n\n... [diff truncated at {max_chars} chars]"
                return out
        return ""
