#!/usr/bin/env python3
"""Niva subtitle pipeline: Groq Whisper ASR + agentic line-by-line translation.

Non-negotiable rule: the LLM NEVER sees timestamps. The pipeline strips SRT
cues to numbered plain-text lines, translates them in batches, then re-attaches
the original timings.

Usage:
  python3 subtitle_pipeline.py --media <file> --out <out.srt> \
      --groq-key $GROQ_API_KEY [--target English]

Stdout reports simple progress lines ("subtitle: ...") for the Actions log.
"""
import argparse
import json
import hmac
import hashlib
import base64
import os
import re
import subprocess
import sys
import time
import urllib.request

_opener = urllib.request.build_opener()
_opener.addheaders = [("User-Agent", "niva-runner/1.0")]
urllib.request.install_opener(_opener)

GROQ_BASE = "https://api.groq.com/openai/v1"
WHISPER_MODEL = "whisper-large-v3"
TRANSLATE_MODEL = "llama-3.3-70b-versatile"
CHUNK_SECONDS = 600  # 10-minute wav chunks (keeps each request well under limits)
BATCH = 40
SRT_BLOCK = re.compile(
    r"(\d+)\s*\n(\d{2}:\d{2}:\d{2}[,.]\d{3} --> \d{2}:\d{2}:\d{2}[,.]\d{3})\n(.*?)(?=\n\s*\n|\Z)",
    re.S,
)
# UPDATE 13 — which audio track gets transcribed: match EN/English in the
# track title, else the first audio stream. ONE track only.
ENGLISH_RE = re.compile(r"(^|[^a-z])(en|english)([^a-z]|$)", re.I)


def say(msg: str) -> None:
    print(f"subtitle: {msg}", flush=True)


def ts_to_ms(ts: str) -> int:
    ts = ts.replace(",", ".")
    hh, mm, ss = ts.split(":")
    return int((int(hh) * 3600 + int(mm) * 60 + float(ss)) * 1000)


def ms_to_ts(ms: int) -> str:
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms2 = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms2:03d}"


def parse_srt(srt: str):
    # Normalize CRLF/CR line endings first — Groq SRT output sometimes uses \r\n.
    normalized = srt.replace("\r\n", "\n").replace("\r", "\n")
    cues = []
    for _idx, timing, text in SRT_BLOCK.findall(normalized):
        a, b = timing.split("-->")
        cues.append((ts_to_ms(a), ts_to_ms(b), text.strip()))
    return cues


AI = {}


def load_ai(value: str) -> str:
    """Settings arrive as cfg:<base64 json>; a plain value is a Groq key."""
    global CHUNK_SECONDS
    if not value.startswith("cfg:"):
        return value
    AI.update(json.loads(base64.b64decode(value[4:])))
    if AI.get("asr") == "cloudflare":
        CHUNK_SECONDS = 120  # small uploads for the Worker
    return AI.get("groq") or os.environ.get("GROQ_API_KEY", "")


def route(req):
    asr = req.full_url.endswith("/audio/transcriptions")
    kind = AI.get("asr" if asr else "llm", "groq")
    if kind == "cloudflare":
        sig = hmac.new(os.environ["NIVA_INTERNAL_SECRET"].encode(),
                       hashlib.sha256(req.data).hexdigest().encode(), hashlib.sha256).digest()
        return urllib.request.Request(os.environ["NIVA_WORKER_URL"] + "/internal/ai", data=req.data, headers={
            "Content-Type": req.get_header("Content-type"), "User-Agent": "niva-runner",
            "x-niva-signature": base64.urlsafe_b64encode(sig).decode().rstrip("=")})
    if kind == "openai" and not asr:
        body = dict(json.loads(req.data), model=AI["model"])
        return urllib.request.Request(AI["host"] + "/chat/completions", data=json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "Authorization": "Bearer " + AI.get("key", "")})
    return req


def http(req: urllib.request.Request, timeout: int, retries: int = 3):
    req = route(req)
    last = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"request failed after {retries} attempts: {last}")


def english_track_score(title: str, language: str) -> int:
    """UPDATE 13 (pure): title evidence (EN/English in the track title) is
    worth 3, an en language tag is worth 2; higher wins, the earliest
    stream breaks ties (done by the caller)."""
    score = 0
    if title and ENGLISH_RE.search(title):
        score += 3
    if language and (language.lower() == "en" or language.lower().startswith("en-")):
        score += 2
    return score


def pick_audio_stream(media: str, forced: int | None = None) -> int:
    """UPDATE 13: choose the audio stream to transcribe — the one whose
    title/language says EN or English, else the first audio stream.
    `forced` is a 0-based audio-stream ordinal (—audio-map) that overrides
    the heuristic. Returns -1 when there is no audio at all."""
    p = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-select_streams", "a",
         "-show_entries", "stream=index:stream_tags=language,title", media],
        capture_output=True, text=True, check=False,
    )
    try:
        streams = json.loads(p.stdout).get("streams", [])
    except (ValueError, AttributeError):
        return -1
    if not streams:
        return -1
    if forced is not None and 0 <= forced < len(streams):
        return forced
    best, best_score = 0, 0
    for i, s in enumerate(streams):
        tags = s.get("tags") or {}
        sc = english_track_score(str(tags.get("title", "")), str(tags.get("language", "")))
        if sc > best_score:
            best, best_score = i, sc
    say(f"transcribing audio stream a:{best} (EN/English by title, else the first)")
    return best


def extract_audio(media: str, workdir: str, audio_map: int = -1) -> str:
    """Split audio into 10-min mono wav chunks, return the chunk directory.
    UPDATE 13: `audio_map` selects WHICH audio stream (0-based ordinal) —
    the EN/English track when the file carries several."""
    chunk_dir = os.path.join(workdir, "wav")
    os.makedirs(chunk_dir, exist_ok=True)
    say(f"extracting audio (ffmpeg, 10-minute chunks, stream copy -> wav)")
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    cmd += ["-i", media]
    if audio_map >= 0:  # an output option: must come after -i
        cmd += ["-map", f"0:a:{audio_map}"]
    cmd += [
            "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
            "-f", "segment", "-segment_time", str(CHUNK_SECONDS),
            os.path.join(chunk_dir, "seg%03d.wav")]
    subprocess.run(cmd, check=True)
    return chunk_dir


def transcribe_chunk(api_key: str, wav_path: str) -> str:
    boundary = "niva" + os.urandom(12).hex()
    with open(wav_path, "rb") as f:
        audio = f.read()

    def field(name: str, value: str) -> bytes:
        return (f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'
                f"\r\n\r\n{value}\r\n").encode()

    body = b"".join([
        field("model", WHISPER_MODEL),
        field("response_format", "srt"),
        (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
         f'filename="audio.wav"\r\nContent-Type: audio/wav\r\n\r\n').encode()
        + audio + b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ])

    req = urllib.request.Request(
        f"{GROQ_BASE}/audio/transcriptions",
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Authorization": f"Bearer {api_key}",
        },
    )
    return http(req, timeout=900).decode()


def transcribe_all(api_key: str, chunk_dir: str):
    chunks = sorted(p for p in os.listdir(chunk_dir) if p.endswith(".wav"))
    merged = []
    for i, name in enumerate(chunks):
        offset_ms = i * CHUNK_SECONDS * 1000
        say(f"transcribing chunk {i + 1}/{len(chunks)}")
        srt = transcribe_chunk(api_key, os.path.join(chunk_dir, name))
        for start, end, text in parse_srt(srt):
            merged.append((start + offset_ms, end + offset_ms, text))
    return merged


def translate(api_key: str, cues, target: str):
    texts = [c[2] for c in cues]
    translated = [None] * len(texts)
    total = (len(texts) + BATCH - 1) // BATCH
    for start in range(0, len(texts), BATCH):
        batch_no = start // BATCH + 1
        say(f"translating batch {batch_no}/{total} (LLM sees text only, never timestamps)")
        numbered = "\n".join(f"{start + k + 1}. {v}" for k, v in enumerate(texts[start:start + BATCH]))
        payload = {
            "model": TRANSLATE_MODEL,
            "temperature": 0.2,
            "messages": [
                {"role": "system",
                 "content": (f"You translate subtitle lines into {target}. Input is numbered lines. "
                             "Output ONLY the translations with the same numbering, one line each, "
                             "no quotes, no explanations.")},
                {"role": "user", "content": numbered},
            ],
        }
        req = urllib.request.Request(
            f"{GROQ_BASE}/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        )
        try:
            data = json.loads(http(req, timeout=180).decode())
            content = data["choices"][0]["message"]["content"]
            for line in content.splitlines():
                m = re.match(r"\s*(\d+)[.)]\s*(.*)", line)
                if m:
                    idx = int(m[1])
                    if 1 <= idx <= len(texts) and m[2].strip():
                        translated[idx - 1] = m[2].strip()
        except Exception as exc:  # noqa: BLE001
            say(f"translate batch {batch_no} failed, keeping originals: {exc}")
    # fall back to the original line wherever translation is missing
    return [translated[i] if translated[i] else texts[i] for i in range(len(texts))]


def write_srt(path: str, cues, texts) -> None:
    blocks = []
    for i, ((start, end, _orig), text) in enumerate(zip(cues, texts), start=1):
        blocks.append(f"{i}\n{ms_to_ts(start)} --> {ms_to_ts(end)}\n{text}\n")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(blocks))


def write_orig_srt(path: str, cues) -> None:
    """Original-language SRT (ASR output before translation) — powers dual
    subtitles (UPDATE 12a). Same timings as the translated file."""
    blocks = []
    for i, (start, end, text) in enumerate(cues, start=1):
        blocks.append(f"{i}\n{ms_to_ts(start)} --> {ms_to_ts(end)}\n{text}\n")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(blocks))


def chunk_transcript_rows(cues, chunk_seconds: int = CHUNK_SECONDS):
    """One {time_ms, text} row per ASR chunk (~10 min) for transcript search
    (UPDATE 10). Pure function so it stays unit-testable."""
    rows = []
    current = None
    for start, _end, text in cues:
        bucket = (start // (chunk_seconds * 1000)) * chunk_seconds * 1000
        if current is None or current["time_ms"] != bucket:
            if current is not None:
                rows.append(current)
            current = {"time_ms": bucket, "text": text}
        else:
            current["text"] += " " + text
    if current is not None:
        rows.append(current)
    return rows


def write_transcript_jsonl(path: str, cues) -> None:
    import json as _json
    with open(path, "w", encoding="utf-8") as f:
        for row in chunk_transcript_rows(cues):
            f.write(_json.dumps(row) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--media", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--groq-key", required=True)
    ap.add_argument("--target", default="English")
    ap.add_argument("--audio-map", type=int, default=None,
                    help="0-based audio stream to transcribe (UPDATE 13). Default: the EN/English track by title, else the first audio stream.")
    ap.add_argument("--orig-out", default=None,
                    help="also write the original-language SRT to this path (dual subtitles)")
    ap.add_argument("--transcript-out", default=None,
                    help="also write {time_ms, text} JSONL per ASR chunk (transcript search)")
    args = ap.parse_args()
    args.groq_key = load_ai(args.groq_key)
    args.target = AI.get("target") or args.target

    workdir = os.path.dirname(os.path.abspath(args.out))
    os.makedirs(workdir, exist_ok=True)

    audio_map = pick_audio_stream(args.media, args.audio_map)
    # -1: ffprobe found no audio stream list (or the file is unreadable) —
    # run without -map and let ffmpeg pick its default audio stream.
    chunk_dir = extract_audio(args.media, workdir, audio_map)
    cues = transcribe_all(args.groq_key, chunk_dir)
    say(f"{len(cues)} cues transcribed")

    if args.orig_out:
        write_orig_srt(args.orig_out, cues)
        say(f"wrote original SRT {args.orig_out}")
    if args.transcript_out:
        write_transcript_jsonl(args.transcript_out, cues)
        say(f"wrote transcript {args.transcript_out}")

    texts = translate(args.groq_key, cues, args.target)
    write_srt(args.out, cues, texts)
    say(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
