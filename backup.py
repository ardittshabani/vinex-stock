"""Backups of the SQLite database.

Automatic: a background thread makes a backup when the newest one is older than VINEX_BACKUP_HOURS
(default 24) and keeps the last VINEX_BACKUP_KEEP (default 14). They are written, gzip-compressed, to
VINEX_BACKUP_DIR (default: a "backups" folder next to the database, so on Railway inside the /data volume).

These copies protect against mistakes and a damaged database file, but they live on the same disk as the
database. Download one regularly (Administration > Backups) and keep it somewhere else.

Restore: stop the app, unzip the backup (it is a normal SQLite file), put it in place of stock.db,
delete stock.db-wal and stock.db-shm if present, start the app.

Backups use SQLite's online backup API, so they are consistent while people keep working.
"""
import gzip
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from datetime import datetime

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
    return info(cfg["dir"], name)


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
