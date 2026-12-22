#!/usr/bin/env bash
# Stops this Actions run once the job is cancelled in Niva.
while sleep 20; do
  BODY=$(jq -cn --arg j "$1" '{jobId:$j}')
  SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$NIVA_INTERNAL_SECRET" -binary | openssl base64 -A | tr '+/' '-_' | tr -d '=')
  RES=$(curl -fsS -X POST "$NIVA_WORKER_URL/internal/job-update" -H "x-niva-signature: $SIG" -d "$BODY" || true)
  if [ "$(jq -r '.cancelled // false' <<<"$RES" 2>/dev/null)" = "true" ]; then
    curl -fsS -X POST "$GITHUB_API_URL/repos/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID/cancel" \
      -H "authorization: Bearer $GH_RUN_TOKEN" -H "accept: application/vnd.github+json"
    exit 0
  fi
done
