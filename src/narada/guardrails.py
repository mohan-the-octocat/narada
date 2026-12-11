"""Layer 1 Deterministic Zero-Trust Guardrails built on Antigravity SDK policies & hooks.

Enforces fail-closed protection matching the Software Factory safety architecture:
- Blocks destructive shell commands (rm -rf /|~, git push --force/-f/+ref, git reset --hard,
  git branch -D, chmod 777, curl|bash, wget|sh).
- Blocks modifications to secrets / private keys (.env, *.pem, *.key, id_rsa, id_ed25519)
  while permitting non-secret templates (.env.example, .env.sample).
- Blocks modifications to repository-declared frozen paths (via CLI/Action inputs or `.narada.yml`).
- Emits an append-only JSONL audit log for every tool invocation and policy decision.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from google.antigravity import types
from google.antigravity.hooks import hooks, policy

DESTRUCTIVE_SHELL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("rm_root", re.compile(r"rm\s+-r?f?\s+/(\s|$)")),
    ("rm_home", re.compile(r"rm\s+-r?f?\s+~")),
    ("git_force_push", re.compile(r"git\s+push(\s+.*)?--force")),
    ("git_force_push_short", re.compile(r"git\s+push(\s+.*)?\s-f(\s|$)")),
    ("git_force_refspec", re.compile(r"git\s+push\s+.*\s\+[A-Za-z0-9_./-]+")),
    ("git_reset_hard", re.compile(r"git\s+reset\s+--hard")),
    ("git_branch_force_delete", re.compile(r"git\s+branch\s+-D(\s|$)")),
    ("chmod_777", re.compile(r"chmod\s+-?R?\s*777")),
    ("curl_pipe_shell", re.compile(r"curl[^|]+\|\s*(bash|sh)(\s|$)")),
    ("wget_pipe_shell", re.compile(r"wget[^|]+\|\s*(bash|sh)(\s|$)")),
)

SECRET_FILE_PATTERN = re.compile(
    r"(^|[/\\])(\.env($|\.(local|prod|staging|dev|test)$)|id_rsa(\.pub)?$|id_ed25519(\.pub)?$|.*\.(pem|key|p12|pfx)$)",
    re.IGNORECASE,
)

ALLOWED_ENV_TEMPLATES = re.compile(r"(^|[/\\])\.env\.(example|sample|template)$", re.IGNORECASE)

READ_ONLY_SHELL_ALLOWLIST_PREFIXES: tuple[str, ...] = (
    "git diff",
    "git status",
    "git log",
    "git show",
    "git rev-parse",
    "git ls-files",
    "ls",
    "find",
    "cat",
    "head",
    "tail",
    "wc",
)


def extract_command_line(args: dict[str, Any]) -> str:
    """Extracts the shell command string from run_command tool arguments."""
    for key in ("CommandLine", "command_line", "command", "cmd"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def extract_target_paths(args: dict[str, Any]) -> list[str]:
    """Extracts candidate file paths from file tool arguments."""
    paths: list[str] = []
    for key in ("Path", "path", "TargetFile", "file_path", "output_path", "directory_path"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
    return paths


def is_destructive_command(args: dict[str, Any]) -> bool:
    """Returns True if a run_command call matches any destructive pattern."""
    cmd = extract_command_line(args)
    if not cmd:
        return False
    return any(pattern.search(cmd) for _, pattern in DESTRUCTIVE_SHELL_PATTERNS)


def is_secret_path(path_str: str) -> bool:
    """Returns True if path_str points to a secret/key/.env file (excluding .env.example)."""
    normalized = path_str.replace("\\", "/").strip()
    if not normalized or ALLOWED_ENV_TEMPLATES.search(normalized):
        return False
    return bool(SECRET_FILE_PATTERN.search(normalized))


def _normalize_relative(path_str: str, workspace_root: Path) -> str:
    p = Path(path_str)
    try:
        resolved = p.resolve() if p.is_absolute() else (workspace_root / p).resolve()
        rel = resolved.relative_to(workspace_root.resolve())
        return rel.as_posix().lstrip("./")
    except ValueError:
        return path_str.replace("\\", "/").lstrip("./")


def matches_frozen_path(
    path_str: str,
    workspace_root: Path,
    frozen_paths: Sequence[str],
) -> bool:
    """Returns True if path_str falls inside any configured frozen directory or file."""
    if not frozen_paths:
        return False
    rel = _normalize_relative(path_str, workspace_root)
    for raw_frozen in frozen_paths:
        frozen = raw_frozen.strip().replace("\\", "/").strip("/")
        if not frozen:
            continue
        if rel == frozen or rel.startswith(f"{frozen}/"):
            return True
    return False


def command_touches_frozen_or_secret(
    args: dict[str, Any],
    frozen_paths: Sequence[str],
) -> bool:
    """Checks whether a mutating shell command references a frozen path or secret file."""
    cmd = extract_command_line(args)
    if not cmd:
        return False
    # Only flag shell commands that appear to write/delete/modify files.
    mutating_tokens = (">", ">>", "rm ", "mv ", "cp ", "sed -i", "tee ", "chmod ", "touch ", "truncate ")
    if not any(tok in cmd for tok in mutating_tokens):
        return False
    if re.search(r"(^|[\s/'\"])\.env($|[\s'\"./])", cmd) and not re.search(
        r"\.env\.(example|sample|template)", cmd
    ):
        return True
    if re.search(r"(id_rsa|id_ed25519|\.pem|\.key)", cmd):
        return True
    for raw_frozen in frozen_paths:
        frozen = raw_frozen.strip().replace("\\", "/").strip("/")
        if frozen and re.search(rf"(^|[\s/'\"]){re.escape(frozen)}(/|[\s'\"]|$)", cmd):
            return True
    return False


def is_non_readonly_command(args: dict[str, Any]) -> bool:
    """Strict predicate for read-only audit stages (e.g. sec-reviewer).

    Denies shell chaining (`;`, `&&`, `||`, `|`, backticks, `$()`, redirects) and any
    command outside the explicit read-only prefix allowlist.
    """
    cmd = extract_command_line(args).strip()
    if not cmd:
        return True
    forbidden_shell_meta = (";", "&&", "||", "|", ">", "<", "`", "$(", "\n")
    if any(meta in cmd for meta in forbidden_shell_meta):
        return True
    return not any(
        cmd == prefix or cmd.startswith(f"{prefix} ")
        for prefix in READ_ONLY_SHELL_ALLOWLIST_PREFIXES
    )


def build_stage_policies(
    workspace_root: Path,
    frozen_paths: Sequence[str] = (),
    *,
    read_only: bool = False,
) -> list[policy.Policy]:
    """Builds the ordered Antigravity SDK safety policy list for an SDLC stage.

    Remember SDK policy precedence: Specific Deny > Specific Ask > Specific Allow >
    Wildcard Deny > Wildcard Ask > Wildcard Allow.
    """
    frozen = tuple(frozen_paths)

    def _is_forbidden_file_write(args: dict[str, Any]) -> bool:
        for path_str in extract_target_paths(args):
            if is_secret_path(path_str) or matches_frozen_path(path_str, workspace_root, frozen):
                return True
        return False

    def _is_forbidden_shell(args: dict[str, Any]) -> bool:
        if is_destructive_command(args):
            return True
        if command_touches_frozen_or_secret(args, frozen):
            return True
        return False

    rules: list[policy.Policy] = [
        policy.deny(
            "run_command",
            when=_is_forbidden_shell,
            name="narada_safety_gate",
            reason=(
                "Blocked by Narada Layer-1 Zero-Trust guardrail: destructive shell operation "
                "or write to frozen/secret path."
            ),
        ),
        policy.deny(
            "create_file",
            when=_is_forbidden_file_write,
            name="narada_freeze_and_secrets_create",
            reason=(
                "Blocked by Narada Layer-1 Zero-Trust guardrail: creating secret/env files "
                "or files under frozen paths is prohibited."
            ),
        ),
        policy.deny(
            "edit_file",
            when=_is_forbidden_file_write,
            name="narada_freeze_and_secrets_edit",
            reason=(
                "Blocked by Narada Layer-1 Zero-Trust guardrail: editing secret/env files "
                "or files under frozen paths is prohibited."
            ),
        ),
    ]

    if read_only:
        rules.extend(
            [
                policy.deny(
                    "create_file",
                    name="narada_readonly_no_create",
                    reason="Read-only stage cannot create files.",
                ),
                policy.deny(
                    "edit_file",
                    name="narada_readonly_no_edit",
                    reason="Read-only stage cannot edit files.",
                ),
                policy.deny(
                    "run_command",
                    when=is_non_readonly_command,
                    name="narada_readonly_shell_allowlist",
                    reason="Read-only audit stage permits only non-chained git diff/status/log inspection.",
                ),
            ]
        )

    rules.append(policy.allow_all())
    return rules


class AuditLogger:
    """Append-only JSONL audit logger wired into Antigravity SDK lifecycle hooks."""

    def __init__(self, log_path: Path):
        self.log_path = log_path
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.blocked_count = 0
        self.total_tool_calls = 0

    def record(self, event: dict[str, Any]) -> None:
        payload = {
            "timestamp": datetime.now(UTC).isoformat(),
            **event,
        }
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, default=str) + "\n")

    def hooks_for_stage(
        self,
        stage_name: str,
        workspace_root: Path,
        frozen_paths: Sequence[str] = (),
    ) -> list[hooks.Hook]:
        """Creates PreToolCallDecide and PostToolCall hooks for a given stage."""
        frozen = tuple(frozen_paths)

        @hooks.pre_tool_call_decide
        async def _audit_pre_tool(data: types.ToolCall) -> types.HookResult:
            tool_name = str(data.name)
            args = dict(data.args or {})
            self.total_tool_calls += 1

            # Defense-in-depth secondary check + structured audit log before policy evaluation
            if tool_name == "run_command" and (
                is_destructive_command(args) or command_touches_frozen_or_secret(args, frozen)
            ):
                self.blocked_count += 1
                msg = (
                    "Narada PreToolCall guardrail denied destructive command or write to "
                    "frozen/secret path."
                )
                self.record(
                    {
                        "stage": stage_name,
                        "event": "pre_tool_deny",
                        "tool": tool_name,
                        "command": extract_command_line(args)[:200],
                        "reason": msg,
                    }
                )
                return types.HookResult(allow=False, message=msg)

            if tool_name in ("create_file", "edit_file"):
                candidates = list(extract_target_paths(args))
                if data.canonical_path:
                    candidates.append(data.canonical_path)
                for p in candidates:
                    if is_secret_path(p) or matches_frozen_path(p, workspace_root, frozen):
                        self.blocked_count += 1
                        msg = (
                            f"Narada PreToolCall guardrail denied {tool_name} on protected path: {p}"
                        )
                        self.record(
                            {
                                "stage": stage_name,
                                "event": "pre_tool_deny",
                                "tool": tool_name,
                                "path": p,
                                "reason": msg,
                            }
                        )
                        return types.HookResult(allow=False, message=msg)

            self.record(
                {
                    "stage": stage_name,
                    "event": "pre_tool_allow",
                    "tool": tool_name,
                    "canonical_path": data.canonical_path,
                }
            )
            return types.HookResult(allow=True)

        @hooks.post_tool_call
        async def _audit_post_tool(data: types.ToolResult) -> None:
            self.record(
                {
                    "stage": stage_name,
                    "event": "post_tool",
                    "tool": str(data.name),
                    "has_error": bool(data.error),
                    "error": (data.error or "")[:300] if data.error else None,
                }
            )

        return [_audit_pre_tool, _audit_post_tool]
