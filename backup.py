"""Backups of the SQLite database.

Automatic: a background thread makes a backup when the newest one is older than VINEX_BACKUP_HOURS
(default 24) and keeps the last VINEX_BACKUP_KEEP (default 14). They are written, gzip-compressed, to
VINEX_BACKUP_DIR (default: a "backups" folder next to the database, so on Railway inside the /data volume).

These copies protect against mistakes and a damaged database file, but they live on the same disk as the
database. Download one regularly (Administration > Backups) and keep it somewhere else.

Off-site copy (recommended): set VINEX_BACKUP_S3_URL (bucket address, e.g.
https://<account>.r2.cloudflarestorage.com/vinex-backups for Cloudflare R2, or
https://s3.eu-central-003.backblazeb2.com/vinex-backups for Backblaze B2), VINEX_BACKUP_S3_KEY,
VINEX_BACKUP_S3_SECRET and, except for R2, VINEX_BACKUP_S3_REGION. Every backup is then also uploaded there.
Old copies in the bucket are not deleted by the app: set a lifecycle rule on the bucket (e.g. delete after 90 days).

Restore: stop the app, unzip the backup (it is a normal SQLite file), put it in place of stock.db,
delete stock.db-wal and stock.db-shm if present, start the app.

Backups use SQLite's online backup API, so they are consistent while people keep working.
"""
import gzip
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import urllib.parse
import urllib.error
import urllib.request
from datetime import datetime, timezone

NAME_RE = re.compile(r"^stock-\d{4}-\d{2}-\d{2}-\d{6}\.db\.gz$")
_lock = threading.Lock()


def settings(db_path):
    return {
        "dir": os.environ.get("VINEX_BACKUP_DIR", "").strip() or os.path.join(os.path.dirname(os.path.abspath(db_path)), "backups"),
        "keep": max(1, int(os.environ.get("VINEX_BACKUP_KEEP", "14") or 14)),
        "hours": float(os.environ.get("VINEX_BACKUP_HOURS", "24") or 0),
    }


def snapshot(db_path, dest):
    """Consistent copy of the live database into the file `dest` (plain SQLite)."""
    src = sqlite3.connect(db_path, timeout=30)
    dst = sqlite3.connect(dest)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def make(db_path):
    """Write a new gzip backup to the backup folder, prune old ones, return its info."""
    cfg = settings(db_path)
    os.makedirs(cfg["dir"], exist_ok=True)
    with _lock:
        name = f"stock-{datetime.now():%Y-%m-%d-%H%M%S}.db.gz"
        final = os.path.join(cfg["dir"], name)
        fd, raw = tempfile.mkstemp(suffix=".db", dir=cfg["dir"])
        os.close(fd)
        try:
            snapshot(db_path, raw)
            with open(raw, "rb") as f, gzip.open(final + ".part", "wb", 6) as out:
                shutil.copyfileobj(f, out)
            os.replace(final + ".part", final)       # never leaves a half-written backup under a real name
        finally:
            for p in (raw, final + ".part"):
                if os.path.exists(p):
                    os.remove(p)
        for old in listing(db_path)[cfg["keep"]:]:
            os.remove(os.path.join(cfg["dir"], old["name"]))
    result = info(cfg["dir"], name)
    if offsite_configured():
        result["offsite"] = upload_offsite(db_path, name)
    return result


# ---------------------------------------------------------------- off-site copy (S3-compatible)
def offsite_configured():
    return all(os.environ.get(k, "").strip() for k in ("VINEX_BACKUP_S3_URL", "VINEX_BACKUP_S3_KEY", "VINEX_BACKUP_S3_SECRET"))


def _hmac(key, msg):
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def sigv4_headers(method, url, headers, payload_hash, key, secret, region, now):
    """AWS Signature Version 4 for S3 (works for Cloudflare R2, Backblaze B2, MinIO and AWS)."""
    u = urllib.parse.urlsplit(url)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    h = {k.lower(): str(v).strip() for k, v in headers.items()}
    h.update({"host": u.netloc, "x-amz-date": amz_date, "x-amz-content-sha256": payload_hash})
    names = sorted(h)
    canonical = "\n".join([method, urllib.parse.quote(u.path or "/", safe="/-_.~"), u.query,
                           "".join(f"{n}:{h[n]}\n" for n in names), ";".join(names), payload_hash])
    scope = f"{day}/{region}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    k = _hmac(_hmac(_hmac(_hmac(("AWS4" + secret).encode(), day), region), "s3"), "aws4_request")
    sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    h["authorization"] = f"AWS4-HMAC-SHA256 Credential={key}/{scope}, SignedHeaders={';'.join(names)}, Signature={sig}"
    del h["host"]
    return h


def _status_path(db_path):
    return os.path.join(settings(db_path)["dir"], "offsite-status.json")


def offsite_status(db_path):
    try:
        with open(_status_path(db_path)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def upload_offsite(db_path, name):
    """Upload one stored backup to the bucket; never raises, returns and records the outcome."""
    base = os.environ["VINEX_BACKUP_S3_URL"].strip().rstrip("/")
    url = f"{base}/{name}"
    status = {"name": name, "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    try:
        with open(os.path.join(settings(db_path)["dir"], name), "rb") as f:
            data = f.read()
        headers = sigv4_headers("PUT", url, {"content-type": "application/gzip"}, hashlib.sha256(data).hexdigest(),
                                os.environ["VINEX_BACKUP_S3_KEY"].strip(), os.environ["VINEX_BACKUP_S3_SECRET"].strip(),
                                os.environ.get("VINEX_BACKUP_S3_REGION", "").strip() or "auto", datetime.now(timezone.utc))
        req = urllib.request.Request(url, data=data, method="PUT", headers=headers)
        with urllib.request.urlopen(req, timeout=120) as r:
            status.update(ok=200 <= r.status < 300, http=r.status)
    except urllib.error.HTTPError as e:
        status.update(ok=False, error=f"HTTP {e.code}: {e.read()[:300].decode(errors='replace')}")
    except Exception as e:
        status.update(ok=False, error=f"{type(e).__name__}: {e}")
    try:
        with open(_status_path(db_path), "w") as f:
            json.dump(status, f)
    except OSError:
        pass
    if not status.get("ok"):
        print(f"[backup] off-site upload failed: {status.get('error')}", flush=True)
    return status


def info(folder, name):
    st = os.stat(os.path.join(folder, name))
    return {"name": name, "size": st.st_size, "created_at": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")}


def listing(db_path):
    """Backups in the folder, newest first."""
    folder = settings(db_path)["dir"]
    if not os.path.isdir(folder):
        return []
    return [info(folder, n) for n in sorted((n for n in os.listdir(folder) if NAME_RE.match(n)), reverse=True)]


def path_of(db_path, name):
    """Full path of a stored backup, or None (the name is checked, so no other file can be read)."""
    if not NAME_RE.match(name or ""):
        return None
    p = os.path.join(settings(db_path)["dir"], name)
    return p if os.path.isfile(p) else None


def due(db_path):
    cfg = settings(db_path)
    if cfg["hours"] <= 0:
        return False
    newest = listing(db_path)
    if not newest:
        return True
    age = time.time() - os.path.getmtime(os.path.join(cfg["dir"], newest[0]["name"]))
    return age >= cfg["hours"] * 3600


def start_scheduler(db_path):
    """Background thread: checks every 10 minutes and backs up when the newest backup is too old."""
    if settings(db_path)["hours"] <= 0:
        return None

    def loop():
        time.sleep(60)                                # let the app finish starting first
        while True:
            try:
                if due(db_path):
                    b = make(db_path)
                    print(f"[backup] {b['name']} ({b['size'] // 1024} KB)", flush=True)
            except Exception as e:                    # a failed backup must never stop the app
                print(f"[backup] failed: {e}", flush=True)
            time.sleep(600)

    t = threading.Thread(target=loop, name="vinex-backup", daemon=True)
    t.start()
    return t
