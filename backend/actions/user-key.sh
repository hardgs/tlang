#!/usr/bin/env bash
# Prints the job owner's Groq key, falling back to the repo-wide GROQ_API_KEY.
BODY=$(jq -cn --arg id "$1" '{jobId:$id}')
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$NIVA_INTERNAL_SECRET" -binary | openssl base64 -A | tr '+/' '-_' | tr -d '=')
KEY=$(curl -fsS --retry 3 -X POST "$NIVA_WORKER_URL/internal/user-key" -H "x-niva-signature: $SIG" -d "$BODY" || true)
[ -n "$KEY" ] && echo "::add-mask::$KEY" >&2
printf '%s' "${KEY:-$GROQ_API_KEY}"
