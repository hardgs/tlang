#!/usr/bin/env bash
# Finalize a job: mark done and upsert the library title with its release.
#
# usage: finalize.sh <job_id> <title_id> <title_name> <year> <release_name> \
#                    <file_base> <size_bytes> <has_subtitle true|false> [files_json] \
#                    [chapters_json] [hdr_format] [runtime_minutes] [season] \
#                    [episode] [tracks_json]
#   files_json:      [{"name","driveId","size"}, ...] as printed by niva_drive.py upload
#   chapters_json:   [{"start_ms","end_ms","title"}] from ffprobe (UPDATE 6g)
#   hdr_format:      hdr10 | hdr10+ | dolby_vision | "" (UPDATE 6o)
#   runtime_minutes: from ffprobe (UPDATE 6q — director's cut detection)
#   season/episode:  parsed from the release name (UPDATE 3b, Option A)
#   tracks_json:     UPDATE 13 — per-track exports: [{kind,index,ordinal,codec,
#                    language,title,file,size,web}] from extract_tracks.py. Every
#                    track file is already in files_json with its Drive id.
#
# Requires env: NIVA_WORKER_URL, NIVA_INTERNAL_SECRET
set -euo pipefail

J="$1"; T="$2"; N="$3"; Y="$4"; R="$5"; F="$6"; S="$7"; HS="$8"; FILES="${9:-[]}"
CHAPTERS="${10:-[]}"; HDR="${11:-}"; RUNTIME="${12:-0}"; SEASON="${13:-}"; EPISODE="${14:-}"; TRACKS="${15:-[]}"
if [ "$HS" = "true" ]; then HSJSON=true; else HSJSON=false; fi
[ -n "$TRACKS" ] || TRACKS="[]"

# Release row (runtimeMinutes feeds the multi-cut chooser; UPDATE 13 adds the
# per-track exports so clients can list/stream individual tracks).
RELEASE=$(jq -n --arg r "$R" --arg f "$F" --argjson s "${S:-0}" --argjson hs "$HSJSON" --argjson rt "${RUNTIME:-0}" \
  --argjson tracks "$TRACKS" \
  '{releaseName:$r, source:"knaben", sizeBytes:$s, seeders:0, magnet:"", infohash:"", score:0, reasons:[], file:$f, hasSubtitle:$hs, runtimeMinutes:$rt, tracks:$tracks}')

# Title block: base fields + optional runner-reported metadata.
TITLE=$(jq -n --arg n "$N" --argjson y "${Y:-0}" --argjson rel "$RELEASE" \
  '{name:$n, year:$y, kind:"movie", releases:[$rel]}')
if [ "$CHAPTERS" != "[]" ] && [ -n "$CHAPTERS" ]; then
  TITLE=$(printf '%s' "$TITLE" | jq --argjson chapters "$CHAPTERS" '. + {chapters:$chapters}')
fi
if [ -n "$HDR" ]; then
  TITLE=$(printf '%s' "$TITLE" | jq --arg hdr "$HDR" '. + {hdrFormat:$hdr}')
fi
if [ "${RUNTIME:-0}" != "0" ] && [ -n "$RUNTIME" ]; then
  TITLE=$(printf '%s' "$TITLE" | jq --argjson rt "$RUNTIME" '. + {runtimeMinutes:$rt}')
fi
if [ -n "$SEASON" ] && [ "$SEASON" != "null" ]; then
  TITLE=$(printf '%s' "$TITLE" | jq --argjson se "$SEASON" '. + {parsedSeason:$se, season_episode_source:"release_name"}')
fi
if [ -n "$EPISODE" ] && [ "$EPISODE" != "null" ]; then
  TITLE=$(printf '%s' "$TITLE" | jq --argjson ep "$EPISODE" '. + {parsedEpisode:$ep, season_episode_source:"release_name"}')
fi

BODY=$(jq -n --arg j "$J" --arg t "$T" --argjson files "$FILES" --argjson title "$TITLE" \
  '{jobId:$j, status:(if env.PARTIAL == "1" then "running" else "done" end), stage:"finalize", progress:1, detail:"library updated",
    titleId:$t, files:$files, title:$title}')

SIG=$(printf '%s' "$BODY" \
  | openssl dgst -sha256 -hmac "$NIVA_INTERNAL_SECRET" -binary \
  | openssl base64 -A | tr '+/' '-_' | tr -d '=')

curl -fsS --retry 3 -X POST "$NIVA_WORKER_URL/internal/job-update" \
  -H "content-type: application/json" \
  -H "x-niva-signature: $SIG" \
  -d "$BODY"
echo ""
echo "finalized job $J -> title $T file $F"
