#!/usr/bin/env python3
"""Print the job matrix: one entry per video file of a season torrent.

Optimized (v55): prefer the public itorrents.org metainfo mirror (a plain
HTTPS GET, ~1 s) over aria2's metadata round-trip (DHT/tracker, 10-60 s).
Falls back to aria2 metadata-only acquisition when the mirror has no copy.
A single-file (movie) payload with fileIndex>0 needs no metadata at all.
"""
import glob, json, os, re, subprocess, sys, urllib.request

p = json.loads(os.environ["P"])
eps = []

# Fast path: the user already pinned one file inside a pack.
if p.get("fileIndex"):
    idx = int(p["fileIndex"])
    name = p.get("fileName") or ""
    show = p.get("titleName") or p.get("releaseName") or ""
    stem = os.path.splitext(name)[0] if name else ""
    release = f"{show} - {stem}" if (stem and re.match(r"(?i)\s*(\d|s\d|e\d|ep|episode)", stem)) else (stem or "")
    print(json.dumps([{"index": idx, "name": name, "release": release}]))
    sys.exit(0)

# Fast path: Worker already shipped a precomputed episode list.
if isinstance(p.get("episodes"), list) and p["episodes"]:
    print(json.dumps(p["episodes"][:200]))
    sys.exit(0)

magnet = p.get("magnet") or ""
infohash = ""
m = re.search(r"btih:([0-9a-fA-F]{40})", magnet)
if m:
    infohash = m.group(1).lower()

VIDEO_EXT = {".mkv", ".mp4", ".m4v", ".webm", ".avi", ".mov", ".ts", ".m2ts"}
MIN_BYTES = 5 * 1024 * 1024


def is_video(name):
    low = name.lower()
    if not any(low.endswith(e) for e in VIDEO_EXT):
        return False
    if re.search(r"(^|[._\s/-])(sample|proof)([._\s-]|$)", low):
        return False
    return True


def from_torrent_bytes(data):
    # Minimal bencode parser: enough for `info` + `files`.
    def bdecode(buf, i=0):
        c = buf[i:i + 1]
        if c == b"i":
            j = buf.index(b"e", i)
            return int(buf[i + 1:j]), j + 1
        if c == b"l":
            out, j = [], i + 1
            while buf[j:j + 1] != b"e":
                v, j = bdecode(buf, j)
                out.append(v)
            return out, j + 1
        if c == b"d":
            out, j = {}, i + 1
            while buf[j:j + 1] != b"e":
                k, j = bdecode(buf, j)
                v, j = bdecode(buf, j)
                out[k.decode("latin1")] = v
            return out, j + 1
        colon = buf.index(b":", i)
        n = int(buf[i:colon])
        return buf[colon + 1:colon + 1 + n], colon + 1 + n

    try:
        doc, _ = bdecode(data)
    except Exception:
        return None
    info = doc.get("info") if isinstance(doc, dict) else None
    if not isinstance(info, dict):
        return None
    name = (info.get("name.utf-8") or info.get("name") or b"")
    if isinstance(name, (bytes, bytearray)):
        name = name.decode("utf-8", "replace")
    entries = info.get("files")
    out = []
    if isinstance(entries, list):
        for idx, e in enumerate(entries, start=1):
            if not isinstance(e, dict):
                continue
            length = int(e.get("length") or 0)
            path_parts = e.get("path.utf-8") or e.get("path") or []
            if isinstance(path_parts, (bytes, bytearray)):
                path_parts = [path_parts]
            segs = []
            for part in path_parts:
                if isinstance(part, (bytes, bytearray)):
                    segs.append(part.decode("utf-8", "replace"))
                else:
                    segs.append(str(part))
            path = "/".join(segs)
            base = os.path.basename(path)
            if length >= MIN_BYTES and is_video(base):
                out.append({"index": idx, "name": base, "_path": path})
    else:
        length = int(info.get("length") or 0)
        if length >= MIN_BYTES and is_video(name):
            out.append({"index": 1, "name": name, "_path": name})
    return out


# Try the public metainfo mirror first (fast, no DHT).
if infohash:
    try:
        req = urllib.request.Request(
            f"https://itorrents.org/torrent/{infohash}.torrent",
            headers={"User-Agent": "niva-runner/1.0", "Accept": "application/x-bittorrent"},
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            data = r.read(5 * 1024 * 1024)
        files = from_torrent_bytes(data)
        if files is not None:
            show = p.get("titleName") or p.get("releaseName") or ""
            for e in files:
                stem = os.path.splitext(e["name"])[0]
                e["release"] = f"{show} - {stem}" if re.match(r"(?i)\s*(\d|s\d|e\d|ep|episode)", stem) else stem
                del e["_path"]
            if len(files) >= 2:
                print(json.dumps(files[:200]))
                sys.exit(0)
            if len(files) == 1:
                print(json.dumps(files))
                sys.exit(0)
            # zero video files → fall through to aria2
    except Exception:
        pass

# Fallback: aria2 metadata-only (original behavior), with a shorter ceiling.
if (p.get("source") or "torrent") == "torrent" and not p.get("fileIndex"):
    subprocess.run(["aria2c", "--dir=meta", "--bt-metadata-only=true", "--bt-save-metadata=true",
                    "--follow-torrent=false", "--bt-stop-timeout=120", "--stop=300",
                    "--disable-ipv6=true", "--bt-enable-lpd=true",
                    "--connect-timeout=15", "--max-tries=3", "--retry-wait=5",
                    magnet], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for t in glob.glob("meta/*.torrent"):
        out = subprocess.run(["aria2c", "--show-files", t], capture_output=True, text=True).stdout
        for idx, path in re.findall(r"^\s*(\d+)\|(.+)$", out, re.M):
            name = os.path.basename(path.strip())
            if re.search(r"\.(mkv|mp4|m4v|webm)$", name, re.I) and not re.search(r"sample|trailer", name, re.I):
                eps.append({"index": int(idx), "name": name})
show = p.get("titleName") or p.get("releaseName") or ""
for e in eps:
    stem = os.path.splitext(e["name"])[0]
    e["release"] = f"{show} - {stem}" if re.match(r"(?i)\s*(\d|s\d|e\d|ep|episode)", stem) else stem
if len(eps) < 2 and not eps:
    eps = [{"index": 0, "name": "", "release": ""}]
if len(eps) < 2:
    eps = [{"index": 0, "name": "", "release": ""}]
print(json.dumps(eps[:200]))
