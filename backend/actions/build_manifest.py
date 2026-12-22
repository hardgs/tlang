#!/usr/bin/env python3
"""Join the upload receipts with tracks.json (UPDATE 13).

Inputs
  --manifest   tracks.json written by extract_tracks.py
  --uploads    uploads.jsonl — one {"name","driveId","size"} line per file
               as printed by niva_drive.py upload
Outputs
  --drive-manifest  manifest.json — uploaded into the per-title Drive
                     folder: full track list + driveId + every file receipt.
  --release-tracks  tracks.json — slim array for the release row
                     (finalize.sh -> worker -> GetTitle -> the clients):
                     [{kind,index,ordinal,codec,language,title,file,size,web}]

Pure stdlib, pure functions — unit-testable without Drive.
"""
import argparse
import json
import sys

SLIM_FIELDS = ("kind", "index", "ordinal", "codec", "language", "title", "file", "size", "web", "note")


def read_jsonl(path: str) -> list:
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
    except FileNotFoundError:
        pass
    return rows


def build(manifest: dict, uploads: list) -> tuple:
    by_name = {u.get("name"): u for u in uploads if isinstance(u, dict)}

    drive_tracks = []
    release_tracks = []
    for t in manifest.get("tracks", []):
        if not t.get("file"):
            release_tracks.append({k: t.get(k) for k in SLIM_FIELDS if k in t})
            drive_tracks.append(t)
            continue
        up = by_name.get(t["file"], {})
        merged = dict(t)
        merged["driveId"] = up.get("driveId", "")
        merged["size"] = up.get("size", t.get("size", 0))
        drive_tracks.append(merged)
        release_tracks.append({k: merged.get(k) for k in SLIM_FIELDS if k in merged})

    drive_manifest = {
        "media": manifest.get("media"),
        "transcribeAudio": manifest.get("transcribeAudio"),
        "tracks": drive_tracks,
        "files": uploads,
    }
    return drive_manifest, release_tracks


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--uploads", required=True)
    ap.add_argument("--drive-manifest", required=True)
    ap.add_argument("--release-tracks", required=True)
    args = ap.parse_args()

    with open(args.manifest, encoding="utf-8") as f:
        manifest = json.load(f)
    uploads = read_jsonl(args.uploads)

    drive_manifest, release_tracks = build(manifest, uploads)
    with open(args.drive_manifest, "w", encoding="utf-8") as f:
        json.dump(drive_manifest, f, ensure_ascii=False, indent=2)
    with open(args.release_tracks, "w", encoding="utf-8") as f:
        json.dump(release_tracks, f, ensure_ascii=False, indent=2)

    print(f"manifest: {len(drive_manifest['tracks'])} tracks, {len(uploads)} uploaded receipts", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
