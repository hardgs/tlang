#!/usr/bin/env python3
"""Extract EVERY track of a movie with stream copy — no transcoding (UPDATE 13).

The acquire runner runs this on the ORIGINAL container (before any
MKV->MP4 remux, which would drop non-MP4-compatible tracks). For every
stream it remuxes that single stream into its own file with `-c copy`:

  video      -> <stem>.vNN.<codec>.mkv   (video-only Matroska)
  audio      -> <stem>.aNN.<lang>.<codec>.<ext>
                ext: aac->m4a, mp3->mp3, flac->flac, opus->opus,
                     vorbis->ogg (browser-playable), else mka (native apps)
  subtitle   -> <stem>.sNN.<lang>.<srt|vtt|ass>
                subrip/srt, webvtt, ass/ssa copy straight through;
                mov_text -> srt (a TEXT re-wrap, never an A/V transcode).
                PGS/DVB image subs can't live outside Matroska — recorded
                with file=null ("burned-in / native container only").

It also picks THE transcription audio track (exactly one):
  first audio stream whose title/language says EN or English, else the
  FIRST audio stream. -> manifest["transcribeAudio"]

Output:
  --manifest out.json
    {"media": "Movie.mp4", "transcribeAudio": "Movie.a01.en.aac.m4a",
     "tracks": [{kind,index,ordinal,codec,language,title,file,mime,size,web}]}
  Each track's file path is relative to --out-dir.

Stdout prints "track: ..." progress lines for the Actions log.
"""
import argparse
import json
import os
import re
import subprocess
import sys

# (extension, mime, browser-playable) per audio codec — everything else
# lands in .mka, which native players (ExoPlayer, mpv, VLC) handle fine.
AUDIO_CONTAINERS = {
    "aac": ("m4a", "audio/mp4", True),
    "mp3": ("mp3", "audio/mpeg", True),
    "flac": ("flac", "audio/flac", True),
    "opus": ("opus", "audio/opus", True),
    "vorbis": ("ogg", "audio/ogg", True),
}
FALLBACK_AUDIO = ("mka", "audio/x-matroska", False)

# subtitle codec -> (ext, ffmpeg -c:s argument). mov_text needs the srt
# text codec — a parse-and-rewrite of plain text, not a transcode.
SUBTITLE_OUT = {
    "subrip": ("srt", "copy"),
    "srt": ("srt", "copy"),
    "webvtt": ("vtt", "copy"),
    "ass": ("ass", "copy"),
    "ssa": ("ass", "copy"),
    "mov_text": ("srt", "srt"),
}
# image-based subs: no home outside Matroska — skipped, kept in the manifest.
SKIP_SUBTITLE = {"hdmv_pgs_subtitle", "pgs_subtitle", "pgssub", "dvb_subtitle", "dvbsub", "dvb_teletext", "eia_608"}

VIDEO_MIME = {"mkv": "video/x-matroska"}

ENGLISH_RE = re.compile(r"(^|[^a-z])(en|english)([^a-z]|$)", re.I)


def say(msg: str) -> None:
    print(f"track: {msg}", flush=True)


def run(cmd: list) -> str:
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed: {p.stderr.strip()[:400]}")
    return p.stdout


def probe_streams(media: str) -> list:
    out = run(["ffprobe", "-v", "quiet", "-print_format", "json",
               "-show_streams", "-show_entries",
               "stream=index,codec_type,codec_name:stream_tags=language,title",
               media])
    return json.loads(out).get("streams", [])


def english_score(title: str, language: str) -> int:
    """Pure: how English-y is this track? Used by tests too."""
    score = 0
    if title and ENGLISH_RE.search(title):
        score += 3
    if language and (language.lower() == "en" or language.lower().startswith("en-")):
        score += 2
    return score


def pick_transcribe_audio(streams: list) -> int:
    """UPDATE 13 rule: the audio track whose title says EN/English wins;
    without a match, the FIRST audio track. One track, always."""
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    if not audio:
        return -1
    best, best_score = audio[0], 0
    for s in audio:
        tags = s.get("tags") or {}
        sc = english_score(str(tags.get("title", "")), str(tags.get("language", "")))
        if sc > best_score:
            best, best_score = s, sc
    return best.get("index", -1)


def sanitize_component(s: str) -> str:
    s = re.sub(r"[\\/:*?\"<>|]+", "_", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s or "und"


def track_output_name(stem: str, ordinal: int, s: dict, ext: str) -> str:
    """<stem>.<v|a|s><NN>.<lang>.<codec?>.<ext> — e.g. Movie.a01.jpn.ac3.mka.
    'und' language segments are dropped; subtitle codec is redundant (the
    extension already says it) and omitted."""
    tags = s.get("tags") or {}
    lang = sanitize_component(str(tags.get("language", "") or "und"))
    kind = s.get("codec_type")
    prefix = {"video": "v", "audio": "a", "subtitle": "s"}.get(kind, "x")
    codec = str(s.get("codec_name", ""))
    parts = [stem, f"{prefix}{ordinal:02d}"]
    if lang != "und":
        parts.append(lang)
    if kind in ("video", "audio") and codec and codec != "unknown":
        parts.append(codec)
    parts.append(ext)
    return ".".join(p for p in parts if p)


def extract(media: str, stream_index: int, codec_arg: str, dest: str) -> None:
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", media,
           "-map", f"0:{stream_index}",
           "-map_metadata", "0", "-map_chapters", "0",
           "-c", "copy", "-c:s", codec_arg,
           dest]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg {dest}: {p.stderr.strip()[:300]}")


def extract_all(media: str, out_dir: str, stem: str) -> dict:
    streams = probe_streams(media)
    os.makedirs(out_dir, exist_ok=True)
    tracks, ordinals = [], {"video": 0, "audio": 0, "subtitle": 0}
    transcribe_idx = pick_transcribe_audio(streams)
    transcribe_file = None

    for s in streams:
        kind = s.get("codec_type")
        if kind not in ("video", "audio", "subtitle"):
            continue
        codec = str(s.get("codec_name", "unknown"))
        tags = s.get("tags") or {}
        index = int(s.get("index", -1))
        ordinal = ordinals.get(kind, 0)
        ordinals[kind] = ordinal + 1

        if kind == "video":
            ext, codec_arg, mime, web = "mkv", "copy", VIDEO_MIME["mkv"], False
        elif kind == "audio":
            ext, mime, web = AUDIO_CONTAINERS.get(codec, FALLBACK_AUDIO)
            codec_arg = "copy"
        else:
            if codec in SKIP_SUBTITLE:
                tracks.append({"kind": kind, "index": index, "ordinal": ordinal, "codec": codec,
                              "language": str(tags.get("language", "")), "title": str(tags.get("title", "")),
                              "file": None, "mime": "", "size": 0, "web": False,
                              "note": "image-based subtitles — native container only"})
                say(f"skipped s{ordinal:02d} ({codec}) — image-based, stays in the main file")
                continue
            ext, codec_arg = SUBTITLE_OUT.get(codec, ("srt", "srt"))
            mime = {"srt": "application/x-subrip", "vtt": "text/vtt", "ass": "text/x-ssa"}[ext]
            web = ext in ("srt", "vtt")

        name = track_output_name(stem, ordinal, s, ext)
        path = os.path.join(out_dir, name)
        try:
            extract(media, index, codec_arg, path)
        except RuntimeError as e:
            say(f"extract failed for {name}: {e}")
            tracks.append({"kind": kind, "index": index, "ordinal": ordinal, "codec": codec,
                          "language": str(tags.get("language", "")), "title": str(tags.get("title", "")),
                          "file": None, "mime": "", "size": 0, "web": False, "note": str(e)})
            continue

        size = os.path.getsize(path)
        tracks.append({"kind": kind, "index": index, "ordinal": ordinal, "codec": codec,
                       "language": str(tags.get("language", "")), "title": str(tags.get("title", "")),
                       "file": name, "mime": mime, "size": size, "web": web})
        say(f"extracted {name} ({kind}, {codec}, {size} bytes, stream copy)")

        if index == transcribe_idx:
            transcribe_file = name

    return {
        "media": os.path.basename(media),
        "transcribeAudio": transcribe_file,
        "transcribeAudioStream": transcribe_idx,
        "tracks": tracks,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--media", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--stem", default=None, help="override the file stem for track names")
    args = ap.parse_args()

    media = args.media
    if not os.path.isfile(media):
        raise SystemExit(f"no media file: {media}")
    stem = args.stem or os.path.splitext(os.path.basename(media))[0]
    stem = re.sub(r"[\\/:*?\"<>|]+", "_", stem)

    manifest = extract_all(media, args.out_dir, stem)
    with open(args.manifest, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    counts = {}
    for t in manifest["tracks"]:
        counts[t["kind"]] = counts.get(t["kind"], 0) + 1
    say(f"manifest: {counts} — transcribe audio: {manifest['transcribeAudio']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
