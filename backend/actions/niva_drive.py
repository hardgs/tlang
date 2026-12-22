#!/usr/bin/env python3
"""Google Drive transfer helper for the Niva GitHub Actions runners (stdlib only).

Runners hold NO Google credentials. They ask the Worker for a ~1 h Drive access
token (POST /internal/drive-session, HMAC-signed with INTERNAL_HMAC_SECRET) and
talk to the Drive API directly.

  upload   --file PATH [--name NAME] [--folder NAME]
           resumable chunked upload into the "Niva Media" folder (replaces a file
           with the same name); prints one JSON line {"name","driveId","size"}.
           UPDATE 13: --folder also creates/reuses a per-title subfolder and
           uploads there ("Niva Media/<Movie (2020) · Release>/").
  download --title-id ID --out DIR [--ext mp4,mkv,m4v,webm]
           downloads a title's media files that were previously uploaded.

Env: NIVA_WORKER_URL, NIVA_INTERNAL_SECRET
"""
import argparse
import base64
import hashlib
import hmac
import json
import mimetypes
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

_opener = urllib.request.build_opener()
_opener.addheaders = [("User-Agent", "niva-runner/1.0")]
urllib.request.install_opener(_opener)

CHUNK = 64 * 1024 * 1024  # must be a multiple of 256 KiB
TOKEN_MAX_AGE = 40 * 60   # refresh the session well before the 1 h expiry
DRIVE = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"


# ---------------------------------------------------------------- pure helpers

def sign(secret: str, body: str) -> str:
    """base64url(HMAC-SHA256(secret, body)) — identical to finalize.sh / the Worker."""
    mac = hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode().rstrip("=")


def chunk_ranges(total: int, chunk: int = CHUNK):
    """Yield (start, end_inclusive) byte ranges covering `total` bytes."""
    start = 0
    while start < total:
        end = min(start + chunk, total) - 1
        yield start, end
        start = end + 1


def q_escape(name: str) -> str:
    return name.replace("\\", "\\\\").replace("'", "\\'")


# ---------------------------------------------------------------- session

class Session:
    def __init__(self, worker_url: str, secret: str, title_id: str = ""):
        self.worker_url = worker_url.rstrip("/")
        self.secret = secret
        self.title_id = title_id
        self._at = 0.0
        self.token = ""
        self.folder_id = ""
        self.files = []

    def refresh(self):
        body = json.dumps({"ts": int(time.time()), **({"titleId": self.title_id} if self.title_id else {"jobId": json.loads(os.environ.get("P") or "{}").get("jobId", "")})})
        req = urllib.request.Request(
            f"{self.worker_url}/internal/drive-session",
            data=body.encode(),
            headers={"content-type": "application/json", "x-niva-signature": sign(self.secret, body)},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.load(r)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            raise SystemExit(f"drive-session failed: HTTP {e.code} {detail}")
        self.token, self.folder_id, self.files = data["accessToken"], data["folderId"], data.get("files", [])
        self._at = time.time()

    def auth(self) -> dict:
        if not self.token or time.time() - self._at > TOKEN_MAX_AGE:
            self.refresh()
        return {"authorization": f"Bearer {self.token}"}


def _open(req, retries=6, sess=None):
    """urlopen with exponential backoff on 5xx / 429 / network errors."""
    for attempt in range(retries):
        try:
            return urllib.request.urlopen(req, timeout=300)
        except urllib.error.HTTPError as e:
            if e.code == 308:
                return e  # resumable-upload "keep going"
            if e.code == 401 and sess and attempt < retries - 1:
                sess.refresh()  # Apps Script tokens can expire early
                req.add_header("Authorization", sess.auth()["authorization"])
                continue
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(min(2 ** attempt, 30))
                continue
            if e.code != 403:
                body = e.read().decode("utf-8", "replace")[:600]
                print(f"Drive HTTP {e.code} on {req.get_method()} {req.full_url.split('?')[0]}: {body}", file=sys.stderr, flush=True)
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == retries - 1:
                raise
            time.sleep(min(2 ** attempt, 30))


# ---------------------------------------------------------------- upload

def find_existing(sess: Session, name: str, parent_id: str):
    q = f"name = '{q_escape(name)}' and '{parent_id}' in parents and trashed = false"
    url = f"{DRIVE}/files?" + urllib.parse.urlencode({"q": q, "fields": "files(id)", "pageSize": 1,
                                                "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"})
    with _open(urllib.request.Request(url, headers=sess.auth()), sess=sess) as r:
        files = json.load(r).get("files", [])
    return files[0]["id"] if files else None


def ensure_subfolder(sess: Session, name: str) -> str:
    """UPDATE 13 — find-or-create a per-title subfolder under the Niva Media
    root, so every track of one movie lives in one Drive folder."""
    sess.auth()  # loads token, folder_id and files; must happen before they are read
    hit = find_existing(sess, name, sess.folder_id)
    if hit:
        return hit
    meta = {
        "name": name,
        "mimeType": "application/vnd.google-apps.folder",
        "parents": [sess.folder_id],
    }
    req = urllib.request.Request(
        f"{DRIVE}/files?fields=id",
        data=json.dumps(meta).encode(),
        method="POST",
        headers={**sess.auth(), "content-type": "application/json; charset=UTF-8"},
    )
    with _open(req, sess=sess) as r:
        return json.load(r)["id"]


def upload(sess: Session, path: str, name: str, folder: str = "") -> dict:
    sess.auth()  # loads token, folder_id and files; must happen before they are read
    total = os.path.getsize(path)
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    if name.lower().endswith(".srt"):
        mime = "application/x-subrip"
    parent_id = ensure_subfolder(sess, folder) if folder else sess.folder_id
    existing = find_existing(sess, name, parent_id)

    if existing:
        url = f"{UPLOAD}/{existing}?uploadType=resumable&supportsAllDrives=true"
        meta, method = {"name": name}, "PATCH"
    else:
        url = f"{UPLOAD}?uploadType=resumable&supportsAllDrives=true"
        meta, method = {"name": name, "parents": [parent_id]}, "POST"

    init = urllib.request.Request(
        url,
        data=json.dumps(meta).encode(),
        method=method,
        headers={
            **sess.auth(),
            "content-type": "application/json; charset=UTF-8",
            "x-upload-content-type": mime,
            "x-upload-content-length": str(total),
        },
    )
    with _open(init, sess=sess) as r:
        session_url = r.headers["Location"]

    if total == 0:  # Drive rejects empty ranges; send an empty body to finish
        req = urllib.request.Request(session_url, data=b"", method="PUT", headers={**sess.auth(), "content-length": "0"})
        with _open(req, sess=sess) as r:
            data = json.load(r)
        return {"name": name, "driveId": data["id"], "size": 0, "folder": folder}

    result = None
    with open(path, "rb") as fh:
        for start, end in chunk_ranges(total):
            fh.seek(start)
            payload = fh.read(end - start + 1)
            req = urllib.request.Request(
                session_url,
                data=payload,
                method="PUT",
                headers={**sess.auth(), "content-range": f"bytes {start}-{end}/{total}", "content-length": str(len(payload))},
            )
            try:
                resp = _open(req, sess=sess)
            except urllib.error.HTTPError as e:
                resp = e  # so the 403 quota branch below can run
            code = getattr(resp, "status", None) or getattr(resp, "code", None)
            if code in (200, 201):
                result = json.load(resp)
            elif code == 403:
                # 750 GB/day upload quota per Google account (DRIVE REALITY):
                # retryable-next-day, never an instant job failure. Exit 75
                # (EX_TEMPFAIL) — the workflow reports the job back as queued
                # and the Worker's nightly cron re-dispatches it tomorrow.
                print("drive upload quota exceeded (403) — retry tomorrow", file=sys.stderr, flush=True)
                sys.exit(75)
            elif code != 308:
                raise SystemExit(f"unexpected Drive response {code}")
            print(f"  uploaded {end + 1}/{total} bytes ({(end + 1) * 100 // total}%)", file=sys.stderr, flush=True)
    if not result:
        raise SystemExit("upload finished without a file id")
    return {"name": name, "driveId": result["id"], "size": total, "folder": folder}


# ---------------------------------------------------------------- download

def download(sess: Session, title_id: str, out_dir: str, exts) -> list:
    sess.auth()  # loads token, folder_id and files; must happen before they are read
    os.makedirs(out_dir, exist_ok=True)
    got = []
    for f in sess.files:
        name = f["name"]
        if os.path.splitext(name)[1].lstrip(".").lower() not in exts:
            continue
        dest = os.path.join(out_dir, os.path.basename(name))
        url = f"{DRIVE}/files/{urllib.parse.quote(f['driveId'])}?alt=media&supportsAllDrives=true"
        with _open(urllib.request.Request(url, headers=sess.auth()), sess=sess) as r, open(dest, "wb") as out:
            while True:
                block = r.read(8 * 1024 * 1024)
                if not block:
                    break
                out.write(block)
        got.append(dest)
        print(f"downloaded {name}", file=sys.stderr, flush=True)
    return got


def check(sess: Session) -> None:
    """Upload and delete a tiny file, so Drive problems show before a long download."""
    with tempfile.NamedTemporaryFile(delete=False) as fh:
        fh.write(b"niva")
    got = upload(sess, fh.name, ".niva-check")
    req = urllib.request.Request(f"{DRIVE}/files/{got['driveId']}", method="DELETE", headers=sess.auth())
    with _open(req, sess=sess):
        pass
    os.unlink(fh.name)
    print("Drive check passed", file=sys.stderr)


# ---------------------------------------------------------------- cli

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    up = sub.add_parser("upload")
    up.add_argument("--file", required=True)
    up.add_argument("--name")
    up.add_argument("--folder", default="", help="per-title subfolder under the Niva Media root (UPDATE 13)")
    dl = sub.add_parser("download")
    dl.add_argument("--title-id", required=True)
    dl.add_argument("--out", required=True)
    dl.add_argument("--ext", default="mp4,mkv,m4v,webm")
    args = ap.parse_args(argv)

    worker, secret = os.environ.get("NIVA_WORKER_URL", ""), os.environ.get("NIVA_INTERNAL_SECRET", "")
    if not worker or not secret:
        raise SystemExit("NIVA_WORKER_URL and NIVA_INTERNAL_SECRET are required")

    if args.cmd == "check":
        check(Session(worker, secret))
    elif args.cmd == "upload":
        sess = Session(worker, secret)
        print(json.dumps(upload(sess, args.file, args.name or os.path.basename(args.file), args.folder)))
    else:
        sess = Session(worker, secret, args.title_id)
        files = download(sess, args.title_id, args.out, {e.strip().lower() for e in args.ext.split(",")})
        if not files:
            raise SystemExit(f"no media found in Drive for title {args.title_id}")
        print("\n".join(files))
    return 0


if __name__ == "__main__":
    sys.exit(main())
