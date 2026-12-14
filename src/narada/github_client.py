"""Async GitHub REST & GraphQL client for Narada (no external `gh` CLI required)."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx

logger = logging.getLogger(__name__)

_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\((https://[^)\s]+)\)")
_HTML_IMG_RE = re.compile(r'<img[^>]+src=["\'](https://[^"\']+)["\']', re.IGNORECASE)
_GITHUB_AUTH_HOSTS = frozenset(
    {
        "github.com",
        "api.github.com",
        "raw.githubusercontent.com",
        "user-images.githubusercontent.com",
        "private-user-images.githubusercontent.com",
        "objects.githubusercontent.com",
    }
)
_ALLOWED_ATTACHMENT_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf"})
_MAX_ATTACHMENTS = 5
_MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024  # 10 MiB


@dataclass
class GitHubComment:
    author: str
    body: str
    created_at: str


@dataclass
class GitHubIssue:
    number: int
    title: str
    body: str
    state: str
    html_url: str
    author: str
    labels: list[str] = field(default_factory=list)
    comments: list[GitHubComment] = field(default_factory=list)
    attachment_urls: list[str] = field(default_factory=list)

    def to_markdown(self) -> str:
        """Formats the issue and its comments cleanly for requirements-analyst."""
        lines = [
            f"# GitHub Issue #{self.number}: {self.title}",
            f"- **URL:** {self.html_url}",
            f"- **Author:** @{self.author}",
            f"- **Labels:** {', '.join(self.labels) if self.labels else '(none)'}",
            f"- **State:** {self.state}",
            "",
            "## Description",
            self.body or "(empty description)",
        ]
        if self.comments:
            lines.append("")
            lines.append("## Discussion Comments")
            for idx, c in enumerate(self.comments, start=1):
                lines.append(f"### Comment {idx} by @{c.author} ({c.created_at})")
                lines.append(c.body)
                lines.append("")
        return "\n".join(lines)


@dataclass
class PullRequestInfo:
    number: int
    html_url: str
    node_id: str
    state: str
    draft: bool
    head_ref: str
    base_ref: str


def extract_attachment_urls(text: str) -> list[str]:
    """Extracts unique HTTPS image/attachment URLs from GitHub markdown/HTML text."""
    seen: set[str] = set()
    urls: list[str] = []
    for regex in (_MD_IMAGE_RE, _HTML_IMG_RE):
        for match in regex.finditer(text or ""):
            url = match.group(1).strip()
            if url and url not in seen:
                seen.add(url)
                urls.append(url)
    return urls


class GitHubClient:
    """Thin async GitHub REST/GraphQL client backed by httpx."""

    def __init__(
        self,
        *,
        repository: str,
        token: str,
        api_url: str = "https://api.github.com",
        server_url: str = "https://github.com",
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.repository = repository
        self.owner, self.repo = repository.split("/", 1)
        self.token = token
        self.api_url = api_url.rstrip("/")
        self.server_url = server_url.rstrip("/")
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "narada-sdlc/0.2.0",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.AsyncClient(
            base_url=self.api_url,
            headers=headers,
            timeout=timeout,
            follow_redirects=True,
            transport=transport,
        )

    def blob_url(self, ref: str, rel_path: str) -> str:
        """Builds a clickable GitHub blob URL for an artifact at a specific commit SHA or branch."""
        clean_path = quote(rel_path.lstrip("/"), safe="/-_.~")
        clean_ref = quote(ref, safe="/-_.~")
        return f"{self.server_url}/{self.repository}/blob/{clean_ref}/{clean_path}"

    def commit_url(self, sha: str) -> str:
        """Builds a clickable GitHub commit URL."""
        return f"{self.server_url}/{self.repository}/commit/{sha}"

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> GitHubClient:
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.aclose()

    async def get_default_branch(self) -> str:
        resp = await self._client.get(f"/repos/{self.repository}")
        resp.raise_for_status()
        return str(resp.json().get("default_branch") or "main")

    async def get_issue(self, issue_number: int) -> GitHubIssue:
        resp = await self._client.get(f"/repos/{self.repository}/issues/{issue_number}")
        resp.raise_for_status()
        data = resp.json()

        comments_resp = await self._client.get(
            f"/repos/{self.repository}/issues/{issue_number}/comments",
            params={"per_page": 100},
        )
        comments_resp.raise_for_status()
        comments = [
            GitHubComment(
                author=str((c.get("user") or {}).get("login") or "unknown"),
                body=str(c.get("body") or ""),
                created_at=str(c.get("created_at") or ""),
            )
            for c in comments_resp.json()
        ]

        body = str(data.get("body") or "")
        all_urls = extract_attachment_urls(body)
        for c in comments:
            for url in extract_attachment_urls(c.body):
                if url not in all_urls:
                    all_urls.append(url)

        return GitHubIssue(
            number=int(data["number"]),
            title=str(data.get("title") or ""),
            body=body,
            state=str(data.get("state") or "open"),
            html_url=str(data.get("html_url") or ""),
            author=str((data.get("user") or {}).get("login") or "unknown"),
            labels=[str(lbl["name"]) for lbl in data.get("labels") or [] if "name" in lbl],
            comments=comments,
            attachment_urls=all_urls,
        )

    async def download_attachments(
        self,
        issue: GitHubIssue,
        dest_dir: Path,
    ) -> list[Path]:
        """Downloads up to 5 HTTPS image/PDF attachments for multimodal ingestion."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        saved: list[Path] = []

        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as dl:
            for idx, url in enumerate(issue.attachment_urls[:_MAX_ATTACHMENTS], start=1):
                parsed = urlparse(url)
                if parsed.scheme != "https":
                    continue
                ext = Path(parsed.path).suffix.lower() or ".png"
                if ext not in _ALLOWED_ATTACHMENT_EXTS:
                    ext = ".png"
                headers: dict[str, str] = {"User-Agent": "narada-sdlc/0.2.0"}
                # Never forward GITHUB_TOKEN to non-GitHub hosts.
                if self.token and parsed.hostname in _GITHUB_AUTH_HOSTS:
                    headers["Authorization"] = f"Bearer {self.token}"
                try:
                    resp = await dl.get(url, headers=headers)
                    resp.raise_for_status()
                    if len(resp.content) > _MAX_ATTACHMENT_BYTES:
                        logger.warning(
                            "Skipping oversized attachment (%d bytes): %s", len(resp.content), url
                        )
                        continue
                    out_path = dest_dir / f"attachment_{idx}{ext}"
                    out_path.write_bytes(resp.content)
                    saved.append(out_path)
                except Exception as exc:
                    logger.warning("Could not download issue attachment %s: %s", url, exc)
        return saved

    async def post_issue_comment(self, issue_number: int, body: str) -> dict[str, Any]:
        resp = await self._client.post(
            f"/repos/{self.repository}/issues/{issue_number}/comments",
            json={"body": body},
        )
        resp.raise_for_status()
        return resp.json()

    async def update_issue_comment(self, comment_id: int, body: str) -> dict[str, Any]:
        resp = await self._client.patch(
            f"/repos/{self.repository}/issues/comments/{comment_id}",
            json={"body": body},
        )
        resp.raise_for_status()
        return resp.json()

    async def add_labels(self, issue_number: int, labels: list[str]) -> None:
        if not labels:
            return
        resp = await self._client.post(
            f"/repos/{self.repository}/issues/{issue_number}/labels",
            json={"labels": labels},
        )
        resp.raise_for_status()

    async def remove_label(self, issue_number: int, label: str) -> None:
        resp = await self._client.delete(
            f"/repos/{self.repository}/issues/{issue_number}/labels/{label}"
        )
        if resp.status_code not in (200, 204, 404):
            resp.raise_for_status()

    async def find_open_pr(self, head_branch: str) -> PullRequestInfo | None:
        resp = await self._client.get(
            f"/repos/{self.repository}/pulls",
            params={"state": "open", "head": f"{self.owner}:{head_branch}"},
        )
        resp.raise_for_status()
        items = resp.json()
        if not items:
            return None
        pr = items[0]
        return PullRequestInfo(
            number=int(pr["number"]),
            html_url=str(pr["html_url"]),
            node_id=str(pr.get("node_id") or ""),
            state=str(pr["state"]),
            draft=bool(pr.get("draft", False)),
            head_ref=str((pr.get("head") or {}).get("ref") or head_branch),
            base_ref=str((pr.get("base") or {}).get("ref") or ""),
        )

    async def create_or_update_pr(
        self,
        *,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
        draft: bool = False,
    ) -> PullRequestInfo:
        existing = await self.find_open_pr(head_branch)
        if existing:
            resp = await self._client.patch(
                f"/repos/{self.repository}/pulls/{existing.number}",
                json={"title": title, "body": body},
            )
            resp.raise_for_status()
            pr = resp.json()
        else:
            resp = await self._client.post(
                f"/repos/{self.repository}/pulls",
                json={
                    "title": title,
                    "body": body,
                    "head": head_branch,
                    "base": base_branch,
                    "draft": draft,
                },
            )
            resp.raise_for_status()
            pr = resp.json()

        return PullRequestInfo(
            number=int(pr["number"]),
            html_url=str(pr["html_url"]),
            node_id=str(pr.get("node_id") or ""),
            state=str(pr["state"]),
            draft=bool(pr.get("draft", False)),
            head_ref=str((pr.get("head") or {}).get("ref") or head_branch),
            base_ref=str((pr.get("base") or {}).get("ref") or base_branch),
        )

    async def mark_pr_ready(self, pr: PullRequestInfo) -> None:
        if not pr.draft or not pr.node_id:
            return
        mutation = (
            "mutation($id: ID!) { "
            "markPullRequestReadyForReview(input: {pullRequestId: $id}) { "
            "pullRequest { isDraft } } }"
        )
        graphql_url = (
            f"{self.api_url}/graphql"
            if not self.api_url.endswith("/v3")
            else self.api_url[:-3] + "/graphql"
        )
        resp = await self._client.post(
            graphql_url,
            json={"query": mutation, "variables": {"id": pr.node_id}},
        )
        resp.raise_for_status()

    async def merge_pr(
        self,
        *,
        pr_number: int,
        merge_method: str = "squash",
        commit_title: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"merge_method": merge_method}
        if commit_title:
            payload["commit_title"] = commit_title
        resp = await self._client.put(
            f"/repos/{self.repository}/pulls/{pr_number}/merge",
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()
