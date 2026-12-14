"""Integration tests for WorktreeManager against real local Git repositories."""

from __future__ import annotations

import subprocess
from pathlib import Path

from narada.worktrees import WorktreeManager


def _init_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo_dir, check=True, capture_output=True)


async def test_parallel_worktrees_merge_and_prune(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)

    mgr = WorktreeManager(repo, issue_number=42)
    await mgr.ensure_integration_branch("narada/issue-42", "main")
    assert await mgr.current_branch() == "narada/issue-42"

    # Drop a runtime artifact to prove commit_all excludes .narada-runtime
    runtime_log = repo / ".narada-runtime" / "issue-42" / "audit-log.jsonl"
    runtime_log.parent.mkdir(parents=True)
    runtime_log.write_text('{"ok": true}\n', encoding="utf-8")

    h1 = await mgr.create_worktree("backend", "narada/issue-42")
    h2 = await mgr.create_worktree("frontend", "narada/issue-42")

    (h1.path / "backend.py").write_text("VALUE = 1\n", encoding="utf-8")
    (h2.path / "frontend.py").write_text("UI = True\n", encoding="utf-8")

    sha1 = await mgr.commit_all(h1.path, "add backend")
    sha2 = await mgr.commit_all(h2.path, "add frontend")
    assert sha1 and sha2

    await mgr.merge_worktree_branch(h1, "narada/issue-42")
    await mgr.merge_worktree_branch(h2, "narada/issue-42")
    await mgr.prune_worktrees()

    assert (repo / "backend.py").is_file()
    assert (repo / "frontend.py").is_file()
    assert not (repo / ".narada-worktrees").exists()

    changed = await mgr.changed_files("main")
    assert "backend.py" in changed
    assert "frontend.py" in changed
    assert not any(".narada-runtime" in p for p in changed)

    # Detached read-only review sandboxes live OUTSIDE repo_path and are isolated from each other
    sb1 = await mgr.create_readonly_sandbox("sec-sandbox-1", "HEAD")
    sb2 = await mgr.create_readonly_sandbox("sec-sandbox-2", "HEAD")
    assert sb1.path != sb2.path
    assert not sb1.path.is_relative_to(repo)
    assert not sb2.path.is_relative_to(repo)
    assert (sb1.path / "backend.py").is_file()
    assert (sb2.path / "frontend.py").is_file()
    await mgr.remove_sandbox(sb1)
    await mgr.remove_sandbox(sb2)
    assert not sb1.path.exists()
    assert not sb2.path.exists()
    assert not mgr.sandboxes_root.exists()
