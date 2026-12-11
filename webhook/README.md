# Narada Cloud Run Webhook Dispatcher

Centralized webhook receiver that triggers Narada (`repository_dispatch` -> `.github/workflows/narada-dispatch.yml`) whenever **any** authorized external GitHub repository labels an issue with **`Narada`** (or posts `/narada run`, `/narada approve`, `/narada merge`) — **with zero GitHub Actions YAML in the external repository**.

## Architecture
```
External Repo (Issue labeled "Narada")
   │  GitHub Webhook (HMAC-SHA256 signed)
   ▼
Cloud Run: narada-webhook (/webhook/github)
   │  Verifies X-Hub-Signature-256 + ALLOWED_REPOS + Delivery dedup
   │  POST /repos/<owner>/narada/dispatches (event_type: narada_issue)
   ▼
Narada Repo (.github/workflows/narada-dispatch.yml)
   │  Mints GitHub App installation token for external repo
   │  Checks out external repo + runs Narada 6-step Antigravity SDK pipeline
   ▼
External Repo: Blueprint PR -> Build -> Zero-Context QA -> InfoSec -> Merge
```

## Environment Variables
| Variable | Required | Default | Description |
|---|---|---|---|
| `GITHUB_WEBHOOK_SECRET` | Yes | — | Shared HMAC-SHA256 secret configured on the GitHub Webhook / GitHub App |
| `NARADA_DISPATCH_TOKEN` | Yes | — | Token with `contents:write` on `NARADA_REPO` to call `repository_dispatch` |
| `NARADA_REPO` | No | `mohan-the-octocat/narada` | Central Narada repository receiving `repository_dispatch` |
| `NARADA_TRIGGER_LABEL` | No | `Narada` | Issue label that launches Narada (case-insensitive) |
| `NARADA_DEFAULT_GATE_MODE` | No | `autonomous` | `autonomous` or `gated` |
| `NARADA_DEFAULT_AUTO_MERGE` | No | `true` | Auto-merge PR when QA & InfoSec pass |
| `ALLOWED_REPOS` | Recommended | *(empty = all)* | Comma-separated allowlist (`my-org/*,my-user/demo-repo`) |

## Setup
1. Store secrets in Secret Manager (`narada-webhook-secret`, `narada-dispatch-token`).
2. Run `./deploy.sh` to deploy to Cloud Run and copy the HTTPS URL.
3. In your GitHub Organization (or target repo) -> **Settings -> Webhooks -> Add webhook**:
   - **Payload URL:** `https://<cloud-run-url>/webhook/github`
   - **Content type:** `application/json`
   - **Secret:** value of `narada-webhook-secret`
   - **Events:** select **Issues** and **Issue comments**.
4. Configure `NARADA_APP_ID` + `NARADA_APP_PRIVATE_KEY` (or `NARADA_CROSS_REPO_TOKEN`) and `GEMINI_API_KEY` (or Vertex WIF secrets) on the central Narada repository.
