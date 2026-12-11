"""Tests for NaradaConfig, repo overrides, skills discovery, and real Antigravity SDK configs."""

from __future__ import annotations

from pathlib import Path

import pytest
from google.antigravity import LocalAgentConfig, types

from narada.config import GateMode, MergeMethod, NaradaConfig, PipelinePhase, resolve_narada_root
from narada.guardrails import AuditLogger
from narada.schemas import BlueprintOutput, QaReportOutput, SecurityReviewOutput
from narada.subagents import (
    SPECIALIST_AGENT_NAMES,
    build_stage_agent_config,
    is_os_sandbox_blocked_by_apparmor,
    list_available_skills,
    load_specialist_subagents,
)


def test_bundled_skills_and_specialists_exist() -> None:
    root = resolve_narada_root()
    skills = list_available_skills(root / "skills")
    names = {s["name"] for s in skills}
    expected = {
        "repo-architect",
        "requirements-analyst",
        "prd-validator",
        "system-architect",
        "feature-builder",
        "blackbox-qa",
        "sec-reviewer",
        "release-integrator",
    }
    assert expected.issubset(names)
    for skill in skills:
        assert skill["description"], f"Skill {skill['name']} missing description"

    cfg = NaradaConfig(
        issue_number=1,
        repository="mohan-the-octocat/demo",
        narada_root=root,
        gemini_api_key="test-key",
    )
    specialists = load_specialist_subagents(cfg)
    assert [s.name for s in specialists] == list(SPECIALIST_AGENT_NAMES)
    for spec in specialists:
        assert isinstance(spec, types.SubagentConfig)
        assert spec.capabilities is not None
        assert types.BuiltinTools.CREATE_FILE not in (spec.capabilities.enabled_tools or [])
        assert types.BuiltinTools.RUN_COMMAND not in (spec.capabilities.enabled_tools or [])


def test_repo_overrides_merged_from_narada_yml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".narada.yml").write_text(
        "frozen_paths:\n  - ledger/\n  - billing/\n"
        "test_commands:\n  - pytest -q\n"
        "merge_method: rebase\n"
        "extra_instructions: Keep functions small.\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("NARADA_FROZEN_PATHS", "billing/,secrets-config/")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    cfg = NaradaConfig.from_env(
        issue_number=7,
        repository="org/app",
        target_repo_path=tmp_path,
    )
    assert cfg.frozen_paths == ["ledger/", "billing/", "secrets-config/"]
    assert cfg.test_commands_override == ["pytest -q"]
    assert cfg.merge_method == MergeMethod.REBASE
    assert "Keep functions small." in cfg.extra_instructions
    assert cfg.gate_mode == GateMode.AUTONOMOUS
    assert cfg.phase == PipelinePhase.ALL


def test_auth_modes_gemini_and_vertex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    # Gemini API key mode
    c_api = NaradaConfig(
        issue_number=1,
        repository="org/repo",
        target_repo_path=tmp_path,
        gemini_api_key="gm-123",
    )
    assert c_api.build_sdk_auth_kwargs() == {"api_key": "gm-123"}

    # Vertex Standard mode (ADC / WIF)
    c_v_std = NaradaConfig(
        issue_number=1,
        repository="org/repo",
        target_repo_path=tmp_path,
        use_vertex=True,
        vertex_project="my-gcp-proj",
        vertex_location="us-central1",
    )
    assert c_v_std.build_sdk_auth_kwargs() == {
        "vertex": True,
        "project": "my-gcp-proj",
        "location": "us-central1",
    }

    # Vertex Express mode
    c_v_exp = NaradaConfig(
        issue_number=1,
        repository="org/repo",
        target_repo_path=tmp_path,
        use_vertex=True,
        vertex_api_key="vx-express-key",
    )
    assert c_v_exp.build_sdk_auth_kwargs() == {"vertex": True, "api_key": "vx-express-key"}

    # Vertex misconfigured -> fail fast
    c_bad = NaradaConfig(
        issue_number=1,
        repository="org/repo",
        target_repo_path=tmp_path,
        use_vertex=True,
    )
    with pytest.raises(ValueError, match="Vertex AI enabled"):
        c_bad.build_sdk_auth_kwargs()


def test_real_sdk_local_agent_configs_validate_all_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validates every stage config against live google-antigravity Pydantic validators."""
    monkeypatch.setattr("narada.subagents.is_os_sandbox_blocked_by_apparmor", lambda: False)
    cfg = NaradaConfig(
        issue_number=12,
        repository="org/repo",
        target_repo_path=tmp_path,
        gemini_api_key="test-key-validation-only",
        frozen_paths=["ledger/"],
    )
    audit = AuditLogger(tmp_path / ".narada-runtime" / "audit-log.jsonl")
    specialists = load_specialist_subagents(cfg)

    # Step 02B prd-validator with 5 subagents
    prd_val_cfg = build_stage_agent_config(
        config=cfg,
        stage="prd_validator",
        skill_name="prd-validator",
        workspace_dir=tmp_path,
        system_instructions="Validate PRD.",
        audit_logger=audit,
        subagents=specialists,
    )
    assert isinstance(prd_val_cfg, LocalAgentConfig)
    assert len(prd_val_cfg.subagents) == 5
    assert prd_val_cfg.capabilities.enable_subagents is True
    assert prd_val_cfg.capabilities.max_subagent_depth == 2
    assert prd_val_cfg.workspaces == [str(tmp_path.resolve())]

    # Step 02C system-architect with BlueprintOutput response_schema
    arch_cfg = build_stage_agent_config(
        config=cfg,
        stage="system_architect",
        skill_name="system-architect",
        workspace_dir=tmp_path,
        system_instructions="Design architecture.",
        audit_logger=audit,
        response_schema=BlueprintOutput,
    )
    assert arch_cfg.response_schema is not None
    assert arch_cfg.capabilities.run_command_config is not None
    assert arch_cfg.capabilities.run_command_config.enable_sandbox is True

    # Step 04 zero-context blackbox-qa
    qa_cfg = build_stage_agent_config(
        config=cfg,
        stage="blackbox_qa",
        skill_name="blackbox-qa",
        workspace_dir=tmp_path,
        system_instructions="Inspect independently.",
        audit_logger=audit,
        response_schema=QaReportOutput,
    )
    assert qa_cfg.app_data_dir != arch_cfg.app_data_dir

    # Step 05 zero-context read-only sec-reviewer
    sec_cfg = build_stage_agent_config(
        config=cfg,
        stage="sec_reviewer",
        skill_name="sec-reviewer",
        workspace_dir=tmp_path,
        system_instructions="Audit diff.",
        audit_logger=audit,
        response_schema=SecurityReviewOutput,
        read_only=True,
    )
    assert types.BuiltinTools.CREATE_FILE not in (sec_cfg.capabilities.enabled_tools or [])
    assert types.BuiltinTools.EDIT_FILE not in (sec_cfg.capabilities.enabled_tools or [])
    assert sec_cfg.app_data_dir != qa_cfg.app_data_dir


def test_apparmor_sandbox_detection_and_auto_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    blocked_sysctl = tmp_path / "blocked"
    blocked_sysctl.write_text("1\n", encoding="utf-8")
    open_sysctl = tmp_path / "open"
    open_sysctl.write_text("0\n", encoding="utf-8")

    monkeypatch.setattr("narada.subagents.sys.platform", "linux")
    assert is_os_sandbox_blocked_by_apparmor(blocked_sysctl) is True
    assert is_os_sandbox_blocked_by_apparmor(open_sysctl) is False
    assert is_os_sandbox_blocked_by_apparmor(tmp_path / "missing") is False

    monkeypatch.setattr("narada.subagents.sys.platform", "darwin")
    assert is_os_sandbox_blocked_by_apparmor(blocked_sysctl) is False

    # Verify build_stage_agent_config automatically disables sbox when AppArmor blocks userns
    monkeypatch.setattr("narada.subagents.is_os_sandbox_blocked_by_apparmor", lambda: True)
    cfg = NaradaConfig(
        issue_number=9,
        repository="org/repo",
        target_repo_path=tmp_path,
        gemini_api_key="test-key",
        enable_sandbox=True,
    )
    audit = AuditLogger(tmp_path / ".narada-runtime" / "audit-log.jsonl")
    with caplog.at_level("WARNING"):
        stage_cfg = build_stage_agent_config(
            config=cfg,
            stage="repo_architect",
            skill_name="repo-architect",
            workspace_dir=tmp_path,
            system_instructions="Map repo.",
            audit_logger=audit,
        )
    assert stage_cfg.capabilities.run_command_config is not None
    assert stage_cfg.capabilities.run_command_config.enable_sandbox is False
    assert "AppArmor restricts unprivileged user namespaces" in caplog.text


def test_default_stage_budgets_and_env_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NARADA_MAX_TOOL_CALLS", raising=False)
    monkeypatch.delenv("NARADA_MAX_MODEL_CALLS", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    default_cfg = NaradaConfig.from_env(
        issue_number=9,
        repository="org/repo",
        target_repo_path=tmp_path,
    )
    assert default_cfg.max_tool_calls_per_stage == 500
    assert default_cfg.max_model_calls_per_stage == 150

    monkeypatch.setenv("NARADA_MAX_TOOL_CALLS", "750")
    monkeypatch.setenv("NARADA_MAX_MODEL_CALLS", "250")
    override_cfg = NaradaConfig.from_env(
        issue_number=9,
        repository="org/repo",
        target_repo_path=tmp_path,
    )
    assert override_cfg.max_tool_calls_per_stage == 750
    assert override_cfg.max_model_calls_per_stage == 250
