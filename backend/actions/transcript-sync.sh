#!/usr/bin/env bash
# Push ASR transcript chunks into the Worker's FTS index (UPDATE 10).
#
# usage: transcript-sync.sh <title_id> <transcript.jsonl> [season] [episode]
#
# The JSONL carries {time_ms, text} rows per 10-minute ASR chunk; this script
# widens them to {startMs, endMs, text} chunk windows before signing.
#
# Requires env: NIVA_WORKER_URL, NIVA_INTERNAL_SECRET
set -euo pipefail

T="$1"; FILE="$2"; SEASON="${3:-}"; EPISODE="${4:-}"

CHUNK_MS=600000
ROWS=$(jq -c --argjson chunk "$CHUNK_MS" \
  '{startMs:.time_ms, endMs:(.time_ms + $chunk), text:.text}' "$FILE" | jq -s '.')

BODY=$(jq -n --arg t "$T" \
  --argjson season "${SEASON:-null}" --argjson episode "${EPISODE:-null}" \
  --argjson chunks "$ROWS" \
  '{titleId:$t, season:$season, episode:$episode, chunks:$chunks}')

SIG=$(printf '%s' "$BODY" \
  | openssl dgst -sha256 -hmac "$NIVA_INTERNAL_SECRET" -binary \
  | openssl base64 -A | tr '+/' '-_' | tr -d '=')

curl -fsS --retry 3 -X POST "$NIVA_WORKER_URL/internal/transcript-sync" \
  -H "content-type: application/json" \
  -H "x-niva-signature: $SIG" \
  -d "$BODY"
echo ""
echo "transcript synced for title $T ($(echo "$ROWS" | jq length) chunks)"
