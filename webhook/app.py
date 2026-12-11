"""Cloud Run GitHub Webhook Dispatcher for Narada.

Listens for GitHub `issues` (labeled with "Narada") and `issue_comment`
(`/narada run`, `/narada approve`, `/narada merge`) webhook events from any
authorized external repository and triggers `repository_dispatch` on the central
Narada repository so target repos need zero GitHub Actions YAML.
"""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import logging
import os
from collections import OrderedDict
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException, Request

logger = logging.getLogger("narada.webhook")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))

app = FastAPI(title="Narada GitHub Webhook Dispatcher", version="0.1.0")

_MAX_SEEN_DELIVERIES = 2048
_seen_deliveries: OrderedDict[str, None] = OrderedDict()


def _get_settings() -> dict[str, Any]:
    allowed_raw = os.environ.get("ALLOWED_REPOS", "").strip()
    allowed_patterns = [p.strip() for p in allowed_raw.split(",") if p.strip()]
    return {
        "webhook_secret": os.environ.get("GITHUB_WEBHOOK_SECRET", ""),
        "dispatch_token": os.environ.get("NARADA_DISPATCH_TOKEN", ""),
        "narada_repo": os.environ.get("NARADA_REPO", "mohan-the-octocat/narada").strip(),
        "trigger_label": os.environ.get("NARADA_TRIGGER_LABEL", "Narada").strip(),
        "default_gate_mode": os.environ.get("NARADA_DEFAULT_GATE_MODE", "autonomous").strip(),
        "default_auto_merge": os.environ.get("NARADA_DEFAULT_AUTO_MERGE", "true").strip(),
        "allowed_repos": allowed_patterns,
        "github_api_url": os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/"),
    }


def verify_github_signature(secret: str, body: bytes, signature_header: str | None) -> bool:
    """Verifies GitHub HMAC-SHA256 webhook signature (fail-closed)."""
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def is_repo_allowed(full_name: str, patterns: list[str]) -> bool:
    """Checks an optional allowlist of `owner/repo` or `owner/*` glob patterns."""
    if not patterns:
        return True
    return any(fnmatch.fnmatch(full_name.lower(), pat.lower()) for pat in patterns)


def parse_trigger_event(
    *,
    event_type: str,
    payload: dict[str, Any],
    trigger_label: str,
    default_gate_mode: str,
) -> dict[str, Any] | None:
    """Extracts a dispatchable Narada job from a GitHub webhook payload, or returns None."""
    repo = payload.get("repository") or {}
    full_name = str(repo.get("full_name") or "")
    if "/" not in full_name:
        return None
    owner, repo_name = full_name.split("/", 1)

    issue = payload.get("issue") or {}
    issue_number = issue.get("number")
    if not issue_number:
        return None

    action = str(payload.get("action") or "")

    # 1. Issue labeled with "Narada" (case-insensitive)
    if event_type == "issues" and action == "labeled":
        label_name = str((payload.get("label") or {}).get("name") or "")
        if label_name.lower() != trigger_label.lower():
            return None
        phase = "blueprint" if default_gate_mode == "gated" else "all"
        return {
            "target_repo": full_name,
            "target_owner": owner,
            "target_repo_name": repo_name,
            "issue_number": int(issue_number),
            "trigger_event": "issues.labeled",
            "gate_mode": default_gate_mode,
            "phase": phase,
        }

    # 2. Issue comment slash commands: `/narada run`, `/narada approve`, `/narada merge`
    if event_type == "issue_comment" and action == "created":
        comment_body = str((payload.get("comment") or {}).get("body") or "").strip()
        first_line = comment_body.splitlines()[0].strip().lower() if comment_body else ""
        if first_line.startswith("/narada approve"):
            return {
                "target_repo": full_name,
                "target_owner": owner,
                "target_repo_name": repo_name,
                "issue_number": int(issue_number),
                "trigger_event": "issue_comment.approve",
                "gate_mode": "gated",
                "phase": "implement",
            }
        if first_line.startswith("/narada merge"):
            return {
                "target_repo": full_name,
                "target_owner": owner,
                "target_repo_name": repo_name,
                "issue_number": int(issue_number),
                "trigger_event": "issue_comment.merge",
                "gate_mode": "gated",
                "phase": "merge",
            }
        if first_line.startswith("/narada run"):
            return {
                "target_repo": full_name,
                "target_owner": owner,
                "target_repo_name": repo_name,
                "issue_number": int(issue_number),
                "trigger_event": "issue_comment.run",
                "gate_mode": default_gate_mode,
                "phase": "blueprint" if default_gate_mode == "gated" else "all",
            }

    return None


def _record_delivery(delivery_id: str | None) -> bool:
    """Returns True if this delivery_id is new; False if duplicate."""
    if not delivery_id:
        return True
    if delivery_id in _seen_deliveries:
        return False
    _seen_deliveries[delivery_id] = None
    while len(_seen_deliveries) > _MAX_SEEN_DELIVERIES:
        _seen_deliveries.popitem(last=False)
    return True


async def dispatch_to_narada(
    *,
    client_payload: dict[str, Any],
    settings: dict[str, Any],
    http_client: httpx.AsyncClient | None = None,
) -> None:
    token = settings["dispatch_token"]
    if not token:
        raise HTTPException(status_code=500, detail="NARADA_DISPATCH_TOKEN is not configured.")
    url = f"{settings['github_api_url']}/repos/{settings['narada_repo']}/dispatches"
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "narada-webhook-dispatcher/0.1.0",
    }
    body = {
        "event_type": "narada_issue",
        "client_payload": {
            **client_payload,
            "auto_merge": settings["default_auto_merge"],
        },
    }
    if http_client is not None:
        resp = await http_client.post(url, headers=headers, json=body)
    else:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(url, headers=headers, json=body)

    if resp.status_code not in (200, 201, 204):
        logger.error("repository_dispatch failed (%d): %s", resp.status_code, resp.text)
        raise HTTPException(
            status_code=502,
            detail=f"GitHub repository_dispatch failed with HTTP {resp.status_code}",
        )


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/webhook/github")
async def handle_github_webhook(
    request: Request,
    x_github_event: str = Header(default=""),
    x_github_delivery: str | None = Header(default=None),
    x_hub_signature_256: str | None = Header(default=None),
) -> dict[str, Any]:
    settings = _get_settings()
    raw_body = await request.body()

    if not settings["webhook_secret"]:
        raise HTTPException(status_code=500, detail="GITHUB_WEBHOOK_SECRET is not configured.")

    if not verify_github_signature(settings["webhook_secret"], raw_body, x_hub_signature_256):
        raise HTTPException(status_code=401, detail="Invalid X-Hub-Signature-256 signature.")

    if x_github_event == "ping":
        return {"status": "pong"}

    if not _record_delivery(x_github_delivery):
        return {"status": "ignored", "reason": "duplicate_delivery"}

    payload = await request.json()
    job = parse_trigger_event(
        event_type=x_github_event,
        payload=payload,
        trigger_label=settings["trigger_label"],
        default_gate_mode=settings["default_gate_mode"],
    )
    if job is None:
        return {"status": "ignored", "reason": "event_not_matching_trigger"}

    if not is_repo_allowed(job["target_repo"], settings["allowed_repos"]):
        raise HTTPException(status_code=403, detail=f"Repository not allowed: {job['target_repo']}")

    await dispatch_to_narada(client_payload=job, settings=settings)
    logger.info(
        "Dispatched Narada for %s#%d (phase=%s, event=%s)",
        job["target_repo"],
        job["issue_number"],
        job["phase"],
        job["trigger_event"],
    )
    return {"status": "dispatched", **job}
