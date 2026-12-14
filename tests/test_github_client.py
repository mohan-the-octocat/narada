"""Unit tests for async GitHubClient REST, GraphQL, comment patching, and URL helpers."""

from __future__ import annotations

import httpx
import respx

from narada.github_client import GitHubClient, extract_attachment_urls


def test_extract_attachment_urls() -> None:
    md = (
        "See screenshot ![scam](https://user-images.githubusercontent.com/1/a.png)\n"
        '<img src="https://github.com/user-attachments/assets/abc.jpg" />\n'
        "Ignore http://insecure.example/x.png and dup ![d](https://user-images.githubusercontent.com/1/a.png)"
    )
    urls = extract_attachment_urls(md)
    assert urls == [
        "https://user-images.githubusercontent.com/1/a.png",
        "https://github.com/user-attachments/assets/abc.jpg",
    ]


@respx.mock
async def test_github_client_issue_pr_comments_and_merge() -> None:
    base = "https://api.github.com"
    respx.get(f"{base}/repos/org/demo/issues/15").mock(
        return_value=httpx.Response(
            200,
            json={
                "number": 15,
                "title": "Add rate limiter",
                "body": "Need rate limit ![diag](https://github.com/org/demo/img.png)",
                "state": "open",
                "html_url": "https://github.com/org/demo/issues/15",
                "user": {"login": "alice"},
                "labels": [{"name": "Narada"}],
            },
        )
    )
    respx.get(f"{base}/repos/org/demo/issues/15/comments").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "user": {"login": "bob"},
                    "body": "Please enforce 100 req/min",
                    "created_at": "2026-12-10T10:00:00Z",
                }
            ],
        )
    )
    respx.post(f"{base}/repos/org/demo/issues/15/comments").mock(
        return_value=httpx.Response(201, json={"id": 501, "body": "Initial tracker"})
    )
    patch_route = respx.patch(f"{base}/repos/org/demo/issues/comments/501").mock(
        return_value=httpx.Response(200, json={"id": 501, "body": "Updated tracker"})
    )
    respx.get(f"{base}/repos/org/demo/pulls").mock(return_value=httpx.Response(200, json=[]))
    respx.post(f"{base}/repos/org/demo/pulls").mock(
        return_value=httpx.Response(
            201,
            json={
                "number": 99,
                "html_url": "https://github.com/org/demo/pull/99",
                "node_id": "PR_node_99",
                "state": "open",
                "draft": True,
                "head": {"ref": "narada/issue-15"},
                "base": {"ref": "main"},
            },
        )
    )
    respx.post(f"{base}/graphql").mock(
        return_value=httpx.Response(200, json={"data": {"markPullRequestReadyForReview": {}}})
    )
    respx.put(f"{base}/repos/org/demo/pulls/99/merge").mock(
        return_value=httpx.Response(200, json={"merged": True, "sha": "abc123"})
    )

    async with GitHubClient(
        repository="org/demo",
        token="tok",
        server_url="https://github.enterprise.local/",
    ) as gh:
        assert (
            gh.blob_url("deadbeef1234", "/docs/narada/issue-15/01-repo-map.md")
            == "https://github.enterprise.local/org/demo/blob/deadbeef1234/docs/narada/issue-15/01-repo-map.md"
        )
        assert (
            gh.commit_url("deadbeef1234")
            == "https://github.enterprise.local/org/demo/commit/deadbeef1234"
        )

        issue = await gh.get_issue(15)
        assert issue.number == 15
        assert len(issue.comments) == 1
        assert issue.attachment_urls == ["https://github.com/org/demo/img.png"]
        assert "100 req/min" in issue.to_markdown()

        posted = await gh.post_issue_comment(15, "Initial tracker")
        assert posted["id"] == 501
        updated = await gh.update_issue_comment(501, "Updated tracker")
        assert updated["id"] == 501
        assert patch_route.called

        pr = await gh.create_or_update_pr(
            head_branch="narada/issue-15",
            base_branch="main",
            title="[Narada] #15: Add rate limiter",
            body="Closes #15",
            draft=True,
        )
        assert pr.number == 99
        assert pr.draft is True

        await gh.mark_pr_ready(pr)
        res = await gh.merge_pr(pr_number=99, merge_method="squash")
        assert res["merged"] is True
