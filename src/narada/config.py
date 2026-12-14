"""Configuration models and environment loaders for Narada."""

from __future__ import annotations

import enum
import os
from pathlib import Path
from typing import Any

import pydantic
import yaml


class GateMode(enum.StrEnum):
    """Controls whether Human Gates #1 and #3 pause or proceed autonomously."""

    AUTONOMOUS = "autonomous"
    GATED = "gated"


class PipelinePhase(enum.StrEnum):
    """Allows executing all 6 steps or resuming individual phases across gates."""

    ALL = "all"
    BLUEPRINT = "blueprint"  # Steps 01 -> 02C (stops at Gate #1)
    IMPLEMENT = "implement"  # Steps 03 -> 06 (after Gate #1 approval)
    MERGE = "merge"  # Gate #3 verified merge & cleanup


class MergeMethod(enum.StrEnum):
    """GitHub Pull Request merge strategy."""

    SQUASH = "squash"
    MERGE = "merge"
    REBASE = "rebase"


class CrossReviewMode(enum.StrEnum):
    """Controls how the concurrent non-1P cross-family review handles missing GEAP credentials."""

    AUTO = "auto"  # Use GEAP Model Garden if GCP project/ADC available; else distinct 1P Gemini fallback
    REQUIRED = "required"  # Fail-closed if GEAP Model Garden reviewer cannot run
    DISABLED = "disabled"  # Single-reviewer mode (opt-out)


class CrossReviewProvider(enum.StrEnum):
    """Supported providers for concurrent dual-sandbox Reviewer 2 passes on Steps 05 & 06."""

    ANTIGRAVITY_SDK = "antigravity_sdk"  # 1P Gemini in a second isolated SDK sandbox (e.g. Carbon + Neon)
    VERTEX_ANTHROPIC = "vertex_anthropic"  # Optional GEAP Model Garden Anthropic via Vertex :rawPredict
    VERTEX_OPENAPI = "vertex_openapi"  # Optional GEAP Model Garden OpenAI-compatible MaaS (DeepSeek/Qwen/Llama)


# Curated Gemini 4 model pins aligned with the 6-Step Software Factory architecture.
DEFAULT_STAGE_MODELS: dict[str, str] = {
    "repo_architect": "gemini-4-carbon",
    "requirements_analyst": "gemini-4-carbon",
    "prd_validator": "gemini-4-carbon",
    "specialist": "gemini-4-neon",
    "security_analyst": "gemini-4-neon",
    "compliance_analyst": "gemini-4-neon",
    "senior_it_architect": "gemini-4-neon",
    "ux_specialist": "gemini-4-neon",
    "qa_analyst": "gemini-4-neon",
    "system_architect": "gemini-4-carbon",
    "feature_builder": "gemini-4-neon",
    "blackbox_qa": "gemini-4-hydrogen",
    "sec_reviewer": "gemini-4-carbon",
    "release_integrator": "gemini-4-neon",
}

SPECIALIST_MODEL_KEYS: frozenset[str] = frozenset(
    {
        "security_analyst",
        "compliance_analyst",
        "senior_it_architect",
        "ux_specialist",
        "qa_analyst",
    }
)


class StageModels(pydantic.BaseModel):
    """Per-stage Gemini 4 model pins and optional overrides.

    Resolution priority for `resolve(model_key)`:
      1. Explicit per-stage override (e.g. `NARADA_MODEL_QA`, or per-specialist key -> `specialist`).
      2. Explicit global override (`default` / `NARADA_MODEL`).
      3. Curated default pin from `DEFAULT_STAGE_MODELS`.
    """

    default: str | None = None
    repo_architect: str | None = None
    requirements_analyst: str | None = None
    prd_validator: str | None = None
    specialist: str | None = None
    security_analyst: str | None = None
    compliance_analyst: str | None = None
    senior_it_architect: str | None = None
    ux_specialist: str | None = None
    qa_analyst: str | None = None
    system_architect: str | None = None
    feature_builder: str | None = None
    blackbox_qa: str | None = None
    sec_reviewer: str | None = None
    release_integrator: str | None = None

    def resolve(self, model_key: str) -> str:
        """Returns the resolved model ID for a logical stage or specialist key."""
        normalized = model_key.replace("-", "_")
        stage_val = getattr(self, normalized, None)
        if stage_val:
            return str(stage_val)
        if normalized in SPECIALIST_MODEL_KEYS and self.specialist:
            return str(self.specialist)
        if self.default:
            return str(self.default)
        return DEFAULT_STAGE_MODELS.get(normalized, "gemini-4-hydrogen")

    def as_resolved_map(self) -> dict[str, str]:
        """Returns the effective pinned model for every stage and specialist."""
        return {k: self.resolve(k) for k in DEFAULT_STAGE_MODELS if k != "specialist"}


class CrossReviewConfig(pydantic.BaseModel):
    """Configuration for dual concurrent sandboxed reviews on Steps 05 & 06.

    Defaults to two distinct 1P Gemini 4 models in separate isolated Antigravity SDK
    sandboxes (Step 05: `gemini-4-carbon` + `gemini-4-neon`; Step 06: `gemini-4-neon` +
    `gemini-4-carbon`). Can optionally be switched to GEAP / Vertex AI Model Garden
    (`vertex_anthropic` or `vertex_openapi`) via `provider`.
    """

    mode: CrossReviewMode = CrossReviewMode.AUTO
    provider: CrossReviewProvider = CrossReviewProvider.ANTIGRAVITY_SDK
    sec_model: str = "gemini-4-neon"
    release_model: str = "gemini-4-carbon"
    project: str | None = None
    location: str = "global"
    max_diff_chars: int = pydantic.Field(default=80_000, ge=4_000)
    timeout_seconds: float = pydantic.Field(default=180.0, gt=0)
    max_tokens: int = pydantic.Field(default=8192, ge=512)
    enabled_for_sec: bool = True
    enabled_for_release: bool = True


class RepoOverrides(pydantic.BaseModel):
    """Optional repository-level overrides loaded from `<target_repo>/.narada.yml`."""

    frozen_paths: list[str] = pydantic.Field(default_factory=list)
    test_commands: list[str] = pydantic.Field(default_factory=list)
    extra_instructions: str = ""
    merge_method: MergeMethod | None = None
    artifact_dir: str | None = None
    cross_review_mode: CrossReviewMode | None = None
    cross_review_provider: CrossReviewProvider | None = None
    sec_cross_model: str | None = None
    release_cross_model: str | None = None


def resolve_narada_root() -> Path:
    """Finds the root directory of the Narada repository (housing skills/ and agents/)."""
    env_home = os.environ.get("NARADA_HOME")
    if env_home:
        candidate = Path(env_home).expanduser().resolve()
        if (candidate / "skills").is_dir():
            return candidate
    # src/narada/config.py -> repo root is 2 levels up from src/narada
    repo_root = Path(__file__).resolve().parents[2]
    if (repo_root / "skills").is_dir():
        return repo_root
    return Path.cwd().resolve()


def load_repo_overrides(target_repo_path: Path) -> RepoOverrides:
    """Loads optional `.narada.yml` or `.narada.yaml` from the target repository."""
    for filename in (".narada.yml", ".narada.yaml"):
        cfg_path = target_repo_path / filename
        if cfg_path.is_file():
            raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            if isinstance(raw, dict):
                return RepoOverrides.model_validate(raw)
    return RepoOverrides()


def _parse_bool(val: str | bool | None, default: bool) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return val.strip().lower() in ("1", "true", "yes", "on")


def _parse_csv(val: str | None) -> list[str]:
    if not val:
        return []
    return [item.strip() for item in val.split(",") if item.strip()]


class NaradaConfig(pydantic.BaseModel):
    """Runtime configuration for a Narada SDLC pipeline execution."""

    issue_number: int = pydantic.Field(gt=0)
    repository: str = pydantic.Field(
        description="Target GitHub repository in 'owner/repo' format."
    )
    target_repo_path: Path = pydantic.Field(default_factory=lambda: Path.cwd().resolve())
    narada_root: Path = pydantic.Field(default_factory=resolve_narada_root)
    base_branch: str | None = None
    github_token: str = ""
    github_api_url: str = "https://api.github.com"
    github_server_url: str = "https://github.com"

    # Gemini / Vertex AI authentication
    gemini_api_key: str | None = None
    use_vertex: bool = False
    vertex_project: str | None = None
    vertex_location: str | None = None
    vertex_api_key: str | None = None

    # Pipeline controls
    gate_mode: GateMode = GateMode.AUTONOMOUS
    phase: PipelinePhase = PipelinePhase.ALL
    auto_merge: bool = True
    merge_method: MergeMethod = MergeMethod.SQUASH
    enable_sandbox: bool = True
    post_step_updates: bool = True
    frozen_paths: list[str] = pydantic.Field(default_factory=list)
    extra_instructions: str = ""
    test_commands_override: list[str] = pydantic.Field(default_factory=list)
    artifact_dir_rel: str = "docs/narada"
    max_qa_retries: int = pydantic.Field(default=2, ge=0, le=5)
    max_parallel_worktrees: int = pydantic.Field(default=3, ge=1, le=8)

    # SDK operational budgets, model pins & cross-family review
    models: StageModels = pydantic.Field(default_factory=StageModels)
    cross_review: CrossReviewConfig = pydantic.Field(default_factory=CrossReviewConfig)
    max_model_calls_per_stage: int = pydantic.Field(default=150, ge=5)
    max_tool_calls_per_stage: int = pydantic.Field(default=500, ge=10)
    compaction_token_threshold: int = pydantic.Field(default=120_000, ge=16_000)
    command_timeout_seconds: float = pydantic.Field(default=300.0, gt=0)
    dry_run: bool = False

    @pydantic.field_validator("repository")
    @classmethod
    def _validate_repository(cls, v: str) -> str:
        if "/" not in v or len(v.split("/")) != 2 or not all(v.split("/")):
            raise ValueError(f"repository must be in 'owner/repo' format, got {v!r}")
        return v.strip()

    @pydantic.field_validator("target_repo_path", "narada_root", mode="before")
    @classmethod
    def _resolve_path(cls, v: str | Path) -> Path:
        return Path(v).expanduser().resolve()

    @property
    def owner(self) -> str:
        return self.repository.split("/", 1)[0]

    @property
    def repo_name(self) -> str:
        return self.repository.split("/", 1)[1]

    @property
    def skills_dir(self) -> Path:
        return self.narada_root / "skills"

    @property
    def agents_dir(self) -> Path:
        return self.narada_root / "agents"

    @property
    def integration_branch(self) -> str:
        return f"narada/issue-{self.issue_number}"

    @property
    def issue_artifact_rel_dir(self) -> Path:
        return Path(self.artifact_dir_rel) / f"issue-{self.issue_number}"

    @property
    def issue_artifact_dir(self) -> Path:
        return self.target_repo_path / self.issue_artifact_rel_dir

    @property
    def runtime_dir(self) -> Path:
        return self.target_repo_path / ".narada-runtime" / f"issue-{self.issue_number}"

    def build_sdk_auth_kwargs(self) -> dict[str, Any]:
        """Builds authentication kwargs compatible with LocalAgentConfig."""
        if self.use_vertex:
            if self.vertex_api_key:
                return {"vertex": True, "api_key": self.vertex_api_key}
            if self.vertex_project and self.vertex_location:
                return {
                    "vertex": True,
                    "project": self.vertex_project,
                    "location": self.vertex_location,
                }
            raise ValueError(
                "Vertex AI enabled (use_vertex=True), but neither vertex_api_key "
                "(Express Mode) nor both vertex_project and vertex_location (Standard ADC/WIF) "
                "were provided."
            )
        api_key = self.gemini_api_key or os.environ.get("GEMINI_API_KEY")
        if api_key:
            return {"api_key": api_key}
        return {}

    def validate_auth_present(self) -> None:
        """Fails fast if no Gemini API or Vertex AI credentials are configured."""
        kwargs = self.build_sdk_auth_kwargs()
        if not kwargs and not os.environ.get("GEMINI_API_KEY"):
            raise ValueError(
                "Missing Gemini credentials. Provide GEMINI_API_KEY (https://aistudio.google.com/app/api-keys) "
                "or configure Vertex AI (use_vertex=True with GOOGLE_CLOUD_PROJECT + GOOGLE_CLOUD_LOCATION, "
                "or VERTEX_API_KEY)."
            )

    @classmethod
    def from_env(
        cls,
        *,
        issue_number: int | None = None,
        repository: str | None = None,
        target_repo_path: str | Path | None = None,
        gate_mode: str | None = None,
        phase: str | None = None,
        auto_merge: bool | None = None,
        merge_method: str | None = None,
        base_branch: str | None = None,
        dry_run: bool | None = None,
    ) -> NaradaConfig:
        """Constructs NaradaConfig from explicit arguments, GitHub Action env vars, and `.narada.yml`."""
        resolved_target = Path(
            target_repo_path or os.environ.get("GITHUB_WORKSPACE") or Path.cwd()
        ).expanduser().resolve()
        overrides = load_repo_overrides(resolved_target)

        resolved_issue = issue_number or int(os.environ.get("NARADA_ISSUE_NUMBER", "0"))
        resolved_repo = repository or os.environ.get("NARADA_REPOSITORY") or os.environ.get(
            "GITHUB_REPOSITORY", ""
        )

        env_frozen = _parse_csv(os.environ.get("NARADA_FROZEN_PATHS"))
        merged_frozen = list(dict.fromkeys([*overrides.frozen_paths, *env_frozen]))

        raw_gate = (gate_mode or os.environ.get("NARADA_GATE_MODE") or "autonomous").strip().lower()
        raw_phase = (phase or os.environ.get("NARADA_PHASE") or "all").strip().lower()
        raw_merge = (
            merge_method
            or os.environ.get("NARADA_MERGE_METHOD")
            or (overrides.merge_method.value if overrides.merge_method else "squash")
        ).strip().lower()

        use_vertex = _parse_bool(
            os.environ.get("NARADA_USE_VERTEX")
            or os.environ.get("GOOGLE_GENAI_USE_VERTEXAI")
            or os.environ.get("GOOGLE_GENAI_USE_ENTERPRISE"),
            default=False,
        )

        models = StageModels(
            default=os.environ.get("NARADA_MODEL") or None,
            repo_architect=os.environ.get("NARADA_MODEL_REPO_ARCHITECT") or None,
            requirements_analyst=os.environ.get("NARADA_MODEL_REQUIREMENTS") or None,
            prd_validator=os.environ.get("NARADA_MODEL_PRD_VALIDATOR") or None,
            specialist=os.environ.get("NARADA_MODEL_SPECIALIST") or None,
            security_analyst=os.environ.get("NARADA_MODEL_SECURITY_ANALYST") or None,
            compliance_analyst=os.environ.get("NARADA_MODEL_COMPLIANCE_ANALYST") or None,
            senior_it_architect=os.environ.get("NARADA_MODEL_SENIOR_IT_ARCHITECT") or None,
            ux_specialist=os.environ.get("NARADA_MODEL_UX_SPECIALIST") or None,
            qa_analyst=os.environ.get("NARADA_MODEL_QA_ANALYST") or None,
            system_architect=os.environ.get("NARADA_MODEL_ARCHITECT") or None,
            feature_builder=os.environ.get("NARADA_MODEL_BUILDER") or None,
            blackbox_qa=os.environ.get("NARADA_MODEL_QA") or None,
            sec_reviewer=os.environ.get("NARADA_MODEL_SECURITY") or None,
            release_integrator=os.environ.get("NARADA_MODEL_RELEASE") or None,
        )

        raw_cr_mode = (
            os.environ.get("NARADA_CROSS_REVIEW_MODE")
            or (overrides.cross_review_mode.value if overrides.cross_review_mode else "auto")
        ).strip().lower()
        raw_cr_provider = (
            os.environ.get("NARADA_CROSS_REVIEW_PROVIDER")
            or (
                overrides.cross_review_provider.value
                if overrides.cross_review_provider
                else "antigravity_sdk"
            )
        ).strip().lower()
        cr_provider = CrossReviewProvider(raw_cr_provider)
        default_cr_location = (
            "us-central1" if cr_provider == CrossReviewProvider.VERTEX_OPENAPI else "global"
        )
        default_sec_cr = (
            "gemini-4-neon"
            if cr_provider == CrossReviewProvider.ANTIGRAVITY_SDK
            else "claude-opus-5-5"
        )
        default_rel_cr = (
            "gemini-4-carbon"
            if cr_provider == CrossReviewProvider.ANTIGRAVITY_SDK
            else "claude-opus-5-5"
        )
        shared_cr_model = os.environ.get("NARADA_CROSS_REVIEW_MODEL") or None
        sec_cr_model = (
            os.environ.get("NARADA_SEC_CROSS_MODEL")
            or shared_cr_model
            or overrides.sec_cross_model
            or default_sec_cr
        )
        rel_cr_model = (
            os.environ.get("NARADA_RELEASE_CROSS_MODEL")
            or shared_cr_model
            or overrides.release_cross_model
            or default_rel_cr
        )
        vertex_project = os.environ.get("GOOGLE_CLOUD_PROJECT") or None
        cross_review = CrossReviewConfig(
            mode=CrossReviewMode(raw_cr_mode),
            provider=cr_provider,
            sec_model=sec_cr_model,
            release_model=rel_cr_model,
            project=os.environ.get("NARADA_CROSS_REVIEW_PROJECT") or vertex_project,
            location=os.environ.get("NARADA_CROSS_REVIEW_LOCATION") or default_cr_location,
            max_diff_chars=int(os.environ.get("NARADA_CROSS_REVIEW_MAX_DIFF_CHARS", "80000")),
            timeout_seconds=float(os.environ.get("NARADA_CROSS_REVIEW_TIMEOUT", "180")),
            max_tokens=int(os.environ.get("NARADA_CROSS_REVIEW_MAX_TOKENS", "8192")),
            enabled_for_sec=_parse_bool(os.environ.get("NARADA_CROSS_REVIEW_SEC"), default=True),
            enabled_for_release=_parse_bool(
                os.environ.get("NARADA_CROSS_REVIEW_RELEASE"), default=True
            ),
        )

        return cls(
            issue_number=resolved_issue,
            repository=resolved_repo,
            target_repo_path=resolved_target,
            base_branch=base_branch or os.environ.get("NARADA_BASE_BRANCH") or None,
            github_token=os.environ.get("GITHUB_TOKEN", ""),
            github_api_url=os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/"),
            github_server_url=os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/"),
            gemini_api_key=os.environ.get("GEMINI_API_KEY") or None,
            use_vertex=use_vertex,
            vertex_project=vertex_project,
            vertex_location=os.environ.get("GOOGLE_CLOUD_LOCATION") or None,
            vertex_api_key=os.environ.get("VERTEX_API_KEY") or None,
            gate_mode=GateMode(raw_gate),
            phase=PipelinePhase(raw_phase),
            auto_merge=_parse_bool(
                auto_merge if auto_merge is not None else os.environ.get("NARADA_AUTO_MERGE"),
                default=True,
            ),
            merge_method=MergeMethod(raw_merge),
            enable_sandbox=_parse_bool(os.environ.get("NARADA_ENABLE_SANDBOX"), default=True),
            post_step_updates=_parse_bool(
                os.environ.get("NARADA_POST_STEP_UPDATES"), default=True
            ),
            frozen_paths=merged_frozen,
            extra_instructions=overrides.extra_instructions,
            test_commands_override=overrides.test_commands,
            artifact_dir_rel=overrides.artifact_dir
            or os.environ.get("NARADA_ARTIFACT_DIR")
            or "docs/narada",
            max_qa_retries=int(os.environ.get("NARADA_MAX_QA_RETRIES", "2")),
            max_parallel_worktrees=int(os.environ.get("NARADA_MAX_PARALLEL_WORKTREES", "3")),
            models=models,
            cross_review=cross_review,
            max_model_calls_per_stage=int(os.environ.get("NARADA_MAX_MODEL_CALLS", "150")),
            max_tool_calls_per_stage=int(os.environ.get("NARADA_MAX_TOOL_CALLS", "500")),
            compaction_token_threshold=int(
                os.environ.get("NARADA_COMPACTION_THRESHOLD", "120000")
            ),
            dry_run=_parse_bool(
                dry_run if dry_run is not None else os.environ.get("NARADA_DRY_RUN"),
                default=False,
            ),
        )
