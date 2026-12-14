"""Unit tests for the GEAP / Vertex AI Model Garden async cross-family reviewer."""

from __future__ import annotations

import httpx
import pytest
import respx

from narada.config import CrossReviewConfig, CrossReviewProvider
from narada.model_garden import (
    ModelGardenAuthError,
    ModelGardenError,
    ModelGardenReviewer,
    build_vertex_anthropic_url,
    build_vertex_openapi_url,
)
from narada.schemas import ReleaseAuditOutput, SecurityReviewOutput


def test_build_vertex_urls() -> None:
    assert build_vertex_anthropic_url("my-proj", "global", "claude-opus-5-5") == (
        "https://aiplatform.googleapis.com/v1/projects/my-proj/locations/global"
        "/publishers/anthropic/models/claude-opus-5-5:rawPredict"
    )
    assert build_vertex_anthropic_url(
        "my-proj", "us-east5", "publishers/anthropic/models/claude-opus-5-5"
    ) == (
        "https://us-east5-aiplatform.googleapis.com/v1/projects/my-proj/locations/us-east5"
        "/publishers/anthropic/models/claude-opus-5-5:rawPredict"
    )
    assert build_vertex_openapi_url("my-proj", "us-central1") == (
        "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/my-proj"
        "/locations/us-central1/endpoints/openapi/chat/completions"
    )
    assert build_vertex_openapi_url("my-proj", "global") == (
        "https://aiplatform.googleapis.com/v1beta1/projects/my-proj"
        "/locations/global/endpoints/openapi/chat/completions"
    )


@respx.mock
async def test_vertex_anthropic_claude_opus_review() -> None:
    cfg = CrossReviewConfig(
        provider=CrossReviewProvider.VERTEX_ANTHROPIC,
        sec_model="claude-opus-5-5",
        project="demo-gcp-proj",
        location="global",
    )
    url = build_vertex_anthropic_url("demo-gcp-proj", "global", "claude-opus-5-5")
    route = respx.post(url).mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "msg_01",
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "```json\n"
                            '{"verdict": "PASS", "test_tampering_detected": false, '
                            '"summary": "Clean diff; auth and timeouts verified.", "findings": []}\n'
                            "```"
                        ),
                    }
                ],
                "usage": {
                    "input_tokens": 2400,
                    "cache_read_input_tokens": 600,
                    "output_tokens": 180,
                },
            },
        )
    )

    reviewer = ModelGardenReviewer(
        cfg,
        token_provider=lambda: ("test-adc-token", "demo-gcp-proj"),
    )
    ok, detail = reviewer.is_available()
    assert ok is True
    assert "demo-gcp-proj" in detail

    out, usage = await reviewer.review(
        stage="sec_reviewer_cross",
        model="claude-opus-5-5",
        system_instructions="Audit this diff.",
        prompt="diff content",
        schema=SecurityReviewOutput,
    )
    assert out.verdict == "PASS"
    assert out.test_tampering_detected is False
    assert usage.model == "claude-opus-5-5"
    assert usage.provider == "geap:vertex_anthropic"
    assert usage.prompt_tokens == 2400
    assert usage.cached_tokens == 600
    assert usage.candidate_tokens == 180
    assert usage.total_tokens == 2580

    assert route.called
    sent_req = route.calls[0].request
    assert sent_req.headers["Authorization"] == "Bearer test-adc-token"
    assert b'"anthropic_version": "vertex-2023-10-16"' in sent_req.content or (
        b'"anthropic_version":"vertex-2023-10-16"' in sent_req.content
    )


@respx.mock
async def test_vertex_openapi_maas_release_audit() -> None:
    cfg = CrossReviewConfig(
        provider=CrossReviewProvider.VERTEX_OPENAPI,
        release_model="deepseek-ai/deepseek-v4.1-flash-maas",
        project="demo-gcp-proj",
        location="us-central1",
    )
    url = build_vertex_openapi_url("demo-gcp-proj", "us-central1")
    respx.post(url).mock(
        return_value=httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": (
                                '{"verdict": "APPROVE", '
                                '"summary": "Diff matches spec; rollback safe.", '
                                '"spec_drift_items": [], "risks": [], '
                                '"compounding_suggestions": ["Pin timeouts in AGENTS.md"]}'
                            ),
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 1500,
                    "completion_tokens": 120,
                    "total_tokens": 1620,
                    "prompt_tokens_details": {"cached_tokens": 300},
                },
            },
        )
    )

    reviewer = ModelGardenReviewer(
        cfg,
        token_provider=lambda: ("test-adc-token", "demo-gcp-proj"),
    )
    out, usage = await reviewer.review(
        stage="release_auditor_cross",
        model="deepseek-ai/deepseek-v4.1-flash-maas",
        system_instructions="Audit release readiness.",
        prompt="evidence",
        schema=ReleaseAuditOutput,
    )
    assert out.verdict == "APPROVE"
    assert out.compounding_suggestions == ["Pin timeouts in AGENTS.md"]
    assert usage.provider == "geap:vertex_openapi"
    assert usage.total_tokens == 1620
    assert usage.cached_tokens == 300


@respx.mock
async def test_retry_on_429_and_schema_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("narada.model_garden.asyncio.sleep", _fast_sleep)

    cfg = CrossReviewConfig(
        provider=CrossReviewProvider.VERTEX_ANTHROPIC,
        project="demo-gcp-proj",
        location="global",
    )
    url = build_vertex_anthropic_url("demo-gcp-proj", "global", "claude-opus-5-5")
    route = respx.post(url).mock(
        side_effect=[
            httpx.Response(429, text="Rate limit exceeded"),
            httpx.Response(
                200,
                json={
                    "content": [
                        {
                            "type": "text",
                            "text": '{"verdict": "PASS", "summary": "OK", "findings": []}',
                        }
                    ],
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                },
            ),
        ]
    )

    reviewer = ModelGardenReviewer(
        cfg,
        token_provider=lambda: ("test-adc-token", "demo-gcp-proj"),
        max_retries=3,
    )
    out, _ = await reviewer.review(
        stage="sec_reviewer_cross",
        model="claude-opus-5-5",
        system_instructions="Audit",
        prompt="diff",
        schema=SecurityReviewOutput,
    )
    assert out.verdict == "PASS"
    assert route.call_count == 2

    # Invalid JSON payload should raise ModelGardenError
    respx.post(url).mock(
        return_value=httpx.Response(
            200,
            json={"content": [{"type": "text", "text": "not json at all"}]},
        )
    )
    with pytest.raises(ModelGardenError, match="failed schema validation"):
        await reviewer.review(
            stage="sec_reviewer_cross",
            model="claude-opus-5-5",
            system_instructions="Audit",
            prompt="diff",
            schema=SecurityReviewOutput,
        )


async def test_missing_adc_or_project_raises_auth_error() -> None:
    cfg = CrossReviewConfig(project=None, location="global")

    def _no_creds() -> tuple[str, str | None]:
        raise ModelGardenAuthError("ADC missing")

    r_missing = ModelGardenReviewer(cfg, token_provider=_no_creds)
    ok, reason = r_missing.is_available()
    assert ok is False
    assert "ADC missing" in reason

    r_no_proj = ModelGardenReviewer(cfg, token_provider=lambda: ("tok", None))
    ok2, reason2 = r_no_proj.is_available()
    assert ok2 is False
    assert "Missing GCP project" in reason2
    with pytest.raises(ModelGardenAuthError, match="Missing GCP project"):
        await r_no_proj.review(
            stage="sec_reviewer_cross",
            model="claude-opus-5-5",
            system_instructions="Audit",
            prompt="diff",
            schema=SecurityReviewOutput,
        )
