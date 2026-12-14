"""Loader for Narada's 5 specialist sub-agents and per-stage LocalAgentConfig builders."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

import pydantic
import yaml
from google.antigravity import LocalAgentConfig, types

from narada.config import NaradaConfig
from narada.guardrails import AuditLogger, build_stage_policies

logger = logging.getLogger(__name__)
_APPARMOR_USERNS_SYSCTL = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")


def is_os_sandbox_blocked_by_apparmor(
    sysctl_path: Path = _APPARMOR_USERNS_SYSCTL,
) -> bool:
    """Returns True on Linux hosts where AppArmor blocks unprivileged user namespaces.

    Ubuntu 24.04+ (including GitHub-hosted `ubuntu-latest` runners) sets
    `kernel.apparmor_restrict_unprivileged_userns = 1`, which causes the
    Antigravity SDK's `sbox` helper to fail `run_command` with
    `ioctl SIOCSIFFLAGS: operation not permitted` / `connection reset by peer`.
    """
    if sys.platform != "linux":
        return False
    try:
        return sysctl_path.read_text(encoding="utf-8").strip() == "1"
    except OSError:
        return False

SPECIALIST_AGENT_NAMES: tuple[str, ...] = (
    "security-analyst",
    "compliance-analyst",
    "senior-it-architect",
    "ux-specialist",
    "qa-analyst",
)


def parse_markdown_frontmatter(path: Path) -> tuple[dict[str, Any], str]:
    """Splits YAML frontmatter and markdown body from an agent or skill definition."""
    text = path.read_text(encoding="utf-8")
    if text.startswith("---\n"):
        parts = text.split("\n---\n", 1)
        if len(parts) == 2:
            meta = yaml.safe_load(parts[0][4:]) or {}
            body = parts[1].strip()
            return meta, body
    return {}, text.strip()


def load_specialist_persona(config: NaradaConfig, specialist_name: str) -> tuple[str, str]:
    """Reads a specialist markdown persona file and returns `(description, instructions)`."""
    md_path = config.agents_dir / f"{specialist_name}.md"
    if not md_path.is_file():
        raise FileNotFoundError(f"Specialist sub-agent definition missing: {md_path}")
    meta, body = parse_markdown_frontmatter(md_path)
    description = str(meta.get("description") or f"Specialist reviewer: {specialist_name}")
    return description, body


def load_specialist_subagents(config: NaradaConfig) -> list[types.SubagentConfig]:
    """Loads the 5 read-only specialist PRD review sub-agents as SDK SubagentConfigs (pinned to Neon)."""
    subagents: list[types.SubagentConfig] = []

    read_only_tools = [
        types.BuiltinTools.VIEW_FILE,
        types.BuiltinTools.LIST_DIR,
        types.BuiltinTools.SEARCH_DIR,
        types.BuiltinTools.FIND_FILE,
        types.BuiltinTools.FINISH,
    ]

    for name in SPECIALIST_AGENT_NAMES:
        description, body = load_specialist_persona(config, name)
        specialist_model = config.models.resolve(name)
        subagents.append(
            types.SubagentConfig(
                name=name,
                description=description,
                system_instructions=body,
                model=specialist_model,
                capabilities=types.SubagentCapabilities(
                    agent_behavior=types.AgentBehavior.AUTONOMOUS,
                    enabled_tools=read_only_tools,
                ),
                skills_config=types.SubagentNoneSkillsConfig(),
            )
        )
    return subagents


def list_available_skills(skills_dir: Path) -> list[dict[str, str]]:
    """Discovers all SKILL.md definitions under Narada's skills directory."""
    discovered: list[dict[str, str]] = []
    if not skills_dir.is_dir():
        return discovered
    for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
        meta, _ = parse_markdown_frontmatter(skill_md)
        discovered.append(
            {
                "name": str(meta.get("name") or skill_md.parent.name),
                "description": str(meta.get("description") or ""),
                "path": str(skill_md),
            }
        )
    return discovered


def build_specialist_agent_config(
    *,
    config: NaradaConfig,
    specialist_name: str,
    workspace_dir: Path,
    audit_logger: AuditLogger,
    response_schema: type[pydantic.BaseModel],
) -> tuple[LocalAgentConfig, str]:
    """Constructs a read-only isolated LocalAgentConfig for a Step 02B specialist sub-agent.

    Each specialist defaults to `gemini-4-neon` via `config.models.resolve(specialist_name)`
    and runs in its own zero-contamination app_data_dir.
    """
    _, persona_body = load_specialist_persona(config, specialist_name)
    resolved_model = config.models.resolve(specialist_name)
    stage_slug = f"specialist_{specialist_name.replace('-', '_')}"

    app_data_dir = (config.runtime_dir / "app_data" / stage_slug).resolve()
    app_data_dir.mkdir(parents=True, exist_ok=True)
    save_dir = (config.runtime_dir / "sessions" / stage_slug).resolve()
    save_dir.mkdir(parents=True, exist_ok=True)

    caps = types.CapabilitiesConfig(
        agent_behavior=types.AgentBehavior.AUTONOMOUS,
        enable_subagents=False,
        enabled_tools=[
            types.BuiltinTools.VIEW_FILE,
            types.BuiltinTools.LIST_DIR,
            types.BuiltinTools.SEARCH_DIR,
            types.BuiltinTools.FIND_FILE,
            types.BuiltinTools.FINISH,
        ],
    )

    cfg = LocalAgentConfig(
        model=resolved_model,
        system_instructions=persona_body,
        workspaces=[str(workspace_dir.resolve())],
        capabilities=caps,
        policies=build_stage_policies(workspace_dir, config.frozen_paths, read_only=True),
        hooks=audit_logger.hooks_for_stage(stage_slug, workspace_dir, config.frozen_paths),
        app_data_dir=str(app_data_dir),
        save_dir=str(save_dir),
        response_schema=response_schema,
        budget_config=types.BudgetConfig(
            max_model_calls=min(config.max_model_calls_per_stage, 30),
            max_tool_calls=min(config.max_tool_calls_per_stage, 60),
        ),
        compaction_config=types.CompactionConfig(
            token_threshold=config.compaction_token_threshold,
        ),
        retry_config=types.RetryConfig(
            api_retry=types.ModelAPIRetryConfig(
                max_retries=5,
                initial_sleep_duration_ms=2000,
                exponential_multiplier=2.0,
            ),
            model_output_retry=types.ModelOutputRetryConfig(max_retries=3),
        ),
        **config.build_sdk_auth_kwargs(),
    )
    return cfg, resolved_model


def build_stage_agent_config(
    *,
    config: NaradaConfig,
    stage: str,
    skill_name: str,
    workspace_dir: Path,
    system_instructions: str,
    audit_logger: AuditLogger,
    model_key: str | None = None,
    model_override: str | None = None,
    response_schema: type[pydantic.BaseModel] | None = None,
    read_only: bool = False,
    allow_shell: bool = True,
    subagents: list[types.SubagentConfig] | None = None,
) -> tuple[LocalAgentConfig, str]:
    """Constructs a hardened LocalAgentConfig for one Narada SDLC stage and returns `(cfg, model)`.

    `model_key` decouples the logical stage model pin (e.g. `feature_builder` or `blackbox_qa`)
    from dynamic runtime stage IDs (e.g. `feature_builder_ledger-payees` or `blackbox_qa_attempt_2`).
    """
    skill_path = config.skills_dir / skill_name
    if not (skill_path / "SKILL.md").is_file():
        raise FileNotFoundError(f"Skill directory missing SKILL.md: {skill_path}")

    app_data_dir = (config.runtime_dir / "app_data" / stage).resolve()
    app_data_dir.mkdir(parents=True, exist_ok=True)
    save_dir = (config.runtime_dir / "sessions" / stage).resolve()
    save_dir.mkdir(parents=True, exist_ok=True)

    if read_only:
        enabled_tools = [
            types.BuiltinTools.VIEW_FILE,
            types.BuiltinTools.LIST_DIR,
            types.BuiltinTools.SEARCH_DIR,
            types.BuiltinTools.FIND_FILE,
            types.BuiltinTools.FINISH,
        ]
        if allow_shell:
            enabled_tools.append(types.BuiltinTools.RUN_COMMAND)
    else:
        enabled_tools = [
            types.BuiltinTools.VIEW_FILE,
            types.BuiltinTools.CREATE_FILE,
            types.BuiltinTools.EDIT_FILE,
            types.BuiltinTools.LIST_DIR,
            types.BuiltinTools.SEARCH_DIR,
            types.BuiltinTools.FIND_FILE,
            types.BuiltinTools.FINISH,
        ]
        if allow_shell:
            enabled_tools.append(types.BuiltinTools.RUN_COMMAND)

    enable_subagents = bool(subagents)
    if enable_subagents:
        enabled_tools.append(types.BuiltinTools.INVOKE_SUBAGENT)

    effective_sandbox = config.enable_sandbox
    if effective_sandbox and allow_shell and is_os_sandbox_blocked_by_apparmor():
        logger.warning(
            "Stage '%s': AppArmor restricts unprivileged user namespaces "
            "(kernel.apparmor_restrict_unprivileged_userns=1); disabling SDK OS sandbox "
            "(sbox) to prevent run_command failures. Layer-1 SDK policies and PreToolCall "
            "hooks remain enforced.",
            stage,
        )
        effective_sandbox = False

    run_cmd_cfg = (
        types.RunCommandConfig(
            enable_sandbox=effective_sandbox,
            timeout_seconds=config.command_timeout_seconds,
            enable_daemons=False,
        )
        if allow_shell
        else None
    )

    caps = types.CapabilitiesConfig(
        agent_behavior=types.AgentBehavior.AUTONOMOUS,
        enable_subagents=enable_subagents,
        allowed_subagents=[s.name for s in subagents] if subagents else None,
        max_subagent_depth=2 if enable_subagents else None,
        enabled_tools=enabled_tools,
        run_command_config=run_cmd_cfg,
    )

    extra_block = (
        f"\n\n## Target Repository Extra Instructions (.narada.yml)\n{config.extra_instructions}"
        if config.extra_instructions
        else ""
    )
    frozen_block = (
        "\n\n## Frozen Paths (DO NOT MODIFY)\n"
        + "\n".join(f"- `{p}`" for p in config.frozen_paths)
        if config.frozen_paths
        else ""
    )

    full_instructions = f"{system_instructions}{frozen_block}{extra_block}"
    resolved_model = model_override or config.models.resolve(model_key or stage)

    kwargs: dict[str, Any] = {
        "model": resolved_model,
        "system_instructions": full_instructions,
        "workspaces": [str(workspace_dir.resolve())],
        "skills_paths": [str(skill_path.resolve())],
        "capabilities": caps,
        "policies": build_stage_policies(
            workspace_dir,
            config.frozen_paths,
            read_only=read_only,
        ),
        "hooks": audit_logger.hooks_for_stage(stage, workspace_dir, config.frozen_paths),
        "subagents": subagents or [],
        "app_data_dir": str(app_data_dir),
        "save_dir": str(save_dir),
        "response_schema": response_schema,
        "budget_config": types.BudgetConfig(
            max_model_calls=config.max_model_calls_per_stage,
            max_tool_calls=config.max_tool_calls_per_stage,
        ),
        "compaction_config": types.CompactionConfig(
            token_threshold=config.compaction_token_threshold,
        ),
        "retry_config": types.RetryConfig(
            api_retry=types.ModelAPIRetryConfig(
                max_retries=5,
                initial_sleep_duration_ms=2000,
                exponential_multiplier=2.0,
            ),
            model_output_retry=types.ModelOutputRetryConfig(max_retries=3),
        ),
        **config.build_sdk_auth_kwargs(),
    }

    return LocalAgentConfig(**kwargs), resolved_model
