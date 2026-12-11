"""Unit tests for the Narada Cloud Run GitHub Webhook Dispatcher."""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

_WEBHOOK_PATH = Path(__file__).resolve().parents[1] / "webhook" / "app.py"
_SPEC = importlib.util.spec_from_file_location("narada_webhook_app", _WEBHOOK_PATH)
assert _SPEC and _SPEC.loader
webhook_app = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(webhook_app)


def _sign(secret: str, payload: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


@pytest.fixture(autouse=True)
def _clean_deliveries(monkeypatch: pytest.MonkeyPatch) -> None:
    webhook_app._seen_deliveries.clear()
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "super-secret")
    monkeypatch.setenv("NARADA_DISPATCH_TOKEN", "ghp_dispatch_tok")
    monkeypatch.setenv("NARADA_REPO", "mohan-the-octocat/narada")
    monkeypatch.setenv("ALLOWED_REPOS", "mohan-the-octocat/*,acme/payments")


def test_healthz() -> None:
    client = TestClient(webhook_app.app)
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_invalid_signature_rejected_fail_closed() -> None:
    client = TestClient(webhook_app.app)
    body = json.dumps({"action": "labeled"}).encode()
    resp = client.post(
        "/webhook/github",
        content=body,
        headers={
            "X-GitHub-Event": "issues",
            "X-Hub-Signature-256": "sha256=deadbeef",
        },
    )
    assert resp.status_code == 401


@respx.mock
def test_narada_label_dispatches_and_deduplicates() -> None:
    route = respx.post("https://api.github.com/repos/mohan-the-octocat/narada/dispatches").mock(
        return_value=httpx.Response(204)
    )
    payload = {
        "action": "labeled",
        "label": {"name": "Narada"},
        "issue": {"number": 42},
        "repository": {"full_name": "acme/payments"},
    }
    body = json.dumps(payload).encode()
    headers = {
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": "deliv-1001",
        "X-Hub-Signature-256": _sign("super-secret", body),
    }

    client = TestClient(webhook_app.app)
    resp1 = client.post("/webhook/github", content=body, headers=headers)
    assert resp1.status_code == 200
    data = resp1.json()
    assert data["status"] == "dispatched"
    assert data["issue_number"] == 42
    assert data["phase"] == "all"
    assert route.call_count == 1

    # Duplicate delivery ID is ignored cleanly
    resp2 = client.post("/webhook/github", content=body, headers=headers)
    assert resp2.status_code == 200
    assert resp2.json()["reason"] == "duplicate_delivery"
    assert route.call_count == 1


@respx.mock
def test_issue_comment_approve_and_merge_commands() -> None:
    respx.post("https://api.github.com/repos/mohan-the-octocat/narada/dispatches").mock(
        return_value=httpx.Response(204)
    )
    client = TestClient(webhook_app.app)

    for cmd, expected_phase, deliv in (
        ("/narada approve", "implement", "deliv-2001"),
        ("/narada merge", "merge", "deliv-2002"),
    ):
        body = json.dumps(
            {
                "action": "created",
                "comment": {"body": cmd},
                "issue": {"number": 7},
                "repository": {"full_name": "mohan-the-octocat/demo-app"},
            }
        ).encode()
        resp = client.post(
            "/webhook/github",
            content=body,
            headers={
                "X-GitHub-Event": "issue_comment",
                "X-GitHub-Delivery": deliv,
                "X-Hub-Signature-256": _sign("super-secret", body),
            },
        )
        assert resp.status_code == 200
        assert resp.json()["phase"] == expected_phase
        assert resp.json()["gate_mode"] == "gated"


def test_disallowed_repo_rejected_403() -> None:
    client = TestClient(webhook_app.app)
    body = json.dumps(
        {
            "action": "labeled",
            "label": {"name": "Narada"},
            "issue": {"number": 9},
            "repository": {"full_name": "stranger/untrusted"},
        }
    ).encode()
    resp = client.post(
        "/webhook/github",
        content=body,
        headers={
            "X-GitHub-Event": "issues",
            "X-GitHub-Delivery": "deliv-3001",
            "X-Hub-Signature-256": _sign("super-secret", body),
        },
    )
    assert resp.status_code == 403
