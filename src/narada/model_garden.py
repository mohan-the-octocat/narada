"""GEAP / Vertex AI Model Garden async client for non-1P cross-family reviews.

Supports two managed Vertex AI / GEAP transports authenticated via standard GCP
Application Default Credentials (ADC / GitHub Actions Workload Identity Federation):
  1. `vertex_anthropic` — Anthropic Claude models (e.g. `claude-opus-5-5`) via
     Vertex `:rawPredict` Messages API.
  2. `vertex_openapi` — Open-weight / partner MaaS models (e.g. DeepSeek, Qwen,
     Llama, Mistral) via Vertex `endpoints/openapi/chat/completions`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable
from typing import Any, Protocol, TypeVar

import google.auth
import google.auth.transport.requests
import httpx
import pydantic

from narada.config import CrossReviewConfig, CrossReviewProvider
from narada.schemas import StageUsage

logger = logging.getLogger(__name__)
TModel = TypeVar("TModel", bound=pydantic.BaseModel)

_CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


class ModelGardenError(RuntimeError):
    """Raised when a GEAP / Vertex AI Model Garden review request fails."""


class ModelGardenAuthError(ModelGardenError):
    """Raised when GCP ADC credentials or project ID are unavailable."""


class CrossFamilyReviewer(Protocol):
    """Protocol for running structured non-1P cross-family review passes."""

    async def review(
        self,
        *,
        stage: str,
        model: str,
        system_instructions: str,
        prompt: str,
        schema: type[TModel],
    ) -> tuple[TModel, StageUsage]: ...

    def is_available(self) -> tuple[bool, str]: ...


def _extract_json_block(text: str) -> dict[str, Any]:
    """Extracts a JSON object from raw or markdown-fenced model output."""
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidate = fenced.group(1) if fenced else text.strip()
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start != -1 and end != -1 and end > start:
        candidate = candidate[start : end + 1]
    return json.loads(candidate)


def _fetch_gcp_adc_token_sync() -> tuple[str, str | None]:
    """Synchronously resolves a GCP OAuth2 Bearer token and default project via ADC."""
    try:
        creds, detected_project = google.auth.default(scopes=[_CLOUD_PLATFORM_SCOPE])
        if not creds.valid or not creds.token:
            creds.refresh(google.auth.transport.requests.Request())
        if not creds.token:
            raise ModelGardenAuthError("GCP ADC returned an empty access token.")
        return str(creds.token), str(detected_project) if detected_project else None
    except ModelGardenAuthError:
        raise
    except Exception as exc:
        raise ModelGardenAuthError(f"Unable to acquire GCP ADC token: {exc}") from exc


def _vertex_host(location: str) -> str:
    return (
        "aiplatform.googleapis.com"
        if location.strip().lower() == "global"
        else f"{location.strip()}-aiplatform.googleapis.com"
    )


def build_vertex_anthropic_url(project: str, location: str, model: str) -> str:
    """Constructs the GEAP / Vertex AI Anthropic `:rawPredict` endpoint URL."""
    host = _vertex_host(location)
    clean_model = model.removeprefix("publishers/anthropic/models/").strip()
    return (
        f"https://{host}/v1/projects/{project}/locations/{location}"
        f"/publishers/anthropic/models/{clean_model}:rawPredict"
    )


def build_vertex_openapi_url(project: str, location: str) -> str:
    """Constructs the GEAP / Vertex AI Model Garden OpenAI-compatible chat completions URL."""
    host = _vertex_host(location)
    return (
        f"https://{host}/v1beta1/projects/{project}/locations/{location}"
        "/endpoints/openapi/chat/completions"
    )


class ModelGardenReviewer:
    """Async client for invoking non-1P frontier models in GEAP / Vertex AI Model Garden."""

    def __init__(
        self,
        config: CrossReviewConfig,
        *,
        token_provider: Callable[[], tuple[str, str | None]] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        max_retries: int = 3,
    ):
        self.config = config
        self._token_provider = token_provider or _fetch_gcp_adc_token_sync
        self._transport = transport
        self._max_retries = max(1, max_retries)

    def is_available(self) -> tuple[bool, str]:
        """Checks whether GCP ADC credentials and project ID can be resolved."""
        try:
            token, detected_project = self._token_provider()
        except ModelGardenAuthError as exc:
            return False, str(exc)
        project = self.config.project or detected_project
        if not token:
            return False, "Empty GCP ADC token."
        if not project:
            return False, "Missing GCP project (set GOOGLE_CLOUD_PROJECT or NARADA_CROSS_REVIEW_PROJECT)."
        return True, f"project={project}, location={self.config.location}, provider={self.config.provider.value}"

    async def _get_token_and_project(self) -> tuple[str, str]:
        token, detected_project = await asyncio.to_thread(self._token_provider)
        project = self.config.project or detected_project
        if not project:
            raise ModelGardenAuthError(
                "Missing GCP project for GEAP Model Garden. Set GOOGLE_CLOUD_PROJECT "
                "or NARADA_CROSS_REVIEW_PROJECT."
            )
        return token, project

    async def _post_with_retry(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(1, self._max_retries + 1):
            try:
                resp = await client.post(url, headers=headers, json=payload)
                if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                    await asyncio.sleep(min(2.0**attempt, 10.0))
                    continue
                if resp.status_code >= 400:
                    raise ModelGardenError(
                        f"GEAP Model Garden HTTP {resp.status_code} from {url}: {resp.text[:500]}"
                    )
                return resp.json()
            except ModelGardenError:
                raise
            except Exception as exc:
                last_error = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(min(2.0**attempt, 10.0))
                    continue
        raise ModelGardenError(f"GEAP Model Garden request failed after retries: {last_error}")

    async def review(
        self,
        *,
        stage: str,
        model: str,
        system_instructions: str,
        prompt: str,
        schema: type[TModel],
    ) -> tuple[TModel, StageUsage]:
        """Executes a single structured review call against GEAP Model Garden."""
        token, project = await self._get_token_and_project()
        schema_json = json.dumps(schema.model_json_schema(), indent=2)
        strict_system = (
            f"{system_instructions}\n\n"
            "CRITICAL OUTPUT CONTRACT: Respond with ONLY a single valid JSON object matching "
            f"this JSON Schema (no surrounding prose):\n```json\n{schema_json}\n```"
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "narada-sdlc/0.2.0",
        }

        async with httpx.AsyncClient(
            timeout=self.config.timeout_seconds,
            transport=self._transport,
        ) as client:
            if self.config.provider == CrossReviewProvider.VERTEX_ANTHROPIC:
                url = build_vertex_anthropic_url(project, self.config.location, model)
                payload = {
                    "anthropic_version": "vertex-2023-10-16",
                    "max_tokens": self.config.max_tokens,
                    "temperature": 0.0,
                    "system": strict_system,
                    "messages": [{"role": "user", "content": prompt}],
                }
                data = await self._post_with_retry(client, url, headers=headers, payload=payload)
                text_parts = [
                    str(block.get("text", ""))
                    for block in data.get("content", [])
                    if isinstance(block, dict) and block.get("type") == "text"
                ]
                raw_text = "\n".join(text_parts).strip()
                usage_raw = data.get("usage") or {}
                prompt_tokens = int(usage_raw.get("input_tokens") or 0)
                cached_tokens = int(usage_raw.get("cache_read_input_tokens") or 0)
                candidate_tokens = int(usage_raw.get("output_tokens") or 0)
                total_tokens = prompt_tokens + candidate_tokens
            else:
                url = build_vertex_openapi_url(project, self.config.location)
                payload = {
                    "model": model,
                    "temperature": 0.0,
                    "max_tokens": self.config.max_tokens,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": strict_system},
                        {"role": "user", "content": prompt},
                    ],
                }
                data = await self._post_with_retry(client, url, headers=headers, payload=payload)
                choices = data.get("choices") or []
                if not choices:
                    raise ModelGardenError(f"Empty choices returned from {url}: {data}")
                raw_text = str((choices[0].get("message") or {}).get("content") or "").strip()
                usage_raw = data.get("usage") or {}
                prompt_tokens = int(usage_raw.get("prompt_tokens") or 0)
                cached_tokens = int(
                    ((usage_raw.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0
                )
                candidate_tokens = int(usage_raw.get("completion_tokens") or 0)
                total_tokens = int(usage_raw.get("total_tokens") or (prompt_tokens + candidate_tokens))

        try:
            parsed = schema.model_validate(_extract_json_block(raw_text))
        except Exception as exc:
            raise ModelGardenError(
                f"Model Garden response from '{model}' failed schema validation: {exc}\n"
                f"Raw snippet: {raw_text[:400]}"
            ) from exc

        usage = StageUsage(
            stage=stage,
            model=model,
            provider=f"geap:{self.config.provider.value}",
            prompt_tokens=prompt_tokens,
            cached_tokens=cached_tokens,
            candidate_tokens=candidate_tokens,
            thoughts_tokens=0,
            total_tokens=total_tokens,
        )
        logger.info(
            "Completed GEAP Model Garden stage '%s' (model=%s, provider=%s, total_tokens=%d)",
            stage,
            model,
            self.config.provider.value,
            total_tokens,
        )
        return parsed, usage
