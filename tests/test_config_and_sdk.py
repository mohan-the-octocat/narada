"""Tests for NaradaConfig, model pinning, cross-review config, skills, and real SDK configs."""

from __future__ import annotations

from pathlib import Path

import pytest
from google.antigravity import LocalAgentConfig, types

from narada.config import (
    DEFAULT_STAGE_MODELS,
    CrossReviewMode,
    CrossReviewProvider,
    GateMode,
    MergeMethod,
    NaradaConfig,
    PipelinePhase,
    resolve_narada_root,
)
from narada.guardrails import AuditLogger
from narada.schemas import (
    BlueprintOutput,
    QaReportOutput,
    SecurityReviewOutput,
    SpecialistReviewOutput,
)
from narada.subagents import (
    SPECIALIST_AGENT_NAMES,
    build_specialist_agent_config,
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
        assert spec.model == "gemini-4-neon"
        assert spec.capabilities is not None
        assert types.BuiltinTools.CREATE_FILE not in (spec.capabilities.enabled_tools or [])
        assert types.BuiltinTools.RUN_COMMAND not in (spec.capabilities.enabled_tools or [])


def test_pinned_model_roster_and_override_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for env_key in (
        "NARADA_MODEL",
        "NARADA_MODEL_REPO_ARCHITECT",
        "NARADA_MODEL_REQUIREMENTS",
        "NARADA_MODEL_PRD_VALIDATOR",
        "NARADA_MODEL_SPECIALIST",
        "NARADA_MODEL_SECURITY_ANALYST",
        "NARADA_MODEL_ARCHITECT",
        "NARADA_MODEL_BUILDER",
        "NARADA_MODEL_QA",
        "NARADA_MODEL_SECURITY",
        "NARADA_MODEL_RELEASE",
    ):
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    cfg = NaradaConfig.from_env(issue_number=5, repository="org/app", target_repo_path=tmp_path)
    resolved = cfg.models.as_resolved_map()
    assert resolved["repo_architect"] == "gemini-4-carbon"
    assert resolved["requirements_analyst"] == "gemini-4-carbon"
    assert resolved["prd_validator"] == "gemini-4-carbon"
    assert resolved["system_architect"] == "gemini-4-carbon"
    assert resolved["feature_builder"] == "gemini-4-neon"
    assert resolved["blackbox_qa"] == "gemini-4-hydrogen"
    assert resolved["sec_reviewer"] == "gemini-4-carbon"
    assert resolved["release_integrator"] == "gemini-4-neon"
    # Default dual-sandbox Reviewer 2 pins: 1P Antigravity SDK with distinct Carbon & Neon models
    assert cfg.cross_review.provider == CrossReviewProvider.ANTIGRAVITY_SDK
    assert cfg.cross_review.sec_model == "gemini-4-neon"
    assert cfg.cross_review.release_model == "gemini-4-carbon"
    for spec_name in SPECIALIST_AGENT_NAMES:
        assert cfg.models.resolve(spec_name) == "gemini-4-neon"
    assert set(DEFAULT_STAGE_MODELS) - {"specialist"} == set(resolved)

    # Global override beats curated default, per-stage & per-specialist beat global override
    monkeypatch.setenv("NARADA_MODEL", "gemini-4-hydrogen")
    monkeypatch.setenv("NARADA_MODEL_SPECIALIST", "gemini-4-carbon")
    monkeypatch.setenv("NARADA_MODEL_SECURITY_ANALYST", "gemini-4-neon")
    monkeypatch.setenv("NARADA_MODEL_BUILDER", "gemini-4-carbon")
    cfg2 = NaradaConfig.from_env(issue_number=5, repository="org/app", target_repo_path=tmp_path)
    assert cfg2.models.resolve("repo_architect") == "gemini-4-hydrogen"
    assert cfg2.models.resolve("qa-analyst") == "gemini-4-carbon"
    assert cfg2.models.resolve("security-analyst") == "gemini-4-neon"
    assert cfg2.models.resolve("feature_builder") == "gemini-4-carbon"


def test_repo_overrides_merged_from_narada_yml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".narada.yml").write_text(
        "frozen_paths:\n  - ledger/\n  - billing/\n"
        "test_commands:\n  - pytest -q\n"
        "merge_method: rebase\n"
        "extra_instructions: Keep functions small.\n"
        "cross_review_mode: required\n"
        "cross_review_provider: vertex_openapi\n"
        "sec_cross_model: deepseek-ai/deepseek-v4.1-flash-maas\n"
        "release_cross_model: qwen/qwen3-coder-480b-a35b-instruct-maas\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("NARADA_FROZEN_PATHS", "billing/,secrets-config/")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    for k in (
        "NARADA_CROSS_REVIEW_MODE",
        "NARADA_CROSS_REVIEW_PROVIDER",
        "NARADA_CROSS_REVIEW_MODEL",
        "NARADA_SEC_CROSS_MODEL",
        "NARADA_RELEASE_CROSS_MODEL",
        "NARADA_CROSS_REVIEW_LOCATION",
    ):
        monkeypatch.delenv(k, raising=False)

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
    assert cfg.cross_review.mode == CrossReviewMode.REQUIRED
    assert cfg.cross_review.provider == CrossReviewProvider.VERTEX_OPENAPI
    assert cfg.cross_review.location == "us-central1"
    assert cfg.cross_review.sec_model == "deepseek-ai/deepseek-v4.1-flash-maas"
    assert cfg.cross_review.release_model == "qwen/qwen3-coder-480b-a35b-instruct-maas"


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
    """Validates every stage & specialist config against live google-antigravity Pydantic validators."""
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

    # Step 02B isolated Neon specialist config
    spec_cfg, spec_model = build_specialist_agent_config(
        config=cfg,
        specialist_name="security-analyst",
        workspace_dir=tmp_path,
        audit_logger=audit,
        response_schema=SpecialistReviewOutput,
    )
    assert isinstance(spec_cfg, LocalAgentConfig)
    assert spec_model == "gemini-4-neon"
    assert spec_cfg.model == "gemini-4-neon"
    assert types.BuiltinTools.CREATE_FILE not in (spec_cfg.capabilities.enabled_tools or [])
    assert types.BuiltinTools.RUN_COMMAND not in (spec_cfg.capabilities.enabled_tools or [])

    # Step 02B prd-validator synthesizer
    prd_val_cfg, prd_val_model = build_stage_agent_config(
        config=cfg,
        stage="prd_validator",
        model_key="prd_validator",
        skill_name="prd-validator",
        workspace_dir=tmp_path,
        system_instructions="Validate PRD.",
        audit_logger=audit,
        subagents=specialists,
    )
    assert isinstance(prd_val_cfg, LocalAgentConfig)
    assert prd_val_model == "gemini-4-carbon"
    assert len(prd_val_cfg.subagents) == 5
    assert prd_val_cfg.capabilities.enable_subagents is True
    assert prd_val_cfg.capabilities.max_subagent_depth == 2
    assert prd_val_cfg.workspaces == [str(tmp_path.resolve())]

    # Step 02C system-architect with BlueprintOutput response_schema
    arch_cfg, arch_model = build_stage_agent_config(
        config=cfg,
        stage="system_architect",
        model_key="system_architect",
        skill_name="system-architect",
        workspace_dir=tmp_path,
        system_instructions="Design architecture.",
        audit_logger=audit,
        response_schema=BlueprintOutput,
    )
    assert arch_model == "gemini-4-carbon"
    assert arch_cfg.response_schema is not None
    assert arch_cfg.capabilities.run_command_config is not None
    assert arch_cfg.capabilities.run_command_config.enable_sandbox is True

    # Step 03 dynamic worktree stage ID resolves via model_key="feature_builder"
    cfg_builder_override = cfg.model_copy(
        update={"models": cfg.models.model_copy(update={"feature_builder": "gemini-4-carbon"})}
    )
    _, builder_model = build_stage_agent_config(
        config=cfg_builder_override,
        stage="feature_builder_ledger-payees",
        model_key="feature_builder",
        skill_name="feature-builder",
        workspace_dir=tmp_path,
        system_instructions="Build workstream.",
        audit_logger=audit,
    )
    assert builder_model == "gemini-4-carbon"

    # Step 04 zero-context blackbox-qa pinned to gemini-4-hydrogen
    qa_cfg, qa_model = build_stage_agent_config(
        config=cfg,
        stage="blackbox_qa_attempt_1",
        model_key="blackbox_qa",
        skill_name="blackbox-qa",
        workspace_dir=tmp_path,
        system_instructions="Inspect independently.",
        audit_logger=audit,
        response_schema=QaReportOutput,
    )
    assert qa_model == "gemini-4-hydrogen"
    assert qa_cfg.app_data_dir != arch_cfg.app_data_dir

    # Step 05 zero-context read-only sec-reviewer pinned to gemini-4-carbon
    sec_cfg, sec_model = build_stage_agent_config(
        config=cfg,
        stage="sec_reviewer_primary",
        model_key="sec_reviewer",
        skill_name="sec-reviewer",
        workspace_dir=tmp_path,
        system_instructions="Audit diff.",
        audit_logger=audit,
        response_schema=SecurityReviewOutput,
        read_only=True,
    )
    assert sec_model == "gemini-4-carbon"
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
        stage_cfg, _ = build_stage_agent_config(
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
