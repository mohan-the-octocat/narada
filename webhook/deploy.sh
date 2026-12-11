#!/usr/bin/env bash
set -euo pipefail

# Deploy Narada GitHub Webhook Dispatcher to Google Cloud Run.
# Prerequisites:
#   1. Create Secret Manager secrets:
#        narada-webhook-secret   (shared secret configured on GitHub Webhook / App)
#        narada-dispatch-token   (PAT or GitHub App token with contents:write on Narada repo)
#   2. Export PROJECT_ID, REGION (default: us-central1), NARADA_REPO, ALLOWED_REPOS.

PROJECT_ID="${PROJECT_ID:?Set PROJECT_ID}"
REGION="${REGION:-us-central1}"
SERVICE_NAME="${SERVICE_NAME:-narada-webhook}"
NARADA_REPO="${NARADA_REPO:-mohan-the-octocat/narada}"
ALLOWED_REPOS="${ALLOWED_REPOS:-}"
TRIGGER_LABEL="${TRIGGER_LABEL:-Narada}"
DEFAULT_GATE_MODE="${DEFAULT_GATE_MODE:-autonomous}"

gcloud run deploy "${SERVICE_NAME}" \
  --project="${PROJECT_ID}" \
  --region="${REGION}" \
  --source="." \
  --allow-unauthenticated \
  --set-env-vars="NARADA_REPO=${NARADA_REPO},NARADA_TRIGGER_LABEL=${TRIGGER_LABEL},NARADA_DEFAULT_GATE_MODE=${DEFAULT_GATE_MODE},ALLOWED_REPOS=${ALLOWED_REPOS}" \
  --set-secrets="GITHUB_WEBHOOK_SECRET=narada-webhook-secret:latest,NARADA_DISPATCH_TOKEN=narada-dispatch-token:latest" \
  --min-instances=0 \
  --max-instances=5 \
  --quiet
