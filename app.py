"""Vinex Fasteners - Stock Management (prototype).

Stock is an append-only ledger of movements; quantities on hand are always
computed from the ledger, so every number can be traced back to who did what.
"""
import csv
import functools
import gzip
import io
import json
import math
import os
import queue
import re
import sqlite3
import statistics
import sys
import threading
import time
import uuid
from datetime import date, datetime, timedelta

from flask import Flask, Response, g, got_request_exception, has_request_context, jsonify, request, send_from_directory, stream_with_context

import analytics
import auth
import backup
import costing
import insights
import migrations
import ml
import notify
import prodata
import xlsx

BASE = os.path.dirname(os.path.abspath(__file__))
if getattr(sys, "frozen", False):
    # Windows .exe (PyInstaller, see vinex_desktop.py): the web files are unpacked to a temp folder,
    # the database and backups stay next to VinexStock.exe so they survive updates of the .exe
    RESOURCES, BASE = getattr(sys, "_MEIPASS", BASE), os.path.dirname(sys.executable)
else:
    RESOURCES = BASE
DB_PATH = os.environ.get("VINEX_STOCK_DB", os.path.join(BASE, "stock.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS products(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    spec TEXT NOT NULL DEFAULT '',
    unit TEXT NOT NULL DEFAULT 'pcs',
    min_stock REAL NOT NULL DEFAULT 0,
    unit_cost REAL,
    prodata_code TEXT,
    barcode TEXT,
    material_id INTEGER REFERENCES products(id),
    material_per_1000 REAL,
    kg_per_1000 REAL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS locations(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS movements(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    location_id INTEGER NOT NULL REFERENCES locations(id),
    kind TEXT NOT NULL CHECK(kind IN ('IN','OUT','ADJUST','TRANSFER_IN','TRANSFER_OUT')),
    qty REAL NOT NULL,
    lot TEXT NOT NULL DEFAULT '',
    reference TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    operator TEXT NOT NULL DEFAULT '',
    transfer_id TEXT,
    reversal_of INTEGER,
    prodata_synced INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS ix_mov_product ON movements(product_id, location_id);
CREATE INDEX IF NOT EXISTS ix_mov_created ON movements(created_at);
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin','staff','engineer','viewer')),
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS counts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    location_id INTEGER NOT NULL REFERENCES locations(id),
    lot TEXT NOT NULL DEFAULT '',
    system_qty REAL NOT NULL,
    counted REAL NOT NULL,
    movement_id INTEGER,
    operator TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS ix_counts_created ON counts(created_at);
CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- Stock on hand per product, location and lot, kept up to date by the triggers below in the same transaction as
-- every movement. The ledger (movements) stays the truth: this is a running total that can always be rebuilt
-- from it (rebuild_balances), and the nightly check compares the two.
CREATE TABLE IF NOT EXISTS stock_balances(
    product_id INTEGER NOT NULL,
    location_id INTEGER NOT NULL,
    lot TEXT NOT NULL DEFAULT '',
    qty REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(product_id, location_id, lot)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_balances_location ON stock_balances(location_id);
CREATE TRIGGER IF NOT EXISTS trg_balance_insert AFTER INSERT ON movements BEGIN
    INSERT INTO stock_balances(product_id, location_id, lot, qty) VALUES (NEW.product_id, NEW.location_id, NEW.lot, NEW.qty)
    ON CONFLICT(product_id, location_id, lot) DO UPDATE SET qty = qty + excluded.qty;
END;
CREATE TRIGGER IF NOT EXISTS trg_balance_delete AFTER DELETE ON movements BEGIN
    UPDATE stock_balances SET qty = qty - OLD.qty
     WHERE product_id = OLD.product_id AND location_id = OLD.location_id AND lot = OLD.lot;
END;
CREATE TRIGGER IF NOT EXISTS trg_balance_update AFTER UPDATE OF product_id, location_id, lot, qty ON movements BEGIN
    UPDATE stock_balances SET qty = qty - OLD.qty
     WHERE product_id = OLD.product_id AND location_id = OLD.location_id AND lot = OLD.lot;
    INSERT INTO stock_balances(product_id, location_id, lot, qty) VALUES (NEW.product_id, NEW.location_id, NEW.lot, NEW.qty)
    ON CONFLICT(product_id, location_id, lot) DO UPDATE SET qty = qty + excluded.qty;
END;
CREATE TABLE IF NOT EXISTS requests(          -- saves that were already done, so a repeated tap is not booked twice
    key TEXT PRIMARY KEY,
    status INTEGER NOT NULL,
    response TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS suppliers(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    contact TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    lead_days INTEGER,
    note TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS purchase_orders(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    number TEXT NOT NULL UNIQUE,
    supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
    status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','ordered','partial','received','closed','cancelled')),
    order_date TEXT,
    expected_date TEXT,
    note TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS po_lines(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    po_id INTEGER NOT NULL REFERENCES purchase_orders(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    qty REAL NOT NULL,
    unit_cost REAL
);
CREATE INDEX IF NOT EXISTS ix_po_lines_po ON po_lines(po_id);
CREATE TABLE IF NOT EXISTS operations(         -- production steps and what they cost (rates set by the admin)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    charge TEXT NOT NULL CHECK(charge IN ('hour','kg','per1000')),
    rate REAL NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS norm_versions(       -- engineering norms per product: proposed by engineers, approved by an admin
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    status TEXT NOT NULL DEFAULT 'proposed' CHECK(status IN ('proposed','approved','rejected','superseded')),
    material_id INTEGER REFERENCES products(id),
    material_per_1000 REAL,
    scrap_pct REAL NOT NULL DEFAULT 0,
    overhead_pct REAL NOT NULL DEFAULT 0,
    kg_per_1000 REAL,
    operations TEXT NOT NULL DEFAULT '[]',
    note TEXT NOT NULL DEFAULT '',
    cost REAL,                                  -- standard cost per unit when proposed
    cost_at_approval REAL,                      -- ... and when approved (this becomes the product's standard cost)
    proposed_by TEXT NOT NULL DEFAULT '',
    proposed_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    decided_by TEXT,
    decided_at TEXT,
    decision_note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_norms_product ON norm_versions(product_id, status);
CREATE TABLE IF NOT EXISTS price_proposals(     -- selling prices: proposed, then approved by an admin
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    price REAL NOT NULL,
    old_price REAL,
    cost_basis REAL,
    margin_pct REAL,
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'proposed' CHECK(status IN ('proposed','approved','rejected','superseded')),
    proposed_by TEXT NOT NULL DEFAULT '',
    proposed_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    decided_by TEXT,
    decided_at TEXT,
    decision_note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_prices_product ON price_proposals(product_id, status);
CREATE TABLE IF NOT EXISTS price_history(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    price REAL NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS customers(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS cost_history(      -- every change of a product's cost, so past stock is valued at the cost of its time
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    cost REAL NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS ix_cost_history ON cost_history(product_id, created_at);
CREATE TABLE IF NOT EXISTS audit(               -- who changed products, users, settings ... (movements are their own log)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    username TEXT NOT NULL DEFAULT '',
    entity TEXT NOT NULL,
    entity_id INTEGER,
    label TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_audit_created ON audit(created_at);
CREATE TABLE IF NOT EXISTS lot_files(           -- mill certificates (EN 10204 3.1) and other papers of a lot / heat number
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lot TEXT NOT NULL COLLATE NOCASE,
    product_id INTEGER REFERENCES products(id),
    filename TEXT NOT NULL,
    mime TEXT NOT NULL,
    size INTEGER NOT NULL,
    data BLOB NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    uploaded_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS ix_lot_files_lot ON lot_files(lot);
CREATE TABLE IF NOT EXISTS pending_counts(      -- large stocktake losses by staff, waiting for an admin
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    location_id INTEGER NOT NULL REFERENCES locations(id),
    lot TEXT NOT NULL DEFAULT '',
    system_qty REAL NOT NULL,
    counted REAL NOT NULL,
    delta REAL NOT NULL,
    value REAL,
    reference TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    operator TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
    decided_by TEXT,
    decided_at TEXT,
    movement_id INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS ix_po_lines_product ON po_lines(product_id);
"""

app = Flask(__name__, static_folder=os.path.join(RESOURCES, "static"), static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024     # certificates are sent as base64 inside JSON (10 MB file limit)


# ---------------------------------------------------------------- database
def connect():
    db = sqlite3.connect(DB_PATH, isolation_level=None, timeout=10)  # we manage transactions
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA synchronous=NORMAL")    # safe with WAL, much faster writes
    db.execute("PRAGMA cache_size=-20000")     # about 20 MB page cache per connection
    db.execute("PRAGMA temp_store=MEMORY")
    return db


# ---------------------------------------------------------------- result cache
# Analytics read the whole ledger, so their results are kept until something is saved.
# Every successful write bumps a counter in the database, which also covers several worker processes.
_cache = {}
_cache_lock = threading.Lock()


def data_version(db):
    return db.execute("SELECT value FROM settings WHERE key='data_version'").fetchone()


STALE_SECONDS = float(os.environ.get("VINEX_STALE_SECONDS", "120"))
REFRESH_IN_BACKGROUND = os.environ.get("VINEX_CACHE_REFRESH", "1") != "0"
_recent = {}             # analytics keys viewed lately -> how to recompute them after a save
_recent_seen = {}        # ... and when they were last viewed
_queued = set()
_refresh_q = queue.Queue()
_worker = []


def current_version(db):
    v = data_version(db)
    return v["value"] if v else "0"


def _store(key, version, data):
    with _cache_lock:
        if len(_cache) > 128:
            for k in sorted(_cache, key=lambda k: _cache[k]["at"])[:32]:     # drop the oldest quarter
                del _cache[k]
        _cache[key] = {"v": version, "at": time.time(), "data": data}


def _compute(key):
    """Recompute one cached analytics result outside a request (background refresh)."""
    with _cache_lock:
        job = _recent.get(key)
        _queued.discard(key)
    if not job:
        return
    fn, a, kw, path = job
    with app.test_request_context(path):
        v = current_version(get_db())
        hit = _cache.get(key)
        if hit and hit["v"] == v:
            return                                     # already fresh
        resp = fn(*a, **kw)
        if resp.status_code == 200:
            _store(key, v, resp.get_data())


def _refresh_worker():
    while True:
        key = _refresh_q.get()
        time.sleep(0.3)                                # let a burst of saves settle before recomputing
        try:
            _compute(key)
        except Exception as e:                         # a failed refresh only means the next viewer computes it
            print(f"[cache] refresh of {key[1]} failed: {e}", flush=True)


def _enqueue(key):
    if not REFRESH_IN_BACKGROUND:
        return
    with _cache_lock:
        if key in _queued:
            return
        _queued.add(key)
        if not _worker:
            _worker.append(threading.Thread(target=_refresh_worker, name="vinex-cache", daemon=True))
            _worker[0].start()
    _refresh_q.put(key)


def refresh_recent():
    """After a save: recompute the analytics people looked at in the last 30 minutes, so they are ready."""
    cutoff = time.time() - 1800
    with _cache_lock:
        keys = [k for k, seen in _recent_seen.items() if seen >= cutoff]
    for k in keys:
        _enqueue(k)


def cached(fn=None, *, stale_ok=False):
    """Keep a GET result until something is saved. With stale_ok (analytics only, never stock quantities): after a
    save the last result is still served for up to STALE_SECONDS, marked X-Vinex-Stale, while it is recomputed in
    the background; results viewed lately are also recomputed right after each save."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            key = (fn.__name__, request.full_path, date.today().isoformat())
            v = current_version(get_db())
            with _cache_lock:
                hit = _cache.get(key)
                if stale_ok:
                    _recent[key] = (fn, a, kw, request.full_path)
                    _recent_seen[key] = time.time()
            if hit and hit["v"] == v:
                return Response(hit["data"], mimetype="application/json")
            if stale_ok and hit and REFRESH_IN_BACKGROUND and time.time() - hit["at"] < STALE_SECONDS:
                _enqueue(key)
                resp = Response(hit["data"], mimetype="application/json")
                resp.headers["X-Vinex-Stale"] = "1"
                return resp
            resp = fn(*a, **kw)
            if resp.status_code == 200:
                _store(key, v, resp.get_data())
            return resp
        return wrapper
    return deco(fn) if fn else deco


@app.after_request
def bump_data_version(resp):
    if request.method in ("POST", "PUT", "DELETE") and request.path.startswith("/api/") and resp.status_code < 400 \
            and request.path not in ("/api/login", "/api/logout", "/api/me/password"):
        db = connect()
        try:
            db.execute("""INSERT INTO settings(key, value) VALUES ('data_version', '1')
                          ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1""")
        finally:
            db.close()
        refresh_recent()
    return resp


# ---------------------------------------------------------------- request timing: Server-Timing header, slow-request log
SLOW_MS = 500
_slow = []                 # times of slow requests, for the daily alert


@app.before_request
def start_timer():
    g.t0 = time.perf_counter()


@app.after_request
def server_timing(resp):
    if "t0" in g:
        ms = (time.perf_counter() - g.t0) * 1000
        resp.headers["Server-Timing"] = f"app;dur={ms:.1f}"
        if ms > SLOW_MS and request.path.startswith("/api/") and not getattr(resp, "vinex_stream", False):
            print(f"[slow] {ms:.0f} ms {request.method} {request.full_path}", flush=True)
            _slow.append(time.time())
            del _slow[:-1000]
    return resp


@app.after_request
def compress_and_cache(resp):
    path = request.path
    if path.startswith(("/static/vendor/", "/static/icons/")):
        resp.headers["Cache-Control"] = "public, max-age=2592000"   # 30 days: fonts, scanner, icons
    text_types = ("application/json", "text/html", "text/csv", "text/javascript", "application/javascript", "text/css")
    if resp.direct_passthrough and resp.mimetype in text_types:
        resp.direct_passthrough = False          # static text files (page, scanner script) are compressed too
    if (resp.status_code == 200 and not resp.direct_passthrough and not getattr(resp, "vinex_stream", False)
            and "gzip" in request.headers.get("Accept-Encoding", "")
            and "Content-Encoding" not in resp.headers
            and resp.mimetype in text_types):
        data = resp.get_data()
        if len(data) > 1024:
            resp.set_data(gzip.compress(data, 5))
            resp.headers["Content-Encoding"] = "gzip"
            resp.headers["Content-Length"] = len(resp.get_data())
            resp.vary.add("Accept-Encoding")
    return resp


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


# ---------------------------------------------------------------- database migrations (see migrations.py)
def m001_base_schema(db):
    """Every table, index and trigger, created if missing (a new database gets the whole current schema here)."""
    for stmt in migrations.statements(SCHEMA):
        db.execute(stmt)


def m002_engineer_role(db):
    """The users table's role check gains 'engineer'. SQLite cannot change a CHECK, so the table is rebuilt -
    with foreign keys off, which is only possible outside a transaction: this migration manages its own."""
    old = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
    db.execute("PRAGMA foreign_keys=OFF")
    try:
        db.execute("BEGIN IMMEDIATE")
        if old and "'engineer'" not in old["sql"]:
            for stmt in ("""CREATE TABLE users_new(id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                              password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','staff','engineer','viewer')),
                              active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))""",
                         """INSERT INTO users_new(id, username, password_hash, role, active, created_at)
                              SELECT id, username, password_hash, role, active, created_at FROM users""",
                         "DROP TABLE users",
                         "ALTER TABLE users_new RENAME TO users"):
                db.execute(stmt)
        migrations.set_version(db, 2)
        db.execute("COMMIT")
    except Exception:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    finally:
        db.execute("PRAGMA foreign_keys=ON")


def m003_columns(db):
    """Columns added by the versions before numbered migrations (barcodes, reversals, raw material, weights,
    purchase orders, receipt costs, customers, suppliers, standard cost and prices)."""
    for table, column, ddl in (("products", "barcode", "ALTER TABLE products ADD COLUMN barcode TEXT"),
                               ("movements", "reversal_of", "ALTER TABLE movements ADD COLUMN reversal_of INTEGER"),
                               ("products", "material_id", "ALTER TABLE products ADD COLUMN material_id INTEGER REFERENCES products(id)"),
                               ("products", "material_per_1000", "ALTER TABLE products ADD COLUMN material_per_1000 REAL"),
                               ("products", "kg_per_1000", "ALTER TABLE products ADD COLUMN kg_per_1000 REAL"),
                               ("movements", "po_line_id", "ALTER TABLE movements ADD COLUMN po_line_id INTEGER REFERENCES po_lines(id)"),
                               ("movements", "unit_cost", "ALTER TABLE movements ADD COLUMN unit_cost REAL"),
                               ("movements", "customer_id", "ALTER TABLE movements ADD COLUMN customer_id INTEGER REFERENCES customers(id)"),
                               ("products", "supplier_id", "ALTER TABLE products ADD COLUMN supplier_id INTEGER REFERENCES suppliers(id)"),
                               ("products", "standard_cost", "ALTER TABLE products ADD COLUMN standard_cost REAL"),
                               ("products", "sell_price", "ALTER TABLE products ADD COLUMN sell_price REAL"),
                               ("products", "norm_id", "ALTER TABLE products ADD COLUMN norm_id INTEGER")):
        if not migrations.has_column(db, table, column):
            db.execute(ddl)


def m004_indexes(db):
    """Unique barcodes, and indexes for the queries that grow with the number of movements."""
    for ddl in ("CREATE UNIQUE INDEX IF NOT EXISTS ux_products_barcode ON products(barcode) WHERE barcode IS NOT NULL",
                "CREATE INDEX IF NOT EXISTS ix_mov_reversal ON movements(reversal_of) WHERE reversal_of IS NOT NULL",
                "CREATE INDEX IF NOT EXISTS ix_mov_kind_created ON movements(kind, created_at)",
                "CREATE INDEX IF NOT EXISTS ix_mov_product_created ON movements(product_id, created_at)",
                "CREATE INDEX IF NOT EXISTS ix_mov_product_lot ON movements(product_id, location_id, lot)",
                "CREATE INDEX IF NOT EXISTS ix_mov_po_line ON movements(po_line_id) WHERE po_line_id IS NOT NULL",
                "CREATE INDEX IF NOT EXISTS ix_mov_customer ON movements(customer_id) WHERE customer_id IS NOT NULL",
                "CREATE INDEX IF NOT EXISTS ix_mov_lot ON movements(lot) WHERE lot != ''"):
        db.execute(ddl)


def m005_counts_backfill(db):
    """Stocktakes recorded before the counts table existed: rebuilt from the adjustment notes."""
    if db.execute("SELECT 1 FROM settings WHERE key='counts_backfilled'").fetchone():
        return
    for m in db.execute("SELECT * FROM movements WHERE kind='ADJUST' AND reversal_of IS NULL AND note LIKE '%Stocktake: counted%'").fetchall():
        hit = re.search(r"Stocktake: counted (-?[\d.e+]+), system had (-?[\d.e+]+)", m["note"])
        if hit:
            db.execute("INSERT INTO counts(product_id, location_id, lot, system_qty, counted, movement_id, operator, created_at) VALUES (?,?,?,?,?,?,?,?)",
                       (m["product_id"], m["location_id"], m["lot"] or "", float(hit[2]), float(hit[1]), m["id"], m["operator"], m["created_at"]))
    db.execute("INSERT INTO settings(key, value) VALUES ('counts_backfilled', '1')")


def m006_cost_history(db):
    """Cost history starts with today's costs, dated when each product was created (how stock was valued before)."""
    if db.execute("SELECT 1 FROM settings WHERE key='cost_history_seeded'").fetchone():
        return
    db.execute("""INSERT INTO cost_history(product_id, cost, source, created_at)
                  SELECT id, unit_cost, 'start', created_at FROM products WHERE unit_cost IS NOT NULL""")
    db.execute("INSERT INTO settings(key, value) VALUES ('cost_history_seeded', '1')")


def m007_stock_balances(db):
    """Running stock totals built from the ledger (the triggers keep them up to date from here on)."""
    if db.execute("SELECT 1 FROM settings WHERE key='balances_built'").fetchone():
        return
    db.execute("DELETE FROM stock_balances")
    db.execute("""INSERT INTO stock_balances(product_id, location_id, lot, qty)
                  SELECT product_id, location_id, lot, SUM(qty) FROM movements GROUP BY product_id, location_id, lot""")
    db.execute("INSERT INTO settings(key, value) VALUES ('balances_built', '1')")


def m008_production_orders(db):
    """Production orders: wire rod (or any raw material) consumed, finished goods produced, linked by order,
    so a finished lot traces back to the heat numbers it was made from."""
    db.execute("""CREATE TABLE IF NOT EXISTS production_orders(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        number TEXT NOT NULL UNIQUE,
        product_id INTEGER NOT NULL REFERENCES products(id),
        qty REAL NOT NULL,
        material_id INTEGER REFERENCES products(id),
        material_planned REAL,
        status TEXT NOT NULL DEFAULT 'planned' CHECK(status IN ('planned','started','done','cancelled')),
        lot TEXT NOT NULL DEFAULT '',
        produced_qty REAL,
        note TEXT NOT NULL DEFAULT '',
        created_by TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
        started_by TEXT, started_at TEXT,
        finished_by TEXT, finished_at TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS ix_production_status ON production_orders(status)")
    if not migrations.has_column(db, "movements", "production_id"):
        db.execute("ALTER TABLE movements ADD COLUMN production_id INTEGER REFERENCES production_orders(id)")
    db.execute("CREATE INDEX IF NOT EXISTS ix_mov_production ON movements(production_id) WHERE production_id IS NOT NULL")


# (number, what it does, function, runs inside a transaction). Append only; never renumber a released migration.
def m009_sales(db):
    """Sales orders, their lines, delivery notes (fletëdërgesa), and the customer details a delivery note needs."""
    for col in ("nui", "vat_no", "address", "phone", "email"):
        if not migrations.has_column(db, "customers", col):
            db.execute(f"ALTER TABLE customers ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
    db.execute("""CREATE TABLE IF NOT EXISTS sales_orders(id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT NOT NULL UNIQUE,
        customer_id INTEGER NOT NULL REFERENCES customers(id), customer_ref TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','confirmed','partial','delivered','closed','cancelled')),
        order_date TEXT, due_date TEXT, note TEXT NOT NULL DEFAULT '', created_by TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))""")
    db.execute("""CREATE TABLE IF NOT EXISTS so_lines(id INTEGER PRIMARY KEY AUTOINCREMENT,
        so_id INTEGER NOT NULL REFERENCES sales_orders(id), product_id INTEGER NOT NULL REFERENCES products(id),
        qty REAL NOT NULL, unit_price REAL, vat_rate REAL NOT NULL DEFAULT 18, customer_part TEXT NOT NULL DEFAULT '')""")
    db.execute("""CREATE TABLE IF NOT EXISTS deliveries(id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT NOT NULL UNIQUE,
        so_id INTEGER REFERENCES sales_orders(id), customer_id INTEGER NOT NULL REFERENCES customers(id),
        vehicle TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', created_by TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
        invoiced_at TEXT, invoiced_by TEXT, invoice_ref TEXT NOT NULL DEFAULT '')""")
    for col, ref in (("so_line_id", "so_lines"), ("delivery_id", "deliveries")):
        if not migrations.has_column(db, "movements", col):
            db.execute(f"ALTER TABLE movements ADD COLUMN {col} INTEGER REFERENCES {ref}(id)")
    db.execute("CREATE INDEX IF NOT EXISTS ix_so_status ON sales_orders(status)")
    db.execute("CREATE INDEX IF NOT EXISTS ix_so_lines ON so_lines(so_id)")
    db.execute("CREATE INDEX IF NOT EXISTS ix_mov_so_line ON movements(so_line_id) WHERE so_line_id IS NOT NULL")
    db.execute("CREATE INDEX IF NOT EXISTS ix_mov_delivery ON movements(delivery_id) WHERE delivery_id IS NOT NULL")
    db.execute("CREATE INDEX IF NOT EXISTS ix_deliveries_open ON deliveries(invoiced_at)")


def m010_quality(db):
    """Lot quality: an inspection plan per product, inspections with the measured values, and the hold / release / reject
    decision per lot (quarantine). A held lot cannot leave the warehouse; a rejected one cannot reach a customer or production."""
    db.execute("""CREATE TABLE IF NOT EXISTS inspection_plans(id INTEGER PRIMARY KEY AUTOINCREMENT,
        product_id INTEGER NOT NULL REFERENCES products(id), characteristic TEXT NOT NULL, spec_min REAL, spec_max REAL,
        unit TEXT NOT NULL DEFAULT '', method TEXT NOT NULL DEFAULT '', position INTEGER NOT NULL DEFAULT 0)""")
    db.execute("CREATE INDEX IF NOT EXISTS ix_plan_product ON inspection_plans(product_id)")
    db.execute("""CREATE TABLE IF NOT EXISTS inspections(id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT NOT NULL UNIQUE,
        product_id INTEGER NOT NULL REFERENCES products(id), lot TEXT NOT NULL COLLATE NOCASE,
        stage TEXT NOT NULL CHECK(stage IN ('incoming','in_process','final')), result TEXT NOT NULL CHECK(result IN ('pass','fail')),
        sample_size INTEGER, note TEXT NOT NULL DEFAULT '', created_by TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))""")
    db.execute("CREATE INDEX IF NOT EXISTS ix_insp_lot ON inspections(lot, product_id)")
    db.execute("""CREATE TABLE IF NOT EXISTS inspection_results(id INTEGER PRIMARY KEY AUTOINCREMENT,
        inspection_id INTEGER NOT NULL REFERENCES inspections(id), characteristic TEXT NOT NULL, spec_min REAL, spec_max REAL,
        unit TEXT NOT NULL DEFAULT '', method TEXT NOT NULL DEFAULT '', value REAL, ok INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS ix_insp_results ON inspection_results(inspection_id)")
    db.execute("""CREATE TABLE IF NOT EXISTS lot_status(product_id INTEGER NOT NULL REFERENCES products(id),
        lot TEXT NOT NULL COLLATE NOCASE, status TEXT NOT NULL CHECK(status IN ('hold','released','rejected')),
        source TEXT NOT NULL DEFAULT 'manual', reason TEXT NOT NULL DEFAULT '', inspection_id INTEGER REFERENCES inspections(id),
        updated_by TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
        PRIMARY KEY(product_id, lot))""")
    db.execute("CREATE INDEX IF NOT EXISTS ix_lot_status ON lot_status(status)")


def m011_subcontracting(db):
    """Subcontracting: lots sent to a plater / heat treater stay ours at a location for that supplier and come back,
    possibly as another product (BOLT raw -> BOLT zinc plated) under the same lot, with a weight check."""
    if not migrations.has_column(db, "locations", "supplier_id"):
        db.execute("ALTER TABLE locations ADD COLUMN supplier_id INTEGER REFERENCES suppliers(id)")
    db.execute("""CREATE TABLE IF NOT EXISTS subcontract_orders(id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT NOT NULL UNIQUE,
        supplier_id INTEGER NOT NULL REFERENCES suppliers(id), location_id INTEGER NOT NULL REFERENCES locations(id),
        process TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'sent' CHECK(status IN ('sent','partial','received','closed','cancelled')),
        price_per_kg REAL, expected_date TEXT, note TEXT NOT NULL DEFAULT '', created_by TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')), closed_by TEXT, closed_at TEXT, close_reason TEXT NOT NULL DEFAULT '')""")
    db.execute("""CREATE TABLE IF NOT EXISTS sc_lines(id INTEGER PRIMARY KEY AUTOINCREMENT, sc_id INTEGER NOT NULL REFERENCES subcontract_orders(id),
        product_id INTEGER NOT NULL REFERENCES products(id), out_product_id INTEGER NOT NULL REFERENCES products(id),
        lot TEXT NOT NULL DEFAULT '', qty REAL NOT NULL, kg REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS sc_returns(id INTEGER PRIMARY KEY AUTOINCREMENT, sc_line_id INTEGER NOT NULL REFERENCES sc_lines(id),
        kind TEXT NOT NULL DEFAULT 'return' CHECK(kind IN ('return','loss','cancel')), qty REAL NOT NULL, kg REAL,
        location_id INTEGER REFERENCES locations(id), lot TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
        created_by TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))""")
    if not migrations.has_column(db, "movements", "sc_line_id"):
        db.execute("ALTER TABLE movements ADD COLUMN sc_line_id INTEGER REFERENCES sc_lines(id)")
    db.execute("CREATE INDEX IF NOT EXISTS ix_sc_status ON subcontract_orders(status)")
    db.execute("CREATE INDEX IF NOT EXISTS ix_sc_lines ON sc_lines(sc_id)")
    db.execute("CREATE INDEX IF NOT EXISTS ix_sc_returns ON sc_returns(sc_line_id)")
    db.execute("CREATE INDEX IF NOT EXISTS ix_mov_sc_line ON movements(sc_line_id) WHERE sc_line_id IS NOT NULL")


def m012_complaints(db):
    """Customer complaints worked through the 8D steps, linked to the lot (and through it to the heats and the supplier)."""
    db.execute("""CREATE TABLE IF NOT EXISTS complaints(id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT NOT NULL UNIQUE,
        customer_id INTEGER NOT NULL REFERENCES customers(id), product_id INTEGER NOT NULL REFERENCES products(id),
        lot TEXT NOT NULL DEFAULT '' COLLATE NOCASE, delivery_id INTEGER REFERENCES deliveries(id), customer_ref TEXT NOT NULL DEFAULT '',
        qty REAL, defect TEXT NOT NULL, severity TEXT NOT NULL DEFAULT 'major' CHECK(severity IN ('minor','major','critical')),
        status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','closed','rejected')), due_date TEXT,
        d1_team TEXT NOT NULL DEFAULT '', d2_problem TEXT NOT NULL DEFAULT '', d3_containment TEXT NOT NULL DEFAULT '',
        d4_root_cause TEXT NOT NULL DEFAULT '', d5_action TEXT NOT NULL DEFAULT '', d6_verification TEXT NOT NULL DEFAULT '',
        d7_prevention TEXT NOT NULL DEFAULT '', d8_closure TEXT NOT NULL DEFAULT '',
        created_by TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
        closed_by TEXT, closed_at TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS ix_complaints_status ON complaints(status)")
    db.execute("CREATE INDEX IF NOT EXISTS ix_complaints_lot ON complaints(lot)")
    if not migrations.has_column(db, "movements", "complaint_id"):
        db.execute("ALTER TABLE movements ADD COLUMN complaint_id INTEGER REFERENCES complaints(id)")
    db.execute("CREATE INDEX IF NOT EXISTS ix_mov_complaint ON movements(complaint_id) WHERE complaint_id IS NOT NULL")


def m013_routings(db):
    """Work centers (machines, lines) with their weekly hours; routings: the ordered operations that make a product,
    each with its machine, setup time and units per hour; due dates on production orders for the load plan."""
    db.execute("""CREATE TABLE IF NOT EXISTS work_centers(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        hours_per_week REAL NOT NULL DEFAULT 40, note TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))""")
    db.execute("""CREATE TABLE IF NOT EXISTS routings(product_id INTEGER PRIMARY KEY REFERENCES products(id), batch_qty REAL,
        note TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))""")
    db.execute("""CREATE TABLE IF NOT EXISTS routing_steps(id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER NOT NULL REFERENCES products(id),
        position INTEGER NOT NULL, operation_id INTEGER NOT NULL REFERENCES operations(id), work_center_id INTEGER REFERENCES work_centers(id),
        setup_min REAL NOT NULL DEFAULT 0, per_hour REAL, note TEXT NOT NULL DEFAULT '')""")
    db.execute("CREATE INDEX IF NOT EXISTS ix_routing_product ON routing_steps(product_id, position)")
    db.execute("CREATE INDEX IF NOT EXISTS ix_routing_wc ON routing_steps(work_center_id)")
    if not migrations.has_column(db, "production_orders", "due_date"):
        db.execute("ALTER TABLE production_orders ADD COLUMN due_date TEXT")


def m014_pack_sizes(db):
    """Pack sizes of a product (box of 500, pallet of 40,000), each with its own barcode: one scan books the whole pack."""
    db.execute("""CREATE TABLE IF NOT EXISTS pack_sizes(id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER NOT NULL REFERENCES products(id),
        name TEXT NOT NULL, qty REAL NOT NULL CHECK(qty > 0), barcode TEXT, position INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))""")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_pack_barcode ON pack_sizes(barcode) WHERE barcode IS NOT NULL")
    db.execute("CREATE INDEX IF NOT EXISTS ix_pack_product ON pack_sizes(product_id, position)")


def m015_count_reasons(db):
    """Why a count differed from the system (damage, wrong item, a booking that was never made...): on the count and on a
    count waiting for approval, so losses can be told apart from paperwork."""
    for t in ("counts", "pending_counts"):
        if not migrations.has_column(db, t, "reason"):
            db.execute(f"ALTER TABLE {t} ADD COLUMN reason TEXT NOT NULL DEFAULT ''")


MIGRATIONS = [
    (1, "base schema", m001_base_schema, True),
    (2, "engineer role", m002_engineer_role, False),
    (3, "columns from earlier versions", m003_columns, True),
    (4, "indexes", m004_indexes, True),
    (5, "stocktake counts from adjustment notes", m005_counts_backfill, True),
    (6, "cost history", m006_cost_history, True),
    (7, "running stock totals", m007_stock_balances, True),
    (8, "production orders", m008_production_orders, True),
    (9, "sales orders and delivery notes", m009_sales, True),
    (10, "lot quality: inspections and holds", m010_quality, True),
    (11, "subcontracting", m011_subcontracting, True),
    (12, "customer complaints (8D)", m012_complaints, True),
    (13, "routings, work centers, production due dates", m013_routings, True),
    (14, "pack sizes with their own barcodes", m014_pack_sizes, True),
    (15, "reasons for count differences", m015_count_reasons, True),
]


def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    db = connect()
    try:
        db.execute("PRAGMA journal_mode=WAL")
        migrations.apply(db, MIGRATIONS, backup=lambda: backup.make(DB_PATH)["name"], log=lambda m: print(m, flush=True))
        db.execute("DELETE FROM requests WHERE created_at < datetime('now', '-30 days')")
        db.execute("PRAGMA optimize=0x10002")       # refresh query planner statistics
        if db.execute("SELECT COUNT(*) FROM locations").fetchone()[0] == 0:
            db.execute("INSERT INTO locations(name) VALUES ('Main warehouse')")
    finally:
        db.close()


class ApiError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status
        self.extra = {}  # optional machine-readable details sent with the error


@app.errorhandler(ApiError)
def handle_api_error(e):
    return jsonify(error=e.message, **e.extra), e.status


def num(value, field, minimum=None, required=True, places=3):
    if value is None or value == "":
        if required:
            raise ApiError(f"{field}: fusha është e detyrueshme")
        return None
    try:
        v = round(float(parse_number(value) if isinstance(value, str) else value), places)
    except (TypeError, ValueError, OverflowError):
        raise ApiError(f"{field} duhet të jetë numër")
    if not math.isfinite(v):  # "inf" / "nan" would poison the ledger: every later sum is inf or NaN
        raise ApiError(f"{field} duhet të jetë numër")
    if minimum is not None and v < minimum:
        raise ApiError(f"{field} duhet të jetë së paku {minimum:g}")
    return v


def parse_number(s):
    """Accepts 12.5, 12,5, 1.234,5 (Albanian / German), 1,234.5 (English) and 1 234,5. One separator only:
    a comma is decimal; a dot is decimal unless it is followed by exactly three digits more than once (1.234.567)."""
    s = s.strip().replace(" ", "").replace("\u00a0", "").replace("'", "")
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            return s.replace(".", "").replace(",", ".")      # 1.234,5
        return s.replace(",", "")                               # 1,234.5
    if s.count(",") == 1:
        return s.replace(",", ".")
    if s.count(".") > 1 and re.fullmatch(r"-?\d{1,3}(\.\d{3})+", s):
        return s.replace(".", "")                               # 1.234.567
    if s.count(",") > 1 and re.fullmatch(r"-?\d{1,3}(,\d{3})+", s):
        return s.replace(",", "")
    return s


def text(payload, key, required=False, default=""):
    v = str(payload.get(key) if payload.get(key) is not None else default).strip()
    if required and not v:
        raise ApiError(f"{key}: fusha është e detyrueshme")
    return v


# ---------------------------------------------------------------- no double bookings
# The page sends a random client_id with every save. A second request with the same id (double tap,
# retry after a dropped connection) gets the first answer back instead of booking again. The check runs
# inside the write transaction (BEGIN IMMEDIATE serialises writers), so even two taps at once book once.
def request_key(payload):
    k = payload.get("client_id") if isinstance(payload, dict) else None
    if k in (None, ""):
        return None
    if not isinstance(k, str) or not 8 <= len(k) <= 64:
        raise ApiError("client_id i pavlefshëm")
    return f"{g.user['id']}:{k}"


def replay(db, key):
    """The stored answer for a request already done, or None. Call inside the transaction."""
    if not key:
        return None
    row = db.execute("SELECT status, response FROM requests WHERE key=?", (key,)).fetchone()
    if not row:
        return None
    return Response(row["response"], status=row["status"], mimetype="application/json")


def remember(db, key, status, body):
    """Store the answer (call just before COMMIT) and return the response."""
    resp = jsonify(body)
    if key:
        db.execute("INSERT INTO requests(key, status, response) VALUES (?,?,?)", (key, status, resp.get_data(as_text=True)))
    resp.status_code = status
    return resp


# ---------------------------------------------------------------- settings changed in the app (admin)
SETTING_DEFAULTS = {
    "blind_counts": "0",        # stocktake dialog hides the system quantity from staff
    "approval_value": "100",    # staff stocktake losses worth this many € or more wait for an admin (0 = off)
    "approval_pct": "10",       # ... or that remove this % of the counted lot / location or more (0 = off)
    "daily_alerts": "1",        # email / Telegram: newly low or out of stock, late orders, large losses, stale backup
    "weekly_report": "1",       # Monday summary
    "alert_hour": "7",          # send after this hour (server local time)
    "error_alerts": "1",        # alert on unexpected server errors
    "cost_tolerance_pct": "10", # flag products whose real cost is this far from the standard cost
    "default_margin_pct": "25", # margin (% of the selling price) suggested for new price lists
    "ml_forecast": "1",         # reorder advice uses the learned forecast where a product has enough history
    "default_vat": "18",        # VAT % on new sales lines (Kosovo: 18 standard, 8 reduced, 0)
    "company_name": "Vinex Fasteners",  # printed on delivery notes and orders
    "company_nui": "",          # business number (NUI)
    "company_vat_no": "",       # VAT number
    "company_address": "",
    "company_phone": "",
    "qc_hold_new_lots": "0",
    "sc_weight_tol_pct": "2",   # subcontracting: flag a return whose weight differs from what was sent by more than this %    # a new lot of a product with an inspection plan waits on hold until it passes inspection
}
TEXT_SETTINGS = ("company_name", "company_nui", "company_vat_no", "company_address", "company_phone")
VAT_RATES = (0, 8, 18)          # Kosovo


def get_setting(db, key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else SETTING_DEFAULTS.get(key)


def set_setting(db, key, value):
    db.execute("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


# ---------------------------------------------------------------- change log
def audit(db, entity, entity_id, action, label="", **details):
    user = g.user["username"] if g and "user" in g and g.user else "system"
    db.execute("INSERT INTO audit(username, entity, entity_id, label, action, details) VALUES (?,?,?,?,?,?)",
               (user, entity, entity_id, label, action, json.dumps(details, ensure_ascii=False, default=str)))


def diff(before, after, fields):
    """{field: [old, new]} for the fields that changed."""
    out = {}
    for f in fields:
        a, b = (before or {}).get(f), (after or {}).get(f)
        if a != b and not (a in (None, "") and b in (None, "")):
            out[f] = [a, b]
    return out


# ---------------------------------------------------------------- cost of goods received
def record_cost(db, pid, cost, source):
    db.execute("UPDATE products SET unit_cost=? WHERE id=?", (cost, pid))
    db.execute("INSERT INTO cost_history(product_id, cost, source) VALUES (?,?,?)", (pid, cost, source))


def receipt_cost(db, pid, qty, cost, source):
    """Moving weighted average: a receipt at a known price re-averages the product's cost with the stock on hand.
    Returns the cost stored on the receipt (the price paid, else the current cost)."""
    p = db.execute("SELECT unit_cost FROM products WHERE id=?", (pid,)).fetchone()
    if cost is None:
        return p["unit_cost"]
    on_hand = max(product_on_hand(db, pid), 0)
    old = p["unit_cost"]
    new = cost if old is None or on_hand <= 0 else (on_hand * old + qty * cost) / (on_hand + qty)
    new = round(new, 6)
    if old is None or abs(new - old) > 1e-9:
        record_cost(db, pid, new, source)
    return cost


def customer_id(db, name):
    """Find the customer by name, or add it (staff type new customers straight into the issue)."""
    name = (name or "").strip()
    if not name:
        return None
    if len(name) > 120:
        raise ApiError("Emri i klientit është shumë i gjatë")
    row = db.execute("SELECT id FROM customers WHERE name=?", (name,)).fetchone()
    return row["id"] if row else db.execute("INSERT INTO customers(name) VALUES (?)", (name,)).lastrowid


# ---------------------------------------------------------------- stock logic
def balance(db, product_id, location_id, lot=""):
    """On hand at a location (all lots), or in one lot there - read from the running totals."""
    q = "SELECT COALESCE(SUM(qty),0) FROM stock_balances WHERE product_id=? AND location_id=?"
    args = [product_id, location_id]
    if lot:
        q += " AND lot=?"
        args.append(lot)
    return round(db.execute(q, args).fetchone()[0], 3)


def product_on_hand(db, pid):
    return db.execute("SELECT COALESCE(SUM(qty),0) FROM stock_balances WHERE product_id=?", (pid,)).fetchone()[0]


def ledger_totals(db):
    return {(r[0], r[1], r[2]): r[3] for r in db.execute(
        "SELECT product_id, location_id, lot, SUM(qty) FROM movements GROUP BY product_id, location_id, lot")}


def check_balances(db):
    """Compare the running totals with the ledger. Returns the differences (empty when all agree)."""
    ledger = ledger_totals(db)
    stored = {(r[0], r[1], r[2]): r[3] for r in db.execute("SELECT product_id, location_id, lot, qty FROM stock_balances")}
    out = []
    for k in set(ledger) | set(stored):
        a, b = ledger.get(k, 0), stored.get(k, 0)
        if abs(a - b) > 0.0005:
            out.append({"product_id": k[0], "location_id": k[1], "lot": k[2], "ledger": round(a, 3), "stored": round(b, 3)})
    return out


def rebuild_balances(db):
    """Recalculate every running total from the ledger (one transaction)."""
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("DELETE FROM stock_balances")
        db.execute("""INSERT INTO stock_balances(product_id, location_id, lot, qty)
                      SELECT product_id, location_id, lot, SUM(qty) FROM movements GROUP BY product_id, location_id, lot""")
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise


def loss_value(db, pid, delta):
    cost = db.execute("SELECT unit_cost FROM products WHERE id=?", (pid,)).fetchone()["unit_cost"]
    return round(-delta * cost, 2) if cost is not None else None


def needs_approval(db, pid, have, delta):
    """A staff count that removes a lot of stock waits for an admin (thresholds in Settings)."""
    limit_v, limit_p = float(get_setting(db, "approval_value") or 0), float(get_setting(db, "approval_pct") or 0)
    value = loss_value(db, pid, delta)
    pct = -delta / have * 100 if have > 0 else 100
    return (limit_v > 0 and value is not None and value >= limit_v) or (limit_p > 0 and pct >= limit_p)


def available(db, product_id, location_id, lot=""):
    """What can be taken out: the lot balance, but never more than the location holds in total
    (an issue booked without a lot draws the location down while the lot balances stay as they were)."""
    have = balance(db, product_id, location_id)
    return min(have, balance(db, product_id, location_id, lot)) if lot else have


def lot_state(db, product_id, lot):
    if not lot:
        return None
    return db.execute("SELECT * FROM lot_status WHERE product_id=? AND lot=?", (product_id, lot)).fetchone()


def check_lot_usable(db, product_id, lot, use):
    """A lot on hold cannot be issued at all (it may still be moved between locations, e.g. to the quarantine shelf).
    A rejected lot can still be scrapped or sent back to the supplier, but not delivered or used in production."""
    st = lot_state(db, product_id, lot)
    if not st:
        return
    if st["status"] == "hold":
        why = f" ({st['reason']})" if st["reason"] else ""
        raise ApiError(f"Loti {lot} është i bllokuar nga cilësia{why}. E liron admini ose inxhinieri te Cilësia.")
    if st["status"] == "rejected" and use:
        raise ApiError(f"Loti {lot} është refuzuar nga cilësia - nuk mund të dërgohet te klienti ose të përdoret në prodhim.")


def hold_new_lot(db, product_id, lot, operator):
    """With the setting on, a new lot of a product that has an inspection plan waits on hold until it passes inspection."""
    if not lot or get_setting(db, "qc_hold_new_lots") != "1" or lot_state(db, product_id, lot):
        return
    if db.execute("SELECT 1 FROM inspection_plans WHERE product_id=? LIMIT 1", (product_id,)).fetchone():
        db.execute("INSERT INTO lot_status(product_id, lot, status, source, reason, updated_by) VALUES (?,?,'hold','receipt',?,?)",
                   (product_id, lot, "Në pritje të kontrollit", operator or "system"))


def insert_movement(db, product_id, location_id, kind, qty, lot, reference, note, operator, transfer_id=None,
                    unit_cost=None, customer=None, po_line_id=None, production_id=None, so_line_id=None, delivery_id=None,
                    sc_line_id=None, qc_check=True, complaint_id=None):
    if kind == "OUT" and qty < 0 and lot and qc_check:
        check_lot_usable(db, product_id, lot, bool(customer or so_line_id or production_id))
    if kind == "IN" and qty > 0 and reference != "OPENING":
        hold_new_lot(db, product_id, lot, operator)
    cur = db.execute(
        """INSERT INTO movements(product_id, location_id, kind, qty, lot, reference, note, operator, transfer_id,
                                 unit_cost, customer_id, po_line_id, production_id, so_line_id, delivery_id, sc_line_id, complaint_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (product_id, location_id, kind, qty, lot, reference, note, operator, transfer_id, unit_cost, customer, po_line_id,
         production_id, so_line_id, delivery_id, sc_line_id, complaint_id),
    )
    if has_request_context():                  # remembered for "Zhbëj" (undo); scripts such as seed_demo run without a request
        g.booked = getattr(g, "booked", []) + [cur.lastrowid]
    return cur.lastrowid


def require_product(db, product_id):
    p = db.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
    if not p:
        raise ApiError("Artikulli nuk u gjet", 404)
    if not p["active"]:
        raise ApiError("Artikulli është joaktiv")
    return p


def require_location(db, location_id, label="Lokacioni"):
    loc = db.execute("SELECT * FROM locations WHERE id=?", (location_id,)).fetchone()
    if not loc:
        raise ApiError(f"{label} nuk u gjet", 404)
    if not loc["active"]:
        raise ApiError(f"{label} është joaktiv")
    return loc


def stock_summary(db):
    products = db.execute("SELECT * FROM products WHERE active=1 ORDER BY sku").fetchall()
    rows = db.execute(
        """SELECT b.product_id, b.location_id, l.name AS location, ROUND(SUM(b.qty),3) AS qty
           FROM stock_balances b JOIN locations l ON l.id=b.location_id
           GROUP BY b.product_id, b.location_id HAVING ABS(SUM(b.qty)) > 0.0005
           ORDER BY l.name"""
    ).fetchall()
    by_product = {}
    for r in rows:
        by_product.setdefault(r["product_id"], []).append(
            {"location_id": r["location_id"], "location": r["location"], "qty": r["qty"]}
        )
    on_order, reserved = on_order_by_product(db), reserved_by_orders(db)
    out = []
    for p in products:
        locs = by_product.get(p["id"], [])
        total = round(sum(x["qty"] for x in locs), 3)
        status = "out" if total <= 0 else ("low" if p["min_stock"] > 0 and total <= p["min_stock"] else "ok")
        res = reserved.get(p["id"], 0)
        out.append({**dict(p), "total": total, "locations": locs, "status": status, "on_order": on_order.get(p["id"], 0),
                    "reserved": res, "free": round(total - res, 3)})
    return out


LINE_RECEIVED = "COALESCE((SELECT SUM(m.qty) FROM movements m WHERE m.po_line_id = pl.id), 0)"


def on_order_by_product(db):
    """Quantity still to arrive on sent purchase orders (ordered or partly received)."""
    return {r["product_id"]: round(r["q"], 3) for r in db.execute(
        f"""SELECT pl.product_id, SUM(MAX(pl.qty - {LINE_RECEIVED}, 0)) AS q
            FROM po_lines pl JOIN purchase_orders po ON po.id = pl.po_id
            WHERE po.status IN ('ordered','partial') GROUP BY pl.product_id""") if r["q"] > 0.0005}


def activity_series(db, days=14):
    """Received / issued movement counts per day, for the dashboard chart."""
    start = date.today() - timedelta(days=days - 1)
    rows = db.execute(
        """SELECT date(created_at) AS d, kind, COUNT(*) AS n FROM movements
           WHERE kind IN ('IN','OUT') AND created_at >= ? GROUP BY d, kind""",
        (start.isoformat(),),
    ).fetchall()
    counts = {(r["d"], r["kind"]): r["n"] for r in rows}
    series = []
    for i in range(days):
        d = (start + timedelta(days=i)).isoformat()
        series.append({"date": d, "in": counts.get((d, "IN"), 0), "out": counts.get((d, "OUT"), 0)})
    return series


# ---------------------------------------------------------------- pages
@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/sw.js")
def service_worker():
    # served from the root so it can control the whole app
    resp = send_from_directory(app.static_folder, "sw.js", mimetype="text/javascript", max_age=0)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/manifest.webmanifest")
def manifest():
    return send_from_directory(app.static_folder, "manifest.webmanifest", mimetype="application/manifest+json", max_age=0)


# ---------------------------------------------------------------- products
@app.get("/api/products")
def list_products():
    db = get_db()
    include_inactive = request.args.get("all") == "1"
    q = "SELECT * FROM products" + ("" if include_inactive else " WHERE active=1") + " ORDER BY sku"
    packs = {}
    for r in db.execute("SELECT id, product_id, name, qty, barcode FROM pack_sizes ORDER BY position, qty"):
        packs.setdefault(r["product_id"], []).append({k: r[k] for k in ("id", "name", "qty", "barcode")})
    return jsonify([{**dict(r), "packs": packs.get(r["id"], [])} for r in db.execute(q)])


UNITS = {"kg": "kg", "kgs": "kg", "kilogram": "kg", "kilograms": "kg", "kilogramë": "kg",
         "pcs": "pcs", "pc": "pcs", "piece": "pcs", "pieces": "pcs", "unit": "pcs", "units": "pcs", "copë": "pcs", "cope": "pcs",
         "m": "m", "metra": "m", "meter": "m", "metre": "m", "metres": "m", "meters": "m", "metër": "m", "metro": "m"}


def unit_of(payload, current=None):
    """Units: kg (main, decimals allowed), pcs (counted in whole numbers 1, 2, 3) and m (metres, decimals allowed).
    An existing product that already uses another unit keeps it."""
    raw = text(payload, "unit").lower()
    if not raw:
        return current or "kg"
    if raw in UNITS:
        return UNITS[raw]
    if current and raw == current.lower():
        return current
    raise ApiError("Njësia duhet të jetë kg, copë ose m")


def check_whole(db, pid, qty, label="Sasia"):
    """Products counted in pieces take whole numbers only."""
    unit = db.execute("SELECT unit FROM products WHERE id=?", (pid,)).fetchone()["unit"]
    if unit == "pcs" and qty is not None and abs(qty - round(qty)) > 1e-9:
        raise ApiError(f"{label} duhet të jetë numër i plotë për artikujt që numërohen në copë")


def product_fields(payload, current_unit=None):
    return {
        "sku": text(payload, "sku", required=True),
        "name": text(payload, "name", required=True),
        "category": text(payload, "category"),
        "spec": text(payload, "spec"),
        "unit": unit_of(payload, current_unit),
        "min_stock": num(payload.get("min_stock", 0) or 0, "Stoku minimal", 0),
        # cost prices keep 6 decimals, so stock value matches Prodata to the cent (e.g. 1,458333 €/kg)
        "unit_cost": num(payload.get("unit_cost"), "Kostoja për njësi", 0, required=False, places=6),
        "prodata_code": text(payload, "prodata_code") or None,
        "barcode": text(payload, "barcode") or None,
        # weight of 1,000 pieces in kg: lets every table show both units (copë and kg)
        "kg_per_1000": num(payload.get("kg_per_1000"), "Pesha për 1.000 copë", 0, required=False) or None,
    }


PRODUCT_AUDIT = ("sku", "name", "category", "spec", "unit", "min_stock", "unit_cost", "prodata_code", "barcode", "kg_per_1000", "active", "supplier_id", "material_id", "material_per_1000")


def set_supplier(db, pid, payload):
    """Main supplier of a product (its real lead time drives the reorder advice). Only when the field is sent:
    supplier_id from the page, or a supplier name in the CSV column `supplier`."""
    if "supplier_id" in payload:
        sid = payload.get("supplier_id")
        if sid in (None, "", 0, "0"):
            sid = None
        elif not db.execute("SELECT 1 FROM suppliers WHERE id=?", (sid,)).fetchone():
            raise ApiError("Furnitori nuk u gjet")
    elif "supplier" in payload:
        name = text(payload, "supplier")
        row = db.execute("SELECT id FROM suppliers WHERE name=?", (name,)).fetchone() if name else None
        if name and not row:
            raise ApiError(f"Furnitori '{name}' nuk ekziston. Shtojeni te Furnitorët.")
        sid = row["id"] if row else None
    else:
        return
    db.execute("UPDATE products SET supplier_id=? WHERE id=?", (sid, pid))


def set_material(db, pid, payload):
    """Link a product to the raw material it is made from (by SKU), with the amount used per 1,000 units.
    Only touches the link when the payload has the material_sku field, so older clients and CSVs keep it."""
    if "material_sku" not in payload:
        return
    sku = text(payload, "material_sku")
    if not sku:
        db.execute("UPDATE products SET material_id=NULL, material_per_1000=NULL WHERE id=?", (pid,))
        return
    m = db.execute("SELECT id FROM products WHERE lower(sku)=lower(?)", (sku,)).fetchone()
    if not m:
        raise ApiError(f"Lënda e parë '{sku}' nuk është artikull. Shtojeni së pari si artikull.")
    if m["id"] == pid:
        raise ApiError("Një artikull nuk mund të prodhohet nga vetvetja")
    if db.execute("SELECT 1 FROM products WHERE id=? AND material_id=?", (m["id"], pid)).fetchone():
        raise ApiError(f"'{sku}' prodhohet nga ky artikull")
    per = num(payload.get("material_per_1000"), "Sasia e lëndës për 1.000", 0)
    if per <= 0:
        raise ApiError("Sasia e lëndës për 1.000 duhet të jetë më e madhe se 0")
    db.execute("UPDATE products SET material_id=?, material_per_1000=? WHERE id=?", (m["id"], per, pid))


def set_packs(db, pid, payload, sku):
    """Pack sizes, only when the field is sent: [{id (to keep an existing one), name, qty, barcode}]. A pack left out
    is removed. A pack keeps its id, so labels printed with VXK<id> keep working after an edit."""
    if "packs" not in payload:
        return
    unit = db.execute("SELECT unit, barcode FROM products WHERE id=?", (pid,)).fetchone()
    old = {r["id"]: dict(r) for r in db.execute("SELECT * FROM pack_sizes WHERE product_id=?", (pid,))}
    keep, seen = set(), set()
    rows = [x for x in (payload.get("packs") or []) if isinstance(x, dict) and (text(x, "name") or x.get("qty") not in (None, ""))]
    for i, x in enumerate(rows, start=1):
        name = text(x, "name") or f"Paketim {i}"
        qty = num(x.get("qty"), f"Sasia në paketimin '{name}'", 0.001)
        if unit["unit"] == "pcs" and abs(qty - round(qty)) > 1e-9:
            raise ApiError(f"Paketimi '{name}': copët janë numra të plotë")
        bc = text(x, "barcode") or None
        if bc:
            if bc in seen:
                raise ApiError(f"Barkodi '{bc}' është dy herë")
            seen.add(bc)
            if bc == unit["barcode"] or db.execute("SELECT 1 FROM products WHERE barcode=?", (bc,)).fetchone():
                raise ApiError(f"Barkodi '{bc}' është barkodi i një artikulli, jo i një paketimi")
            other = db.execute("SELECT p.sku FROM pack_sizes k JOIN products p ON p.id=k.product_id WHERE k.barcode=? AND k.product_id != ?",
                               (bc, pid)).fetchone()
            if other:
                raise ApiError(f"Barkodi '{bc}' përdoret nga një paketim i {other['sku']}", 409)
        kid = x.get("id")
        kid = int(kid) if kid not in (None, "") and int(kid) in old else None
        if kid:
            keep.add(kid)
            db.execute("UPDATE pack_sizes SET name=?, qty=?, barcode=NULL, position=? WHERE id=?", (name, qty, i, kid))
            rows[i - 1] = {"id": kid, "barcode": bc}
        else:
            kid = db.execute("INSERT INTO pack_sizes(product_id, name, qty, position) VALUES (?,?,?,?)", (pid, name, qty, i)).lastrowid
            keep.add(kid)
            rows[i - 1] = {"id": kid, "barcode": bc}
    for kid in set(old) - keep:
        db.execute("DELETE FROM pack_sizes WHERE id=?", (kid,))
    for r in rows:          # barcodes last, so two packs can swap theirs in one save
        db.execute("UPDATE pack_sizes SET barcode=? WHERE id=?", (r["barcode"], r["id"]))
    new = [dict(r) for r in db.execute("SELECT name, qty, barcode FROM pack_sizes WHERE product_id=? ORDER BY position", (pid,))]
    before = [{k: o[k] for k in ("name", "qty", "barcode")} for o in sorted(old.values(), key=lambda o: o["position"])]
    if new != before:
        audit(db, "product", pid, "packs", sku, packs=[[f"{b['name']} {b['qty']:g}" for b in before], [f"{n['name']} {n['qty']:g}" for n in new]])


def product_barcode_free(db, f, pid=None):
    if f["barcode"]:
        k = db.execute("SELECT p.sku FROM pack_sizes k JOIN products p ON p.id=k.product_id WHERE k.barcode=?", (f["barcode"],)).fetchone()
        if k:
            raise ApiError(f"Barkodi '{f['barcode']}' është barkodi i një paketimi të {k['sku']}", 409)


def duplicate_message(e, f):
    return f"Barkodi '{f['barcode']}' përdoret nga një artikull tjetër" if "barcode" in str(e).lower() else f"Shifra '{f['sku']}' ekziston"


@app.post("/api/products")
def create_product():
    db = get_db()
    payload = request.get_json(force=True) or {}
    f = product_fields(payload)
    db.execute("BEGIN IMMEDIATE")
    try:
        product_barcode_free(db, f)
        cur = db.execute(
            """INSERT INTO products(sku,name,category,spec,unit,min_stock,unit_cost,prodata_code,barcode,kg_per_1000)
               VALUES (:sku,:name,:category,:spec,:unit,:min_stock,:unit_cost,:prodata_code,:barcode,:kg_per_1000)""",
            f,
        )
        set_material(db, cur.lastrowid, payload)
        set_supplier(db, cur.lastrowid, payload)
        set_packs(db, cur.lastrowid, payload, f["sku"])
        if f["unit_cost"] is not None:
            db.execute("INSERT INTO cost_history(product_id, cost, source) VALUES (?,?, 'manual')", (cur.lastrowid, f["unit_cost"]))
        audit(db, "product", cur.lastrowid, "create", f["sku"])
        db.execute("COMMIT")
    except sqlite3.IntegrityError as e:
        db.execute("ROLLBACK")
        raise ApiError(duplicate_message(e, f), 409)
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(id=cur.lastrowid), 201


@app.put("/api/products/<int:pid>")
def update_product(pid):
    db = get_db()
    payload = request.get_json(force=True) or {}
    cur_row = db.execute("SELECT unit, kg_per_1000 FROM products WHERE id=?", (pid,)).fetchone()
    f = product_fields(payload, cur_row["unit"] if cur_row else None)
    if "kg_per_1000" not in payload and cur_row:
        f["kg_per_1000"] = cur_row["kg_per_1000"]
    f["id"] = pid
    f["active"] = 1 if payload.get("active", True) else 0
    db.execute("BEGIN IMMEDIATE")
    try:
        before = db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        product_barcode_free(db, f, pid)
        if before and before["active"] and not f["active"] and payload.get("confirm_with_stock") is not True:
            on_hand = round(product_on_hand(db, pid), 3)
            if abs(on_hand) > 0.0005:   # an inactive product drops out of the stock list and the stock value
                err = ApiError(f"'{before['sku']}' ka ende {on_hand:g} në stok. Joaktiv do të thotë që ky stok nuk shfaqet më "
                               "në listë dhe në vlerën e stokut.", 409)
                err.extra = {"stock": on_hand}
                raise err
        cur = db.execute(
            """UPDATE products SET sku=:sku,name=:name,category=:category,spec=:spec,unit=:unit,
               min_stock=:min_stock,unit_cost=:unit_cost,prodata_code=:prodata_code,barcode=:barcode,active=:active,
               kg_per_1000=:kg_per_1000 WHERE id=:id""",
            f,
        )
        if cur.rowcount == 0:
            raise ApiError("Artikulli nuk u gjet", 404)
        set_material(db, pid, payload)
        set_supplier(db, pid, payload)
        set_packs(db, pid, payload, f["sku"])
        after = db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        if before["unit_cost"] != after["unit_cost"] and after["unit_cost"] is not None:
            db.execute("INSERT INTO cost_history(product_id, cost, source) VALUES (?,?, 'manual')", (pid, after["unit_cost"]))
        changes = diff(dict(before), dict(after), PRODUCT_AUDIT)
        if changes:
            audit(db, "product", pid, "update", after["sku"], **changes)
        db.execute("COMMIT")
    except sqlite3.IntegrityError as e:
        db.execute("ROLLBACK")
        raise ApiError(duplicate_message(e, f), 409)
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(ok=True)


@app.delete("/api/products/<int:pid>")
def delete_product(pid):
    """Admin only (see auth.allowed). A product with no movements is removed outright. One that has movements is
    refused unless the body says {"with_history": true}, which also deletes its movements and stocktake counts."""
    db = get_db()
    payload = request.get_json(silent=True) or {}
    with_history = payload.get("with_history") is True
    db.execute("BEGIN IMMEDIATE")
    try:
        p = db.execute("SELECT sku, name FROM products WHERE id=?", (pid,)).fetchone()
        if not p:
            raise ApiError("Artikulli nuk u gjet", 404)
        made = [r["sku"] for r in db.execute("SELECT sku FROM products WHERE material_id=? ORDER BY sku", (pid,))]
        if made:
            raise ApiError(f"'{p['sku']}' është lënda e parë e {', '.join(made[:5])}{'...' if len(made) > 5 else ''}. "
                           "Hiqni së pari \"Prodhohet nga\" te ata artikuj", 409)
        if db.execute("SELECT 1 FROM po_lines WHERE product_id=? LIMIT 1", (pid,)).fetchone():
            raise ApiError(f"'{p['sku']}' është në një porosi blerjeje. Çaktivizojeni në vend që ta fshini", 409)
        moves = db.execute("SELECT COUNT(*) FROM movements WHERE product_id=?", (pid,)).fetchone()[0]
        if moves and not with_history:
            err = ApiError(f"'{p['sku']}' ka {moves} lëvizje stoku. "
                           "Çaktivizojeni, ose fshijeni bashkë me historikun", 409)
            err.extra = {"movements": moves}
            raise err
        db.execute("DELETE FROM counts WHERE product_id=?", (pid,))
        db.execute("DELETE FROM pending_counts WHERE product_id=?", (pid,))
        db.execute("DELETE FROM movements WHERE product_id=?", (pid,))
        db.execute("DELETE FROM stock_balances WHERE product_id=?", (pid,))
        db.execute("DELETE FROM cost_history WHERE product_id=?", (pid,))
        db.execute("UPDATE norm_versions SET material_id=NULL WHERE material_id=?", (pid,))
        for t in ("norm_versions", "price_proposals", "price_history"):
            db.execute(f"DELETE FROM {t} WHERE product_id=?", (pid,))
        db.execute("UPDATE lot_files SET product_id=NULL WHERE product_id=?", (pid,))
        for t in ("pack_sizes", "routing_steps", "routings", "inspection_plans"):
            db.execute(f"DELETE FROM {t} WHERE product_id=?", (pid,))
        db.execute("DELETE FROM products WHERE id=?", (pid,))
        audit(db, "product", pid, "delete", p["sku"], name=p["name"], movements_deleted=moves)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(ok=True, deleted_sku=p["sku"], movements_deleted=moves if with_history else 0)


def pack_lookup(db, where, arg):
    r = db.execute(f"""SELECT p.id, p.sku, p.name, p.unit, k.id AS pack_id, k.name AS pack_name, k.qty AS pack_qty
                        FROM pack_sizes k JOIN products p ON p.id=k.product_id WHERE p.active=1 AND {where}""", (arg,)).fetchone()
    if not r:
        return None
    return {"id": r["id"], "sku": r["sku"], "name": r["name"], "unit": r["unit"], "pack": {"id": r["pack_id"], "name": r["pack_name"], "qty": r["pack_qty"]}}


@app.get("/api/lookup")
def lookup():
    """Find a product from a scanned code: barcode first, then SKU, then Prodata code."""
    code = request.args.get("code", "").strip()
    if not code:
        raise ApiError("Kodi është i detyrueshëm")
    db = get_db()
    if code.startswith("VX1|"):            # labels printed by this app: VX1|L|<sku>|<lot>  and  VX1|P|<location>
        parts = code.split("|", 3)
        if len(parts) >= 3 and parts[1] == "P":
            loc = db.execute("SELECT id, name FROM locations WHERE name=? AND active=1", ("|".join(parts[2:]),)).fetchone()
            if not loc:
                raise ApiError("Lokacioni i etiketës nuk u gjet ose është joaktiv", 404)
            return jsonify(location_id=loc["id"], location=loc["name"])
        if len(parts) == 4 and parts[1] == "L":
            p = db.execute("SELECT id, sku, name, unit FROM products WHERE active=1 AND sku=?", (parts[2],)).fetchone()
            if not p:
                raise ApiError(f"Asnjë artikull aktiv me shifrën '{parts[2]}'", 404)
            return jsonify({**dict(p), "lot": parts[3]})
    # short codes for 1D barcode labels (a long code makes a barcode too wide): VXP<location id>, VXL<product id>-<lot>,
    # VXK<pack id> and VXK<pack id>-<lot> (a box label)
    short = re.fullmatch(r"VX([PLK])(\d{1,9})(?:-(.+))?", code, re.IGNORECASE)
    if short:
        kind, num_id, lot_ = short[1].upper(), int(short[2]), short[3]
        if kind == "K":
            r = pack_lookup(db, "k.id=?", num_id)
            if r:
                return jsonify({**r, "lot": lot_} if lot_ else r)
        if kind == "P" and lot_ is None:
            loc = db.execute("SELECT id, name FROM locations WHERE id=? AND active=1", (num_id,)).fetchone()
            if loc:
                return jsonify(location_id=loc["id"], location=loc["name"])
        if kind == "L" and lot_:
            p = db.execute("SELECT id, sku, name, unit FROM products WHERE id=? AND active=1", (num_id,)).fetchone()
            if p:
                return jsonify({**dict(p), "lot": lot_})
    if not db.execute("SELECT 1 FROM products WHERE barcode=?", (code,)).fetchone():
        r = pack_lookup(db, "k.barcode=?", code)
        if r:
            return jsonify(r)
    p = db.execute(
        """SELECT id, sku, name, unit FROM products
           WHERE active=1 AND (barcode=? OR lower(sku)=lower(?) OR lower(prodata_code)=lower(?))
           ORDER BY (barcode=?) DESC LIMIT 1""",
        (code, code, code, code),
    ).fetchone()
    if not p:
        raise ApiError(f"Asnjë artikull nuk përputhet me '{code}'", 404)
    return jsonify(dict(p))


# ---------------------------------------------------------------- locations
@app.get("/api/locations")
def list_locations():
    db = get_db()
    return jsonify([dict(r) for r in db.execute("SELECT * FROM locations ORDER BY name")])


@app.post("/api/locations")
def create_location():
    db = get_db()
    name = text(request.get_json(force=True) or {}, "name", required=True)
    try:
        cur = db.execute("INSERT INTO locations(name) VALUES (?)", (name,))
    except sqlite3.IntegrityError:
        raise ApiError(f"Lokacioni '{name}' ekziston", 409)
    audit(db, "location", cur.lastrowid, "create", name)
    return jsonify(id=cur.lastrowid), 201


@app.put("/api/locations/<int:lid>")
def update_location(lid):
    db = get_db()
    payload = request.get_json(force=True) or {}
    name = text(payload, "name", required=True)
    active = 1 if payload.get("active", True) else 0
    if not active:
        on_hand = db.execute("SELECT COALESCE(SUM(qty),0) FROM stock_balances WHERE location_id=?", (lid,)).fetchone()[0]
        if abs(on_hand) > 0.0005:
            raise ApiError("Lokacioni ka ende stok - transferojeni para se ta çaktivizoni")
    before = db.execute("SELECT * FROM locations WHERE id=?", (lid,)).fetchone()
    try:
        cur = db.execute("UPDATE locations SET name=?, active=? WHERE id=?", (name, active, lid))
    except sqlite3.IntegrityError:
        raise ApiError(f"Lokacioni '{name}' ekziston", 409)
    if cur.rowcount == 0:
        raise ApiError("Lokacioni nuk u gjet", 404)
    changes = diff(dict(before), {"name": name, "active": active}, ("name", "active"))
    if changes:
        audit(db, "location", lid, "update", name, **changes)
    return jsonify(ok=True)


# ---------------------------------------------------------------- stock views
STOCK_FIELDS = ("id", "sku", "name", "spec", "category", "barcode", "unit", "kg_per_1000", "min_stock", "unit_cost",
                "total", "locations", "status", "on_order", "reserved", "free")


@app.get("/api/stock")
def get_stock():
    return jsonify([{k: s[k] for k in STOCK_FIELDS} for s in stock_summary(get_db())])


@app.get("/api/stock/detail")
def stock_detail():
    db = get_db()
    pid = request.args.get("product_id", type=int)
    rows = db.execute(
        """SELECT l.name AS location, m.location_id, m.lot, ROUND(SUM(m.qty),3) AS qty,
                  MIN(CASE WHEN m.qty > 0 THEN m.created_at END) AS first_in
           FROM movements m JOIN locations l ON l.id=m.location_id
           WHERE m.product_id=? GROUP BY m.location_id, m.lot
           HAVING ABS(SUM(m.qty)) > 0.0005 ORDER BY l.name, first_in, m.lot""",
        (pid,),
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.get("/api/availability")
def availability():
    db = get_db()
    pid = request.args.get("product_id", type=int)
    lid = request.args.get("location_id", type=int)
    lot = request.args.get("lot", "").strip()
    if not pid or not lid:
        return jsonify(qty=None)
    reserved = reserved_by_orders(db, product_id=pid).get(pid, 0)
    return jsonify(qty=balance(db, pid, lid, lot), reserved=reserved,
                   free=round(product_on_hand(db, pid) - reserved, 3) if reserved else None)


@app.get("/api/dashboard")
@cached
def dashboard():
    db = get_db()
    stock = stock_summary(db)
    today = db.execute("SELECT COUNT(*) FROM movements WHERE created_at >= date('now','localtime')").fetchone()[0]
    value = sum(s["total"] * s["unit_cost"] for s in stock if s["unit_cost"] is not None and s["total"] > 0)
    low = [s for s in stock if s["status"] in ("low", "out") and s["min_stock"] > 0]
    low.sort(key=lambda s: (s["total"] / s["min_stock"]) if s["min_stock"] else 0)
    recent = db.execute(MOVEMENT_SELECT + " ORDER BY m.id DESC LIMIT 10").fetchall()
    return jsonify(
        products=len(stock),
        low_count=len([s for s in stock if s["status"] == "low"]),
        out_count=len([s for s in stock if s["status"] == "out"]),
        stock_value=round(value, 2),
        movements_today=today,
        low=low[:10],
        recent=[dict(r) for r in recent],
        activity=activity_series(db),
    )


# ---------------------------------------------------------------- movements
MOVEMENT_SELECT = """SELECT m.id, m.created_at, m.kind, m.qty, m.lot, m.reference, m.note, m.operator,
       m.transfer_id, m.prodata_synced, m.product_id, m.reversal_of,
       EXISTS(SELECT 1 FROM movements r WHERE r.reversal_of = m.id) AS reversed,
       m.unit_cost, m.customer_id, c.name AS customer, m.po_line_id, m.production_id, m.so_line_id, m.delivery_id,
       p.sku, p.name AS product, p.unit, p.prodata_code, l.name AS location
       FROM movements m JOIN products p ON p.id=m.product_id JOIN locations l ON l.id=m.location_id
       LEFT JOIN customers c ON c.id=m.customer_id"""


def query_movements(db, limit, lazy=False):
    q, kind, pid = request.args.get("q", "").strip(), request.args.get("kind", "").strip(), request.args.get("product_id", type=int)
    where, args = [], []
    if q:
        where.append("(p.sku LIKE ? OR p.name LIKE ? OR m.reference LIKE ? OR m.lot LIKE ? OR l.name LIKE ? OR c.name LIKE ?)")
        args += [f"%{q}%"] * 6
    if kind:
        where.append("m.kind=?")
        args.append(kind)
    if pid:
        where.append("m.product_id=?")
        args.append(pid)
    before = request.args.get("before_id", type=int)        # paging: the next older page
    if before:
        where.append("m.id < ?")
        args.append(before)
    cid = request.args.get("customer_id", type=int)
    if cid:
        where.append("m.customer_id=?")
        args.append(cid)
    sql = MOVEMENT_SELECT + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY m.id DESC LIMIT ?"
    cur = db.execute(sql, args + [limit])
    return cur if lazy else cur.fetchall()


@app.get("/api/movements")
def list_movements():
    limit = min(request.args.get("limit", 300, type=int), 5000)
    return jsonify([dict(r) for r in query_movements(get_db(), limit)])


@app.post("/api/movements")
def post_movement():
    """kind: IN | OUT | TRANSFER | ADJUST (stocktake: send `counted`, the real quantity found)."""
    db = get_db()
    d = request.get_json(force=True) or {}
    kind = text(d, "kind", required=True).upper()
    if kind not in ("IN", "OUT", "TRANSFER", "ADJUST"):
        raise ApiError("Lloj i panjohur lëvizjeje")
    lot, reference, note = (text(d, k) for k in ("lot", "reference", "note"))
    operator = g.user["username"]  # taken from the login, not from the request
    pid, lid = d.get("product_id"), d.get("location_id")
    key = request_key(d)

    db.execute("BEGIN IMMEDIATE")  # serialise writers so two people can't both take the last box
    try:
        done = replay(db, key)
        if done is not None:
            db.execute("ROLLBACK")
            return done
        result, status = {"ok": True, "changed": True}, 201
        require_product(db, pid)
        require_location(db, lid, "Lokacioni")

        if kind == "IN":
            qty = num(d.get("qty"), "Sasia", 0.001)
            check_whole(db, pid, qty)
            cost = receipt_cost(db, pid, qty, num(d.get("unit_cost"), "Çmimi për njësi", 0, required=False, places=6), "receipt")
            insert_movement(db, pid, lid, "IN", qty, lot, reference, note, operator, unit_cost=cost)

        elif kind == "OUT":
            qty = num(d.get("qty"), "Sasia", 0.001)
            check_whole(db, pid, qty)
            have = available(db, pid, lid, lot)
            if qty > have + 1e-9:
                raise ApiError(f"Stok i pamjaftueshëm{' në lotin ' + lot if lot else ''}: {have:g} në dispozicion, {qty:g} të kërkuara")
            check_reserved(db, pid, qty, d)
            insert_movement(db, pid, lid, "OUT", -qty, lot, reference, note, operator, customer=customer_id(db, text(d, "customer")))

        elif kind == "TRANSFER":
            qty = num(d.get("qty"), "Sasia", 0.001)
            check_whole(db, pid, qty)
            to_id = d.get("to_location_id")
            require_location(db, to_id, "Lokacioni i destinacionit")
            if int(to_id) == int(lid):
                raise ApiError("Lokacioni burimor dhe ai i destinacionit duhet të jenë të ndryshëm")
            have = available(db, pid, lid, lot)
            if qty > have + 1e-9:
                raise ApiError(f"Stok i pamjaftueshëm{' në lotin ' + lot if lot else ''}: {have:g} në dispozicion, {qty:g} të kërkuara")
            tid = uuid.uuid4().hex[:12]
            insert_movement(db, pid, lid, "TRANSFER_OUT", -qty, lot, reference, note, operator, tid)
            insert_movement(db, pid, to_id, "TRANSFER_IN", qty, lot, reference, note, operator, tid)

        else:  # ADJUST
            counted = num(d.get("counted"), "Sasia e numëruar", 0)
            check_whole(db, pid, counted, "Sasia e numëruar")
            reason = count_reason(d)
            have = balance(db, pid, lid, lot)
            delta = round(counted - have, 3)
            mid = None
            if delta <= -0.0005 and g.user["role"] != "admin" and needs_approval(db, pid, have, delta):
                db.execute("""INSERT INTO pending_counts(product_id, location_id, lot, system_qty, counted, delta, value, reference, note, operator, reason)
                              VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                           (pid, lid, lot or "", have, counted, delta, loss_value(db, pid, delta), reference, note, operator, reason))
                resp = remember(db, key, 202, {"ok": True, "changed": False, "pending": True,
                                               "message": "Diferenca është e madhe - numërimi u dërgua për miratim te administratori"})
                db.execute("COMMIT")
                return resp
            if abs(delta) >= 0.0005:
                mid = insert_movement(db, pid, lid, "ADJUST", delta, lot, reference,
                                      reason_note(note, reason) + f"Stocktake: counted {counted:g}, system had {have:g}", operator)
            else:
                reason = ""                            # nothing to explain
            # every count is recorded, matching or not, so count accuracy can be measured
            cur = db.execute("INSERT INTO counts(product_id, location_id, lot, system_qty, counted, movement_id, operator, reason) VALUES (?,?,?,?,?,?,?,?)",
                             (pid, lid, lot or "", have, counted, mid, operator, reason))
            if mid is None:
                result, status = {"ok": True, "changed": False, "message": "Numërimi përputhet me sistemin - nuk nevojitet korrigjim"}, 200
            result.update(count_id=cur.lastrowid, delta=delta if mid else 0, reason=reason)
        if getattr(g, "booked", None):
            result["ids"] = g.booked                   # lets the page offer "Zhbëj" (undo) for a short while
        resp = remember(db, key, status, result)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return resp


COUNT_REASONS = {   # why a count differs from the system; the label also goes into the movement note
    "damage": "Dëmtim / skarco",
    "wrong_item": "Artikull i ngatërruar (u mor ose u vendos tjetër)",
    "not_booked": "Lëvizje e paregjistruar (pranim, dalje ose transferim)",
    "count_error": "Gabim në numërimin e mëparshëm",
    "loss": "Humbje / mungesë e pashpjeguar",
    "other": "Tjetër",
}


def count_reason(d):
    r = text(d, "reason")
    if r and r not in COUNT_REASONS:
        raise ApiError("Arsyeja e diferencës nuk njihet")
    return r


def reason_note(note, reason):
    return (note + " | " if note else "") + (f"Arsyeja: {COUNT_REASONS[reason]} | " if reason else "")


REVERSE_KIND = {"IN": "OUT", "OUT": "IN", "ADJUST": "ADJUST", "TRANSFER_IN": "TRANSFER_OUT", "TRANSFER_OUT": "TRANSFER_IN"}


@app.post("/api/movements/<int:mid>/reverse")
def reverse_movement(mid):
    """Admin only (see auth.allowed). Books the opposite movement - both legs of a transfer - so a
    mistake is undone without rewriting history."""
    db = get_db()
    reason = text(request.get_json(force=True) or {}, "note")
    db.execute("BEGIN IMMEDIATE")
    try:
        new_ids = book_reversal(db, mid, reason)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(ok=True, reversal_ids=new_ids), 201


UNDO_SECONDS = 120


@app.post("/api/movements/<int:mid>/undo")
def undo_movement(mid):
    """Staff and admin: take back your own booking within 2 minutes (a wrong product or quantity noticed at once).
    It books the reversal just like Storno; after 2 minutes only an admin can reverse."""
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        m = db.execute("SELECT * FROM movements WHERE id=?", (mid,)).fetchone()
        if not m:
            raise ApiError("Lëvizja nuk u gjet", 404)
        if m["operator"] != g.user["username"]:
            raise ApiError("Mund të zhbëni vetëm lëvizjet tuaja", 403)
        if m["production_id"]:
            raise ApiError("Lëvizjet e një urdhri prodhimi ndryshohen te urdhri")
        fresh = db.execute("SELECT ? >= datetime('now','localtime', ?)", (m["created_at"], f"-{UNDO_SECONDS} seconds")).fetchone()[0]
        if not fresh:
            raise ApiError("Koha për ta zhbërë kaloi (2 minuta). Administratori mund ta stornojë.")
        new_ids = book_reversal(db, mid, "Zhbërë nga " + g.user["username"])
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(ok=True, reversal_ids=new_ids), 201


def book_reversal(db, mid, reason):
    """Book the opposite movement(s) - both legs of a transfer - inside the caller's transaction."""
    if True:
        m = db.execute("SELECT * FROM movements WHERE id=?", (mid,)).fetchone()
        if not m:
            raise ApiError("Lëvizja nuk u gjet", 404)
        if m["reversal_of"] is not None:
            raise ApiError("Një stornim nuk mund të stornohet - regjistroni një lëvizje të re")
        if m["sc_line_id"]:
            raise ApiError("Lëvizjet e kooperimit korrigjohen te porosia e kooperimit (anulo ose mbyll)")
        legs = db.execute("SELECT * FROM movements WHERE transfer_id=?", (m["transfer_id"],)).fetchall() if m["transfer_id"] else [m]
        marks = ",".join("?" * len(legs))
        if db.execute(f"SELECT 1 FROM movements WHERE reversal_of IN ({marks}) LIMIT 1", [r["id"] for r in legs]).fetchone():
            raise ApiError("Kjo lëvizje është stornuar tashmë")
        new_ids = []
        for r in legs:
            note = f"Reversal of #{r['id']}" + (f": {reason}" if reason else "")
            cur = db.execute(
                """INSERT INTO movements(product_id, location_id, kind, qty, lot, reference, note, operator, reversal_of, po_line_id,
                                         unit_cost, customer_id, so_line_id, delivery_id, complaint_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (r["product_id"], r["location_id"], REVERSE_KIND[r["kind"]], -r["qty"], r["lot"], r["reference"], note,
                 g.user["username"], r["id"], r["po_line_id"], r["unit_cost"], r["customer_id"], r["so_line_id"], r["delivery_id"],
                 r["complaint_id"]),
            )
            new_ids.append(cur.lastrowid)
        for r in legs:  # taking stock back out must not push the location or the lot below zero
            if -r["qty"] < 0 and (balance(db, r["product_id"], r["location_id"]) < -1e-9
                                  or (r["lot"] and balance(db, r["product_id"], r["location_id"], r["lot"]) < -1e-9)):
                raise ApiError("Nuk mund të stornohet: ky stok është përdorur ose zhvendosur")
        # a reversed stocktake was a wrong count: leave it out of count accuracy
        db.executemany("DELETE FROM counts WHERE movement_id = ?", [(r["id"],) for r in legs])
        if m["po_line_id"]:                    # a reversed goods receipt is open again on its purchase order
            refresh_po_status(db, db.execute("SELECT po_id FROM po_lines WHERE id=?", (m["po_line_id"],)).fetchone()["po_id"])
        if m["so_line_id"]:                    # a reversed delivery is open again on its sales order
            refresh_so_status(db, db.execute("SELECT so_id FROM so_lines WHERE id=?", (m["so_line_id"],)).fetchone()["so_id"])
        return new_ids


# ---------------------------------------------------------------- CSV import / export
def csv_safe(v):
    """Text starting with = + - @ (or tab / CR) is run as a formula by Excel; a leading ' keeps it as text.
    Numbers are left alone, so negative quantities stay numbers."""
    return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def csv_response(filename, header, rows):
    """Streams the CSV in chunks, so a 100,000-line export never sits in memory as one string.
    `rows` is a list, or a function of a database connection returning rows lazily: the request's own connection is
    closed before a streamed body is sent, so a lazy export reads through a connection of its own."""
    def generate():
        own = connect() if callable(rows) else None
        try:
            buf = io.StringIO()
            w = csv.writer(buf)
            buf.write("\ufeff")             # BOM so Excel opens it with correct encoding
            w.writerow(header)
            for i, r in enumerate(rows(own) if own else rows, start=1):
                w.writerow([csv_safe(v) for v in r])
                if i % 1000 == 0:
                    yield buf.getvalue()
                    buf.seek(0)
                    buf.truncate()
            yield buf.getvalue()
        finally:
            if own:
                own.close()
    resp = Response(stream_with_context(generate()), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={filename}"})
    resp.vinex_stream = True             # sent as it is generated: not compressed in one go, not timed
    return resp


UNIT_SQ = {"pcs": "copë"}
STATUS_SQ = {"ok": "Në stok", "low": "I ulët", "out": "Pa stok"}
KIND_SQ = {"IN": "Pranim", "OUT": "Dalje", "ADJUST": "Inventarizim", "TRANSFER_IN": "Transferim hyrje", "TRANSFER_OUT": "Transferim dalje"}


def weight_kg(s):
    """Stock on hand in kg: the quantity itself for kg products, pieces x weight for counted products."""
    if s["unit"] == "kg":
        return s["total"]
    return round(s["total"] * s["kg_per_1000"] / 1000, 3) if s.get("kg_per_1000") else ""


@app.get("/api/export/stock.csv")
def export_stock():
    rows = []
    for s in stock_summary(get_db()):
        locs = "; ".join(f"{x['location']}: {x['qty']:g}" for x in s["locations"])
        rows.append([s["sku"], s["name"], s["category"], s["spec"], UNIT_SQ.get(s["unit"], s["unit"]), s["total"], s["min_stock"],
                     STATUS_SQ.get(s["status"], s["status"]), locs, s["unit_cost"] or "", weight_kg(s)])
    return csv_response("stock.csv", ["Shifra", "Emërtimi", "Kategoria", "Specifikimi", "Njësia", "Në stok", "Stoku minimal", "Statusi", "Sipas lokacionit", "Kostoja për njësi", "Pesha kg"], rows)


@app.get("/api/export/movements.csv")
def export_movements():
    rows = lambda db: ([r["created_at"], KIND_SQ.get(r["kind"], r["kind"]), r["sku"], r["product"], r["location"], r["qty"], UNIT_SQ.get(r["unit"], r["unit"]),
                        r["lot"], r["reference"], r["customer"] or "", r["unit_cost"] if r["unit_cost"] is not None else "", r["note"], r["operator"]]
                       for r in query_movements(db, 100000, lazy=True))
    return csv_response("movements.csv", ["Data", "Lloji", "Shifra", "Artikulli", "Lokacioni", "Sasia", "Njësia", "Loti", "Referenca",
                                          "Klienti", "Kostoja për njësi", "Shënimi", "Përdoruesi"], rows)


def insights_params():
    lead = request.args.get("lead_days", 14, type=int)
    window = request.args.get("window", 90, type=int)
    if lead is None or not 1 <= lead <= 365:
        raise ApiError("Koha e furnizimit duhet të jetë 1 deri 365 ditë")
    if window is None or not 14 <= window <= 730:
        raise ApiError("Periudha e historikut duhet të jetë 14 deri 730 ditë")
    return lead, window


@app.get("/api/insights")
@cached(stale_ok=True)
def get_insights():
    db = get_db()
    lead, window = insights_params()
    return jsonify(insights.compute(db, stock_summary(db), lead_days=lead, window=window, supplier_lead=supplier_lead_times(db),
                                    learned=learned_for_advice(db)))


@app.get("/api/insights/value")
@cached(stale_ok=True)
def get_value_insights():
    db = get_db()
    _, window = insights_params()
    return jsonify(insights.value_and_turnover(db, stock_summary(db), window=window))


@app.get("/api/export/turnover.csv")
def export_turnover():
    db = get_db()
    _, window = insights_params()
    data = insights.value_and_turnover(db, stock_summary(db), window=window)
    rows = [[r["sku"], r["name"], r["category"], r["value_now"], r["avg_value"], r["issued_value"], r["turnover"], r["days"]]
            for r in data["products"]]
    return csv_response("turnover.csv", ["Shifra", "Emërtimi", "Kategoria", "Vlera tani (€)", f"Vlera mesatare, {window} ditët e fundit (€)",
                                         f"Vlera e dalë, {window} ditët e fundit (€)", "Qarkullimi në vit", "Ditë inventari"], rows)


# ---------------------------------------------------------------- analytics module
def analytics_filter():
    """Shared filters: from / to (YYYY-MM-DD, default the last 90 days), category, location_id."""
    def day(key, default):
        v = request.args.get(key, "").strip()
        if not v:
            return default
        try:
            return date.fromisoformat(v)
        except ValueError:
            raise ApiError(f"{key} duhet të jetë datë si 2026-01-31")
    end = day("to", date.today())
    start = day("from", end - timedelta(days=89))
    if start > end:
        raise ApiError("Data e fillimit duhet të jetë para datës së mbarimit")
    if (end - start).days > 1100:
        raise ApiError("Zgjidhni një periudhë deri në 3 vjet")
    return {"start": start, "end": end, "category": request.args.get("category", "").strip() or None,
            "location_id": request.args.get("location_id", type=int)}


@app.get("/api/analytics/overview")
@cached(stale_ok=True)
def analytics_overview():
    db = get_db()
    return jsonify(analytics.overview(db, analytics_filter(), stock_summary(db)))


@app.get("/api/analytics/product/<int:pid>")
@cached(stale_ok=True)
def analytics_product(pid):
    db = get_db()
    row = next((s for s in stock_summary(db) if s["id"] == pid), None)
    if row is None:
        raise ApiError("Artikulli nuk u gjet", 404)
    f = analytics_filter()
    if not request.args.get("from"):
        f["start"] = f["end"] - timedelta(days=364)   # a product's story needs a year by default
    return jsonify(analytics.product(db, pid, f, row))


@app.get("/api/analytics/activity")
@cached(stale_ok=True)
def analytics_activity():
    return jsonify(analytics.activity(get_db(), analytics_filter()))


@app.get("/api/analytics/stocktake")
@cached(stale_ok=True)
def analytics_stocktake():
    return jsonify(analytics.stocktake(get_db(), analytics_filter()))


@app.get("/api/export/insights.csv")
def export_insights():
    db = get_db()
    lead, window = insights_params()
    data = insights.compute(db, stock_summary(db), lead_days=lead, window=window, supplier_lead=supplier_lead_times(db),
                            learned=learned_for_advice(db))
    label = {"order_now": "Porosit tani", "watch": "Porosit së shpejti", "ok": "Mjafton", "no_demand": "Pa kërkesë"}
    rows = [[i["sku"], i["name"], UNIT_SQ.get(i["unit"], i["unit"]), label[i["status"]], i["on_hand"], i["on_order"], i["lead_days"], i["avg_daily"], i["cover_days"],
             i["stockout_date"], i["reorder_point"], i["safety_stock"], i["order_qty"], i["forecast_30d"],
             i["trend_pct"], (i["abc"] or "") + (i["xyz"] or ""), i["history_days"]] for i in data["items"]]
    return csv_response("insights.csv", ["Shifra", "Emërtimi", "Njësia", "Këshilla", "Në stok", "Në porosi", "Koha e furnizimit (ditë)", "Dalje mesatare në ditë", "Ditë stoku të mbetura",
                                         "Mbarimi i pritur", "Pika e riporositjes", "Stoku i sigurisë", "Porosia e sugjeruar",
                                         "Parashikimi 30 ditët e ardhshme", "Trendi % (4 javët e fundit)", "Klasa (ABC/XYZ)",
                                         "Ditë historiku"], rows)


@app.get("/api/export/reorder.csv")
def export_reorder():
    """Everything at or below its minimum stock, with the shortfall - a shopping list for purchasing."""
    rows = [[s["sku"], s["name"], s["unit"], s["total"], s["min_stock"], round(s["min_stock"] - s["total"], 3),
             s["prodata_code"] or "", s["barcode"] or ""]
            for s in stock_summary(get_db()) if s["min_stock"] > 0 and s["total"] <= s["min_stock"]]
    return csv_response("reorder.csv", ["Shifra", "Emërtimi", "Njësia", "Në stok", "Stoku minimal", "Mungesa deri te minimumi", "Kodi Prodata", "Barkodi"], rows)


def read_csv(payload):
    raw = payload.get("csv", "") if isinstance(payload, dict) else ""
    if not isinstance(raw, str) or not raw.strip():
        raise ApiError("Skedari është bosh")
    reader = csv.DictReader(io.StringIO(raw.lstrip("﻿")))
    reader.fieldnames = [(h or "").strip().lower() for h in (reader.fieldnames or [])]
    return reader


# ---------------------------------------------------------------- product catalogue: CSV (re-importable) and Excel
CATALOG_CSV = ["sku", "name", "category", "spec", "unit", "kg_per_1000", "min_stock", "unit_cost", "barcode", "prodata_code",
               "material_sku", "material_per_1000", "supplier", "active", "on_hand"]


def catalog_rows(db):
    """Products for export, filtered like the page: category, q (text in SKU / name / spec / barcode), all=1 for inactive too."""
    cat, q = request.args.get("category", "").strip(), request.args.get("q", "").strip().lower()
    where, args = [], []
    if request.args.get("all") != "1":
        where.append("p.active=1")
    if cat:
        where.append("p.category=?")
        args.append(cat)
    rows = db.execute(
        """SELECT p.*, m.sku AS material_sku, s.name AS supplier,
                  COALESCE((SELECT SUM(qty) FROM stock_balances WHERE product_id=p.id), 0) AS on_hand
           FROM products p LEFT JOIN products m ON m.id=p.material_id LEFT JOIN suppliers s ON s.id=p.supplier_id"""
        + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY p.category, p.sku", args).fetchall()
    if q:
        rows = [r for r in rows if q in " ".join(str(r[k] or "") for k in ("sku", "name", "spec", "barcode", "prodata_code")).lower()]
    return rows


@app.get("/api/export/products.csv")
def export_products_csv():
    """Same columns as the product import (plus active and on_hand, which the import ignores): edit and import back."""
    rows = [[r["sku"], r["name"], r["category"], r["spec"], r["unit"], r["kg_per_1000"] if r["kg_per_1000"] is not None else "",
             r["min_stock"], r["unit_cost"] if r["unit_cost"] is not None else "", r["barcode"] or "", r["prodata_code"] or "",
             r["material_sku"] or "", r["material_per_1000"] if r["material_per_1000"] is not None else "", r["supplier"] or "",
             1 if r["active"] else 0, round(r["on_hand"], 3)] for r in catalog_rows(get_db())]
    return csv_response(f"artikujt-{date.today().isoformat()}.csv", CATALOG_CSV, rows)


@app.get("/api/export/products.xlsx")
def export_products_xlsx():
    header = ["Shifra", "Emërtimi", "Kategoria", "Specifikimi", "Njësia", "Pesha / 1.000 copë (kg)", "Stoku minimal", "Në stok",
              "Kostoja për njësi (€)", "Kostoja standarde (€)", "Çmimi i shitjes (€)", "Barkodi", "Kodi Prodata", "Lënda e parë",
              "Lënda për 1.000", "Furnitori", "Aktiv"]
    rows = [[r["sku"], r["name"], r["category"], r["spec"], UNIT_SQ.get(r["unit"], r["unit"]), r["kg_per_1000"], r["min_stock"],
             round(r["on_hand"], 3), r["unit_cost"], r["standard_cost"], r["sell_price"], r["barcode"], r["prodata_code"],
             r["material_sku"], r["material_per_1000"], r["supplier"], bool(r["active"])] for r in catalog_rows(get_db())]
    widths = [18, 32, 14, 26, 8, 12, 12, 12, 12, 12, 12, 16, 14, 16, 12, 20, 8]
    return Response(xlsx.workbook("Artikujt", header, rows, widths),
                    mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename=artikujt-{date.today().isoformat()}.xlsx"})


@app.post("/api/import/products")
def import_products():
    """Columns: sku, name, category, spec, unit, min_stock, unit_cost, barcode, prodata_code,
    material_sku, material_per_1000. Existing SKUs are updated."""
    db = get_db()
    reader = read_csv(request.get_json(force=True))
    if "sku" not in reader.fieldnames or "name" not in reader.fieldnames:
        raise ApiError("CSV duhet të ketë së paku kolonat: sku, name")
    created = updated = 0
    errors = []
    rows = list(reader)
    db.execute("BEGIN IMMEDIATE")
    try:
        for i, row in enumerate(rows, start=2):
            try:
                old = db.execute("SELECT unit, kg_per_1000 FROM products WHERE sku=?", ((row.get("sku") or "").strip(),)).fetchone()
                f = product_fields(row, old["unit"] if old else None)
                if old and "kg_per_1000" not in reader.fieldnames:
                    f["kg_per_1000"] = old["kg_per_1000"]
                exists = old
                if exists:
                    old_cost = db.execute("SELECT id, unit_cost FROM products WHERE sku=?", (f["sku"],)).fetchone()
                    db.execute("""UPDATE products SET name=:name,category=:category,spec=:spec,unit=:unit,min_stock=:min_stock,
                                  unit_cost=:unit_cost,prodata_code=:prodata_code,barcode=:barcode,kg_per_1000=:kg_per_1000 WHERE sku=:sku""", f)
                    if f["unit_cost"] is not None and f["unit_cost"] != old_cost["unit_cost"]:
                        db.execute("INSERT INTO cost_history(product_id, cost, source) VALUES (?,?, 'import')", (old_cost["id"], f["unit_cost"]))
                    updated += 1
                else:
                    new_id = db.execute("""INSERT INTO products(sku,name,category,spec,unit,min_stock,unit_cost,prodata_code,barcode,kg_per_1000)
                                  VALUES (:sku,:name,:category,:spec,:unit,:min_stock,:unit_cost,:prodata_code,:barcode,:kg_per_1000)""", f).lastrowid
                    if f["unit_cost"] is not None:
                        db.execute("INSERT INTO cost_history(product_id, cost, source) VALUES (?,?, 'import')", (new_id, f["unit_cost"]))
                    created += 1
                if "supplier" in reader.fieldnames:
                    set_supplier(db, db.execute("SELECT id FROM products WHERE sku=?", (f["sku"],)).fetchone()["id"], row)
            except ApiError as e:
                errors.append(f"Rreshti {i}: {e.message}")
            except sqlite3.IntegrityError as e:
                errors.append(f"Rreshti {i}: {duplicate_message(e, f)}")
        if not errors and "material_sku" in reader.fieldnames:
            for i, row in enumerate(rows, start=2):
                try:
                    pid = db.execute("SELECT id FROM products WHERE sku=?", (text(row, "sku"),)).fetchone()["id"]
                    set_material(db, pid, row)
                except ApiError as e:
                    errors.append(f"Rreshti {i}: {e.message}")
        if not errors:
            audit(db, "import", None, "products", "CSV", created=created, updated=updated)
        db.execute("COMMIT" if not errors else "ROLLBACK")
    except Exception:
        db.execute("ROLLBACK")
        raise
    if errors:
        return jsonify(error="Asgjë nuk u importua. " + " | ".join(errors[:5])), 400
    return jsonify(created=created, updated=updated)


@app.post("/api/import/opening-stock")
def import_opening_stock():
    """Columns: sku, location, qty, lot (optional), date (optional, YYYY-MM-DD, e.g. 2025-12-31 for a year-end stock list).
    Books each row as an IN movement with reference OPENING."""
    db = get_db()
    d = request.get_json(force=True)
    operator = g.user["username"]
    reader = read_csv(d)
    if not {"sku", "location", "qty"} <= set(reader.fieldnames):
        raise ApiError("CSV duhet të ketë kolonat: sku, location, qty (lot është opsional)")
    count = 0
    errors = []
    db.execute("BEGIN IMMEDIATE")
    try:
        for i, row in enumerate(reader, start=2):
            try:
                sku, loc_name = (row.get("sku") or "").strip(), (row.get("location") or "").strip()
                p = db.execute("SELECT id FROM products WHERE sku=? AND active=1", (sku,)).fetchone()
                if not p:
                    raise ApiError(f"shifër e panjohur '{sku}'")
                if not loc_name:
                    raise ApiError("lokacioni është bosh")
                qty = num(row.get("qty"), "qty", 0.001)
                check_whole(db, p["id"], qty, "qty")
                loc = db.execute("SELECT id FROM locations WHERE name=?", (loc_name,)).fetchone()
                loc_id = loc["id"] if loc else db.execute("INSERT INTO locations(name) VALUES (?)", (loc_name,)).lastrowid
                cost = receipt_cost(db, p["id"], qty, num(row.get("unit_cost"), "unit_cost", 0, required=False, places=6), "opening")
                mid = insert_movement(db, p["id"], loc_id, "IN", qty, (row.get("lot") or "").strip(), "OPENING", "Stoku fillestar", operator,
                                      unit_cost=cost)
                when = (row.get("date") or "").strip()
                if when:
                    try:
                        day = date.fromisoformat(when)
                    except ValueError:
                        raise ApiError(f"data '{when}' duhet të jetë si 2025-12-31")
                    if day > date.today():
                        raise ApiError(f"data '{when}' është në të ardhmen")
                    db.execute("UPDATE movements SET created_at=? WHERE id=?", (f"{day.isoformat()} 23:59:00", mid))
                count += 1
            except ApiError as e:
                errors.append(f"Rreshti {i}: {e.message}")
        if not errors:
            audit(db, "import", None, "opening-stock", "CSV", rows=count)
        db.execute("COMMIT" if not errors else "ROLLBACK")
    except Exception:
        db.execute("ROLLBACK")
        raise
    if errors:
        return jsonify(error="Asgjë nuk u importua. " + " | ".join(errors[:5])), 400
    return jsonify(imported=count)


# ---------------------------------------------------------------- suppliers
def supplier_fields(d):
    lead = num(d.get("lead_days"), "Koha e furnizimit", 0, required=False, places=0)
    return {"name": text(d, "name", required=True), "contact": text(d, "contact"), "phone": text(d, "phone"),
            "email": text(d, "email"), "note": text(d, "note"), "lead_days": int(lead) if lead is not None else None}


def supplier_lead_times(db):
    """{supplier_id: {days, source, avg, max, n}}: the real average delivery time (order date to full receipt) once a
    supplier has delivered orders in full, else the lead time typed in for it. Used by the reorder advice."""
    actual = {}
    for r in db.execute(
            """SELECT po.supplier_id, julianday(MAX(date(m.created_at))) - julianday(po.order_date) AS days
               FROM purchase_orders po JOIN po_lines pl ON pl.po_id=po.id JOIN movements m ON m.po_line_id=pl.id
               WHERE po.status='received' AND po.order_date IS NOT NULL AND m.qty > 0 AND m.reversal_of IS NULL
               GROUP BY po.id"""):
        actual.setdefault(r["supplier_id"], []).append(max(r["days"], 0))
    out = {}
    for s_ in db.execute("SELECT id, lead_days FROM suppliers"):
        ds = actual.get(s_["id"])
        if ds:
            avg = sum(ds) / len(ds)
            out[s_["id"]] = {"days": max(1, math.ceil(avg)), "source": "actual", "avg": round(avg, 1), "max": round(max(ds)), "n": len(ds),
                             "sd": round(statistics.pstdev(ds), 1) if len(ds) >= 3 else None}   # spread: safety stock
        elif s_["lead_days"]:
            out[s_["id"]] = {"days": s_["lead_days"], "source": "supplier", "avg": None, "max": None, "n": 0}
    return out


@app.get("/api/suppliers")
def list_suppliers():
    """Every supplier with its open orders, its products and the lead time it really delivers in."""
    db = get_db()
    rows = db.execute(
        """SELECT s.*,
             (SELECT COUNT(*) FROM purchase_orders po WHERE po.supplier_id=s.id AND po.status IN ('ordered','partial')) AS open_orders,
             (SELECT COUNT(*) FROM products p WHERE p.supplier_id=s.id AND p.active=1) AS products
           FROM suppliers s ORDER BY s.name""").fetchall()
    leads = supplier_lead_times(db)
    out = []
    for r in rows:
        lt = leads.get(r["id"]) or {}
        out.append({**dict(r), "actual_lead_days": lt.get("avg"), "actual_lead_max": lt.get("max"), "deliveries": lt.get("n", 0),
                    "lead_used": lt.get("days"), "lead_sd": lt.get("sd")})
    return jsonify(out)


@app.post("/api/suppliers")
def create_supplier():
    f = supplier_fields(request.get_json(force=True) or {})
    try:
        cur = get_db().execute("INSERT INTO suppliers(name, contact, phone, email, note, lead_days) VALUES (:name,:contact,:phone,:email,:note,:lead_days)", f)
    except sqlite3.IntegrityError:
        raise ApiError(f"Furnitori '{f['name']}' ekziston", 409)
    audit(get_db(), "supplier", cur.lastrowid, "create", f["name"])
    return jsonify(id=cur.lastrowid), 201


@app.put("/api/suppliers/<int:sid>")
def update_supplier(sid):
    d = request.get_json(force=True) or {}
    f = {**supplier_fields(d), "id": sid, "active": 1 if d.get("active", True) else 0}
    before = get_db().execute("SELECT * FROM suppliers WHERE id=?", (sid,)).fetchone()
    try:
        cur = get_db().execute("""UPDATE suppliers SET name=:name, contact=:contact, phone=:phone, email=:email, note=:note,
                                  lead_days=:lead_days, active=:active WHERE id=:id""", f)
    except sqlite3.IntegrityError:
        raise ApiError(f"Furnitori '{f['name']}' ekziston", 409)
    if cur.rowcount == 0:
        raise ApiError("Furnitori nuk u gjet", 404)
    changes = diff(dict(before), f, ("name", "contact", "phone", "email", "note", "lead_days", "active"))
    if changes:
        audit(get_db(), "supplier", sid, "update", f["name"], **changes)
    return jsonify(ok=True)


# ---------------------------------------------------------------- purchase orders
# draft -> ordered (sent to the supplier) -> partial -> received. An order that will not be delivered in full
# can be closed; one with nothing received can be cancelled. Only ordered / partial orders count as "on order".
PO_OPEN = ("ordered", "partial")


def refresh_po_status(db, po_id):
    """Set ordered / partial / received from what has actually been booked in."""
    po = db.execute("SELECT status FROM purchase_orders WHERE id=?", (po_id,)).fetchone()
    if not po or po["status"] not in ("ordered", "partial", "received"):
        return
    lines = db.execute(f"SELECT pl.qty, {LINE_RECEIVED} AS rec FROM po_lines pl WHERE pl.po_id=?", (po_id,)).fetchall()
    if lines and all(l["rec"] >= l["qty"] - 1e-9 for l in lines):
        status = "received"
    elif any(l["rec"] > 1e-9 for l in lines):
        status = "partial"
    else:
        status = "ordered"
    db.execute("UPDATE purchase_orders SET status=? WHERE id=?", (status, po_id))


def po_lines_payload(db, d):
    lines = d.get("lines")
    if not isinstance(lines, list) or not lines:
        raise ApiError("Shtoni së paku një artikull në porosi")
    out, seen = [], set()
    for i, l in enumerate(lines, start=1):
        if not isinstance(l, dict):
            raise ApiError(f"Rreshti {i} është i pavlefshëm")
        p = require_product(db, l.get("product_id"))
        if p["id"] in seen:
            raise ApiError(f"{p['sku']} është dy herë në porosi - bashkojini në një rresht")
        seen.add(p["id"])
        qty = num(l.get("qty"), f"Sasia ({p['sku']})", 0.001)
        check_whole(db, p["id"], qty, f"Sasia ({p['sku']})")
        cost = num(l.get("unit_cost"), f"Çmimi ({p['sku']})", 0, required=False, places=6)
        out.append((p["id"], qty, cost))
    return out


def po_dict(db, po_id):
    po = db.execute("""SELECT po.*, s.name AS supplier FROM purchase_orders po JOIN suppliers s ON s.id=po.supplier_id
                       WHERE po.id=?""", (po_id,)).fetchone()
    if not po:
        raise ApiError("Porosia nuk u gjet", 404)
    lines = [dict(r) for r in db.execute(
        f"""SELECT pl.id, pl.product_id, pl.qty, pl.unit_cost, p.sku, p.name, p.unit, p.kg_per_1000, ROUND({LINE_RECEIVED}, 3) AS received
            FROM po_lines pl JOIN products p ON p.id=pl.product_id WHERE pl.po_id=? ORDER BY pl.id""", (po_id,))]
    for l in lines:
        l["remaining"] = round(max(l["qty"] - l["received"], 0), 3)
    receipts = [dict(r) for r in db.execute(
        MOVEMENT_SELECT + " WHERE m.po_line_id IN (SELECT id FROM po_lines WHERE po_id=?) ORDER BY m.id", (po_id,))]
    return {**dict(po), "lines": lines, "receipts": receipts,
            "value": round(sum(l["qty"] * (l["unit_cost"] or 0) for l in lines), 2)}


@app.get("/api/purchase-orders")
def list_purchase_orders():
    db = get_db()
    status = request.args.get("status", "").strip()
    where = "WHERE po.status IN ('draft','ordered','partial')" if status == "open" else ("WHERE po.status=?" if status else "")
    rows = db.execute(
        f"""SELECT po.*, s.name AS supplier, COUNT(pl.id) AS lines,
              ROUND(SUM(pl.qty * COALESCE(pl.unit_cost, 0)), 2) AS value,
              SUM(pl.qty) AS qty_total, SUM(MIN({LINE_RECEIVED}, pl.qty)) AS qty_received
            FROM purchase_orders po JOIN suppliers s ON s.id=po.supplier_id LEFT JOIN po_lines pl ON pl.po_id=po.id
            {where} GROUP BY po.id ORDER BY po.id DESC LIMIT 500""", (status,) if status and status != "open" else ()).fetchall()
    today = date.today().isoformat()
    out = []
    for r in rows:
        d = dict(r)
        d["received_pct"] = round(100 * (r["qty_received"] or 0) / r["qty_total"]) if r["qty_total"] else 0
        d["late"] = bool(r["status"] in PO_OPEN and r["expected_date"] and r["expected_date"] < today)
        out.append(d)
    return jsonify(out)


@app.get("/api/purchase-orders/<int:po_id>")
def get_purchase_order(po_id):
    return jsonify(po_dict(get_db(), po_id))


def po_dates(d):
    exp = text(d, "expected_date")
    if exp:
        try:
            date.fromisoformat(exp)
        except ValueError:
            raise ApiError("Data e pritur duhet të jetë si 2026-01-31")
    return exp or None


@app.post("/api/purchase-orders")
def create_purchase_order():
    """Admin only. Body: supplier_id, lines [{product_id, qty, unit_cost}], expected_date, note, send (true = ordered)."""
    db = get_db()
    d = request.get_json(force=True) or {}
    key = request_key(d)
    db.execute("BEGIN IMMEDIATE")
    try:
        done = replay(db, key)
        if done is not None:
            db.execute("ROLLBACK")
            return done
        sup = db.execute("SELECT id, active FROM suppliers WHERE id=?", (d.get("supplier_id"),)).fetchone()
        if not sup:
            raise ApiError("Zgjidhni furnitorin")
        if not sup["active"]:
            raise ApiError("Furnitori është joaktiv")
        lines = po_lines_payload(db, d)
        year = date.today().year
        last = db.execute("SELECT number FROM purchase_orders WHERE number LIKE ? ORDER BY id DESC LIMIT 1", (f"PO-{year}-%",)).fetchone()
        number = f"PO-{year}-{(int(last['number'].rsplit('-', 1)[1]) + 1) if last else 1:04d}"
        send = d.get("send") is True
        cur = db.execute("""INSERT INTO purchase_orders(number, supplier_id, status, order_date, expected_date, note, created_by)
                            VALUES (?,?,?,?,?,?,?)""",
                         (number, sup["id"], "ordered" if send else "draft", date.today().isoformat() if send else None,
                          po_dates(d), text(d, "note"), g.user["username"]))
        db.executemany("INSERT INTO po_lines(po_id, product_id, qty, unit_cost) VALUES (?,?,?,?)", [(cur.lastrowid, *l) for l in lines])
        audit(db, "purchase_order", cur.lastrowid, "create", number, supplier_id=sup["id"], lines=len(lines), sent=send)
        resp = remember(db, key, 201, {"id": cur.lastrowid, "number": number})
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return resp


@app.put("/api/purchase-orders/<int:po_id>")
def update_purchase_order(po_id):
    """Admin only. Change supplier, lines, dates and note while nothing has been received yet."""
    db = get_db()
    d = request.get_json(force=True) or {}
    db.execute("BEGIN IMMEDIATE")
    try:
        po = db.execute("SELECT * FROM purchase_orders WHERE id=?", (po_id,)).fetchone()
        if not po:
            raise ApiError("Porosia nuk u gjet", 404)
        if po["status"] not in ("draft", "ordered"):
            raise ApiError("Kjo porosi nuk mund të ndryshohet më")
        if db.execute("SELECT 1 FROM movements m JOIN po_lines pl ON pl.id=m.po_line_id WHERE pl.po_id=? LIMIT 1", (po_id,)).fetchone():
            raise ApiError("Në këtë porosi është pranuar mall - nuk mund të ndryshohet më")
        sup = db.execute("SELECT id FROM suppliers WHERE id=?", (d.get("supplier_id", po["supplier_id"]),)).fetchone()
        if not sup:
            raise ApiError("Zgjidhni furnitorin")
        lines = po_lines_payload(db, d)
        db.execute("UPDATE purchase_orders SET supplier_id=?, expected_date=?, note=? WHERE id=?",
                   (sup["id"], po_dates(d), text(d, "note"), po_id))
        db.execute("DELETE FROM po_lines WHERE po_id=?", (po_id,))
        db.executemany("INSERT INTO po_lines(po_id, product_id, qty, unit_cost) VALUES (?,?,?,?)", [(po_id, *l) for l in lines])
        audit(db, "purchase_order", po_id, "update", po["number"], lines=len(lines))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(ok=True)


@app.post("/api/purchase-orders/<int:po_id>/status")
def set_purchase_order_status(po_id):
    """Admin only. ordered (send a draft), closed (stop waiting for the rest), cancelled (nothing received)."""
    db = get_db()
    new = text(request.get_json(force=True) or {}, "status")
    db.execute("BEGIN IMMEDIATE")
    try:
        po = db.execute("SELECT status, number FROM purchase_orders WHERE id=?", (po_id,)).fetchone()
        if not po:
            raise ApiError("Porosia nuk u gjet", 404)
        cur = po["status"]
        received = db.execute("SELECT 1 FROM movements m JOIN po_lines pl ON pl.id=m.po_line_id WHERE pl.po_id=? LIMIT 1", (po_id,)).fetchone()
        if new == "ordered" and cur == "draft":
            db.execute("UPDATE purchase_orders SET status='ordered', order_date=? WHERE id=?", (date.today().isoformat(), po_id))
        elif new == "closed" and cur == "partial":
            db.execute("UPDATE purchase_orders SET status='closed' WHERE id=?", (po_id,))
        elif new == "cancelled" and cur in ("draft", "ordered") and not received:
            db.execute("UPDATE purchase_orders SET status='cancelled' WHERE id=?", (po_id,))
        else:
            raise ApiError("Ky ndryshim i statusit nuk lejohet për këtë porosi")
        audit(db, "purchase_order", po_id, "status", po["number"], status=[cur, new])
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(ok=True)


@app.post("/api/purchase-orders/<int:po_id>/receive")
def receive_purchase_order(po_id):
    """Staff and admin. Books goods in against the order. Body: location_id, reference (delivery note),
    lines [{line_id, qty, lot}], client_id. More than ordered is allowed (suppliers deliver over), and shown."""
    db = get_db()
    d = request.get_json(force=True) or {}
    key = request_key(d)
    delivery = text(d, "reference")
    db.execute("BEGIN IMMEDIATE")
    try:
        done = replay(db, key)
        if done is not None:
            db.execute("ROLLBACK")
            return done
        po = db.execute("SELECT * FROM purchase_orders WHERE id=?", (po_id,)).fetchone()
        if not po:
            raise ApiError("Porosia nuk u gjet", 404)
        if po["status"] not in PO_OPEN:
            raise ApiError("Mund të pranohet mall vetëm në porosi të dërguara që nuk janë mbyllur")
        lid = d.get("location_id")
        require_location(db, lid)
        own = {r["id"]: r for r in db.execute("SELECT * FROM po_lines WHERE po_id=?", (po_id,))}
        lines = d.get("lines") if isinstance(d.get("lines"), list) else []
        reference = po["number"] + (f" / {delivery}" if delivery else "")
        booked = 0
        for l in lines:
            if not isinstance(l, dict) or l.get("qty") in (None, "", 0, "0"):
                continue
            try:
                line = own.get(int(l.get("line_id")))
            except (TypeError, ValueError):
                line = None
            if not line:
                raise ApiError("Rreshti nuk i përket kësaj porosie")
            p = require_product(db, line["product_id"])
            qty = num(l.get("qty"), f"Sasia ({p['sku']})", 0)
            if qty == 0:
                continue
            check_whole(db, p["id"], qty, f"Sasia ({p['sku']})")
            cost = receipt_cost(db, p["id"], qty, line["unit_cost"], f"PO {po['number']}")
            insert_movement(db, p["id"], lid, "IN", qty, text(l, "lot"), reference, text(d, "note"), g.user["username"],
                            unit_cost=cost, po_line_id=line["id"])
            booked += 1
        if not booked:
            raise ApiError("Shkruani sasinë e pranuar për së paku një artikull")
        refresh_po_status(db, po_id)
        status = db.execute("SELECT status FROM purchase_orders WHERE id=?", (po_id,)).fetchone()["status"]
        resp = remember(db, key, 201, {"ok": True, "lines": booked, "status": status})
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return resp


# ---------------------------------------------------------------- sales orders and delivery notes (fletëdërgesa)
# An admin takes the customer's order; staff deliver it from stock (lot by lot, oldest first), which books the issues
# and makes a numbered delivery note. Invoicing, VAT books and fiscalization stay in the accounting software (Pro-Data):
# delivered but not yet invoiced notes are exported for it and then marked as invoiced.
SO_OPEN = ("confirmed", "partial")
LINE_DELIVERED = "(SELECT COALESCE(-SUM(m.qty), 0) FROM movements m WHERE m.so_line_id=sl.id)"


def next_number(db, table, prefix):
    year = date.today().year
    last = db.execute(f"SELECT number FROM {table} WHERE number LIKE ? ORDER BY id DESC LIMIT 1", (f"{prefix}-{year}-%",)).fetchone()
    return f"{prefix}-{year}-{(int(last['number'].rsplit('-', 1)[1]) + 1) if last else 1:04d}"


def approved_prices(db):
    return {r["product_id"]: r["price"] for r in db.execute("SELECT product_id, price FROM price_proposals WHERE status='approved'")}


def reserved_by_orders(db, exclude_so=None, product_id=None):
    """Per product: what open (confirmed, partly delivered) sales orders still have to deliver - reserved stock."""
    return {r[0]: round(r[1], 3) for r in db.execute(
        f"""SELECT sl.product_id, SUM(MAX(sl.qty - {LINE_DELIVERED}, 0)) FROM so_lines sl
            JOIN sales_orders so ON so.id=sl.so_id AND so.status IN ('confirmed','partial')
            WHERE so.id != ? AND (? IS NULL OR sl.product_id = ?) GROUP BY sl.product_id""", (exclude_so or 0, product_id, product_id))
        if r[1] > 0.0005}


def check_reserved(db, pid, qty, d):
    """A manual issue that would leave less than open customer orders still need: ask first (confirm_reserved: true)."""
    if d.get("confirm_reserved") is True:
        return
    reserved = reserved_by_orders(db, product_id=pid).get(pid, 0)
    if not reserved:
        return
    total = round(product_on_hand(db, pid), 3)
    if total - qty < reserved - 1e-9:
        sku = db.execute("SELECT sku FROM products WHERE id=?", (pid,)).fetchone()["sku"]
        err = ApiError(f"{reserved:g} {sku} janë të rezervuara për porosi klientësh të hapura. Pas kësaj daljeje mbeten "
                       f"{total - qty:g} në stok, {reserved - (total - qty):g} më pak se sa duhen për porositë.", 409)
        err.extra = {"reserved": reserved, "free": round(total - reserved, 3)}
        raise err


def refresh_so_status(db, so_id):
    so = db.execute("SELECT status FROM sales_orders WHERE id=?", (so_id,)).fetchone()
    if not so or so["status"] not in ("confirmed", "partial", "delivered"):
        return
    lines = db.execute(f"SELECT sl.qty, {LINE_DELIVERED} AS dlv FROM so_lines sl WHERE sl.so_id=?", (so_id,)).fetchall()
    if lines and all(l["dlv"] >= l["qty"] - 1e-9 for l in lines):
        status = "delivered"
    elif any(l["dlv"] > 1e-9 for l in lines):
        status = "partial"
    else:
        status = "confirmed"
    db.execute("UPDATE sales_orders SET status=? WHERE id=?", (status, so_id))


def so_customer(db, d):
    if d.get("customer_id"):
        c = db.execute("SELECT id, active FROM customers WHERE id=?", (d.get("customer_id"),)).fetchone()
        if not c:
            raise ApiError("Klienti nuk u gjet")
        return c["id"]
    cid = customer_id(db, text(d, "customer"))
    if not cid:
        raise ApiError("Zgjidhni ose shkruani klientin")
    return cid


def so_lines_payload(db, d):
    lines = d.get("lines")
    if not isinstance(lines, list) or not lines:
        raise ApiError("Shtoni së paku një artikull në porosi")
    prices, default_vat = approved_prices(db), float(get_setting(db, "default_vat") or 18)
    out = []
    for i, l in enumerate(lines, start=1):
        if not isinstance(l, dict):
            raise ApiError(f"Rreshti {i} është i pavlefshëm")
        p = require_product(db, l.get("product_id"))
        qty = num(l.get("qty"), f"Sasia ({p['sku']})", 0.001)
        check_whole(db, p["id"], qty, f"Sasia ({p['sku']})")
        price = num(l.get("unit_price"), f"Çmimi ({p['sku']})", 0, required=False, places=8)
        if price is None:
            price = prices.get(p["id"])
        vat = num(l.get("vat_rate"), f"TVSH ({p['sku']})", 0, required=False, places=2)
        vat = default_vat if vat is None else vat
        if vat not in VAT_RATES:
            raise ApiError(f"TVSH ({p['sku']}) duhet të jetë 0, 8 ose 18%")
        out.append((p["id"], qty, price, vat, text(l, "customer_part")[:60]))
    return out


def so_dates(d):
    due = text(d, "due_date")
    if due:
        try:
            date.fromisoformat(due)
        except ValueError:
            raise ApiError("Data e dorëzimit duhet të jetë si 2026-01-31")
    return due or None


def money_lines(qty, price, vat):
    net = round(qty * (price or 0), 2)
    tax = round(net * vat / 100, 2)
    return net, tax


def so_dict(db, so_id):
    so = db.execute("""SELECT so.*, c.name AS customer, c.nui, c.vat_no, c.address FROM sales_orders so
                       JOIN customers c ON c.id=so.customer_id WHERE so.id=?""", (so_id,)).fetchone()
    if not so:
        raise ApiError("Porosia nuk u gjet", 404)
    reserved = reserved_by_orders(db, exclude_so=so_id)
    lines = [dict(r) for r in db.execute(
        f"""SELECT sl.id, sl.product_id, sl.qty, sl.unit_price, sl.vat_rate, sl.customer_part, p.sku, p.name, p.unit, p.kg_per_1000,
                   ROUND({LINE_DELIVERED}, 3) AS delivered
            FROM so_lines sl JOIN products p ON p.id=sl.product_id WHERE sl.so_id=? ORDER BY sl.id""", (so_id,))]
    open_ = so["status"] in SO_OPEN
    net = tax = 0
    for l in lines:
        l["remaining"] = round(max(l["qty"] - l["delivered"], 0), 3)
        l["on_hand"] = round(product_on_hand(db, l["product_id"]), 3)
        l["reserved_other"] = round(reserved.get(l["product_id"], 0), 3)
        l["free"] = round(l["on_hand"] - l["reserved_other"], 3)
        n, t = money_lines(l["qty"], l["unit_price"], l["vat_rate"])
        l["net"], l["vat"] = n, t
        net, tax = net + n, tax + t
        if open_:                              # where to pick from: oldest lot first
            l["lots"] = [dict(r) for r in db.execute(
                """SELECT b.location_id, lo.name AS location, b.lot, ROUND(b.qty, 3) AS qty,
                          (SELECT MIN(created_at) FROM movements m WHERE m.product_id=b.product_id AND m.location_id=b.location_id
                                                                   AND m.lot=b.lot AND m.qty > 0) AS first_in,
                          (SELECT COUNT(*) FROM lot_files f WHERE f.lot = b.lot AND b.lot != '') AS certificates,
                          (SELECT status FROM lot_status s WHERE s.product_id=b.product_id AND s.lot=b.lot AND b.lot != '') AS qc
                   FROM stock_balances b JOIN locations lo ON lo.id=b.location_id
                   WHERE b.product_id=? AND b.qty > 0.0005 ORDER BY first_in, b.lot""", (l["product_id"],))]
    deliveries = [dict(r) for r in db.execute(
        """SELECT d.id, d.number, d.created_at, d.created_by, d.invoiced_at, d.invoice_ref,
                  (SELECT COUNT(*) FROM movements m WHERE m.delivery_id=d.id AND m.reversal_of IS NULL) AS lines
           FROM deliveries d WHERE d.so_id=? ORDER BY d.id""", (so_id,))]
    return {**dict(so), "lines": lines, "deliveries": deliveries,
            "net": round(net, 2), "vat": round(tax, 2), "total": round(net + tax, 2),
            "late": bool(open_ and so["due_date"] and so["due_date"] < date.today().isoformat())}


@app.get("/api/sales-orders")
def list_sales_orders():
    db = get_db()
    status = request.args.get("status", "").strip()
    where = "WHERE so.status IN ('draft','confirmed','partial')" if status == "open" else ("WHERE so.status=?" if status else "")
    rows = db.execute(
        f"""SELECT so.*, c.name AS customer, COUNT(sl.id) AS lines,
              ROUND(SUM(sl.qty * COALESCE(sl.unit_price, 0)), 2) AS net,
              SUM(sl.qty) AS qty_total, SUM(MIN({LINE_DELIVERED}, sl.qty)) AS qty_delivered
            FROM sales_orders so JOIN customers c ON c.id=so.customer_id LEFT JOIN so_lines sl ON sl.so_id=so.id
            {where} GROUP BY so.id ORDER BY so.id DESC LIMIT 500""", (status,) if status and status != "open" else ()).fetchall()
    today = date.today().isoformat()
    out = []
    for r in rows:
        d = dict(r)
        d["delivered_pct"] = round(100 * (r["qty_delivered"] or 0) / r["qty_total"]) if r["qty_total"] else 0
        d["late"] = bool(r["status"] in SO_OPEN and r["due_date"] and r["due_date"] < today)
        out.append(d)
    return jsonify(out)


@app.get("/api/sales-orders/<int:so_id>")
def get_sales_order(so_id):
    return jsonify(so_dict(get_db(), so_id))


@app.get("/api/sales-prices")
def sales_prices():
    """Approved selling price per product (per unit) and the default VAT, to prefill order lines."""
    db = get_db()
    return jsonify(prices=approved_prices(db), default_vat=float(get_setting(db, "default_vat") or 18), vat_rates=VAT_RATES)


@app.post("/api/sales-orders")
def create_sales_order():
    """Admin only. Body: customer_id or customer (name, new ones are added), customer_ref (their order number),
    lines [{product_id, qty, unit_price, vat_rate, customer_part}], due_date, note, confirm (true = confirmed), client_id."""
    db = get_db()
    d = request.get_json(force=True) or {}
    key = request_key(d)
    db.execute("BEGIN IMMEDIATE")
    try:
        done = replay(db, key)
        if done is not None:
            db.execute("ROLLBACK")
            return done
        cust = so_customer(db, d)
        lines = so_lines_payload(db, d)
        number = next_number(db, "sales_orders", "SO")
        confirm = d.get("confirm") is True
        cur = db.execute("""INSERT INTO sales_orders(number, customer_id, customer_ref, status, order_date, due_date, note, created_by)
                            VALUES (?,?,?,?,?,?,?,?)""",
                         (number, cust, text(d, "customer_ref")[:60], "confirmed" if confirm else "draft", date.today().isoformat(),
                          so_dates(d), text(d, "note"), g.user["username"]))
        db.executemany("INSERT INTO so_lines(so_id, product_id, qty, unit_price, vat_rate, customer_part) VALUES (?,?,?,?,?,?)",
                       [(cur.lastrowid, *l) for l in lines])
        audit(db, "sales_order", cur.lastrowid, "create", number, customer_id=cust, lines=len(lines), confirmed=confirm)
        resp = remember(db, key, 201, {"id": cur.lastrowid, "number": number})
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return resp


@app.put("/api/sales-orders/<int:so_id>")
def update_sales_order(so_id):
    """Admin only. Change customer, lines, dates and note while nothing has been delivered."""
    db = get_db()
    d = request.get_json(force=True) or {}
    db.execute("BEGIN IMMEDIATE")
    try:
        so = db.execute("SELECT * FROM sales_orders WHERE id=?", (so_id,)).fetchone()
        if not so:
            raise ApiError("Porosia nuk u gjet", 404)
        if so["status"] not in ("draft", "confirmed"):
            raise ApiError("Kjo porosi nuk mund të ndryshohet më")
        if db.execute("SELECT 1 FROM movements m JOIN so_lines sl ON sl.id=m.so_line_id WHERE sl.so_id=? LIMIT 1", (so_id,)).fetchone():
            raise ApiError("Nga kjo porosi është dërguar mall - nuk mund të ndryshohet më")
        cust = so_customer(db, d) if (d.get("customer_id") or d.get("customer")) else so["customer_id"]
        lines = so_lines_payload(db, d)
        db.execute("UPDATE sales_orders SET customer_id=?, customer_ref=?, due_date=?, note=? WHERE id=?",
                   (cust, text(d, "customer_ref")[:60], so_dates(d), text(d, "note"), so_id))
        db.execute("DELETE FROM so_lines WHERE so_id=?", (so_id,))
        db.executemany("INSERT INTO so_lines(so_id, product_id, qty, unit_price, vat_rate, customer_part) VALUES (?,?,?,?,?,?)",
                       [(so_id, *l) for l in lines])
        audit(db, "sales_order", so_id, "update", so["number"], lines=len(lines))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(ok=True)


@app.post("/api/sales-orders/<int:so_id>/status")
def set_sales_order_status(so_id):
    """Admin only. confirmed (from a draft), closed (stop delivering the rest), cancelled (nothing delivered)."""
    db = get_db()
    new = text(request.get_json(force=True) or {}, "status")
    db.execute("BEGIN IMMEDIATE")
    try:
        so = db.execute("SELECT status, number FROM sales_orders WHERE id=?", (so_id,)).fetchone()
        if not so:
            raise ApiError("Porosia nuk u gjet", 404)
        cur = so["status"]
        delivered = db.execute("SELECT 1 FROM movements m JOIN so_lines sl ON sl.id=m.so_line_id WHERE sl.so_id=? LIMIT 1", (so_id,)).fetchone()
        if new == "confirmed" and cur == "draft":
            db.execute("UPDATE sales_orders SET status='confirmed' WHERE id=?", (so_id,))
        elif new == "closed" and cur == "partial":
            db.execute("UPDATE sales_orders SET status='closed' WHERE id=?", (so_id,))
        elif new == "cancelled" and cur in ("draft", "confirmed") and not delivered:
            db.execute("UPDATE sales_orders SET status='cancelled' WHERE id=?", (so_id,))
        else:
            raise ApiError("Ky ndryshim i statusit nuk lejohet për këtë porosi")
        audit(db, "sales_order", so_id, "status", so["number"], status=[cur, new])
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(ok=True)


@app.post("/api/sales-orders/<int:so_id>/deliver")
def deliver_sales_order(so_id):
    """Staff and admin. Takes the goods out of stock and makes a delivery note.
    Body: picks [{line_id, location_id, lot, qty}] (a line can be picked from several lots), vehicle, note, client_id."""
    db = get_db()
    d = request.get_json(force=True) or {}
    key = request_key(d)
    db.execute("BEGIN IMMEDIATE")
    try:
        done = replay(db, key)
        if done is not None:
            db.execute("ROLLBACK")
            return done
        so = db.execute("SELECT * FROM sales_orders WHERE id=?", (so_id,)).fetchone()
        if not so:
            raise ApiError("Porosia nuk u gjet", 404)
        if so["status"] not in SO_OPEN:
            raise ApiError("Mund të dërgohet mall vetëm nga porosi të konfirmuara që nuk janë mbyllur")
        own = {r["id"]: r for r in db.execute("SELECT * FROM so_lines WHERE so_id=?", (so_id,))}
        picks = []
        for pk in d.get("picks") if isinstance(d.get("picks"), list) else []:
            if not isinstance(pk, dict) or pk.get("qty") in (None, "", 0, "0"):
                continue
            try:
                line = own.get(int(pk.get("line_id")))
            except (TypeError, ValueError):
                line = None
            if not line:
                raise ApiError("Rreshti nuk i përket kësaj porosie")
            p = require_product(db, line["product_id"])
            qty = num(pk.get("qty"), f"Sasia ({p['sku']})", 0)
            if qty == 0:
                continue
            check_whole(db, p["id"], qty, f"Sasia ({p['sku']})")
            lid = pk.get("location_id")
            loc = require_location(db, lid)
            picks.append((line, p, lid, loc, text(pk, "lot"), qty))
        if not picks:
            raise ApiError("Shkruani sasinë që dërgohet për së paku një artikull")
        need = {}
        for line, p, lid, loc, lot, qty in picks:   # several picks from the same lot are checked together
            need[(p["id"], lid, lot)] = need.get((p["id"], lid, lot), 0) + qty
        for (pid, lid, lot), qty in need.items():
            have = available(db, pid, lid, lot)
            if qty > have + 1e-9:
                p = db.execute("SELECT sku, unit FROM products WHERE id=?", (pid,)).fetchone()
                where = db.execute("SELECT name FROM locations WHERE id=?", (lid,)).fetchone()["name"]
                raise ApiError(f"{p['sku']}: në {where}{' (loti ' + lot + ')' if lot else ''} ka vetëm {have:g} - nuk mund të dalin {qty:g}")
        number = next_number(db, "deliveries", "DN")
        cur = db.execute("INSERT INTO deliveries(number, so_id, customer_id, vehicle, note, created_by) VALUES (?,?,?,?,?,?)",
                         (number, so_id, so["customer_id"], text(d, "vehicle")[:60], text(d, "note"), g.user["username"]))
        did = cur.lastrowid
        reference = f"{number} / {so['number']}" + (f" / {so['customer_ref']}" if so["customer_ref"] else "")
        for line, p, lid, loc, lot, qty in picks:
            insert_movement(db, p["id"], lid, "OUT", -qty, lot, reference, text(d, "note"), g.user["username"],
                            customer=so["customer_id"], so_line_id=line["id"], delivery_id=did)
        refresh_so_status(db, so_id)
        status = db.execute("SELECT status FROM sales_orders WHERE id=?", (so_id,)).fetchone()["status"]
        audit(db, "delivery", did, "create", number, sales_order=so["number"], lines=len(picks))
        resp = remember(db, key, 201, {"id": did, "number": number, "status": status})
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return resp


def delivery_dict(db, did):
    dn = db.execute("""SELECT d.*, so.number AS so_number, so.customer_ref, c.name AS customer, c.nui, c.vat_no, c.address, c.phone
                       FROM deliveries d JOIN customers c ON c.id=d.customer_id LEFT JOIN sales_orders so ON so.id=d.so_id
                       WHERE d.id=?""", (did,)).fetchone()
    if not dn:
        raise ApiError("Fletëdërgesa nuk u gjet", 404)
    rows = db.execute(
        """SELECT m.so_line_id, m.product_id, m.lot, -SUM(m.qty) AS qty, p.sku, p.name, p.unit, p.kg_per_1000, p.prodata_code,
                  sl.unit_price, sl.vat_rate, sl.customer_part,
                  (SELECT COUNT(*) FROM lot_files f WHERE f.lot = m.lot AND m.lot != '') AS certificates
           FROM movements m JOIN products p ON p.id=m.product_id LEFT JOIN so_lines sl ON sl.id=m.so_line_id
           WHERE m.delivery_id=? GROUP BY m.so_line_id, m.product_id, m.lot HAVING ABS(SUM(m.qty)) > 0.0005
           ORDER BY MIN(m.id)""", (did,)).fetchall()
    lines, by_line = [], {}
    for r in rows:                             # one line per order line, with its lots
        k = (r["so_line_id"], r["product_id"])
        if k not in by_line:
            by_line[k] = {**{f: r[f] for f in ("product_id", "sku", "name", "unit", "kg_per_1000", "prodata_code", "unit_price",
                                                 "vat_rate", "customer_part")}, "qty": 0, "lots": []}
            lines.append(by_line[k])
        by_line[k]["qty"] = round(by_line[k]["qty"] + r["qty"], 3)
        by_line[k]["lots"].append({"lot": r["lot"], "qty": round(r["qty"], 3), "certificates": r["certificates"]})
    net = tax = kg = 0
    for l in lines:
        l["vat_rate"] = l["vat_rate"] if l["vat_rate"] is not None else 18
        l["net"], l["vat"] = money_lines(l["qty"], l["unit_price"], l["vat_rate"])
        net, tax = net + l["net"], tax + l["vat"]
        if l["unit"] == "kg":
            kg += l["qty"]
        elif l["kg_per_1000"]:
            kg += l["qty"] * l["kg_per_1000"] / 1000
    company = {k: get_setting(db, k) for k in TEXT_SETTINGS}
    return {**dict(dn), "lines": lines, "net": round(net, 2), "vat": round(tax, 2), "total": round(net + tax, 2),
            "weight_kg": round(kg, 1), "company": company}


@app.get("/api/deliveries")
def list_deliveries():
    db = get_db()
    pending = request.args.get("pending") == "1"
    rows = db.execute(
        f"""SELECT d.id, d.number, d.created_at, d.created_by, d.invoiced_at, d.invoice_ref, so.number AS so_number, so.id AS so_id,
                   c.name AS customer,
                   (SELECT ROUND(SUM(-m.qty * COALESCE(sl.unit_price, 0)), 2) FROM movements m LEFT JOIN so_lines sl ON sl.id=m.so_line_id
                    WHERE m.delivery_id=d.id) AS net,
                   (SELECT COUNT(DISTINCT m.product_id) FROM movements m WHERE m.delivery_id=d.id) AS products,
                   (SELECT ABS(SUM(m.qty)) < 0.0005 FROM movements m WHERE m.delivery_id=d.id) AS reversed
            FROM deliveries d JOIN customers c ON c.id=d.customer_id LEFT JOIN sales_orders so ON so.id=d.so_id
            {"WHERE d.invoiced_at IS NULL" if pending else ""} ORDER BY d.id DESC LIMIT 500""").fetchall()
    out = [dict(r) for r in rows]
    if pending:
        out = [r for r in out if not r["reversed"]]
    return jsonify(out)


@app.get("/api/deliveries/<int:did>")
def get_delivery(did):
    return jsonify(delivery_dict(get_db(), did))


@app.post("/api/deliveries/invoiced")
def mark_deliveries_invoiced():
    """Admin only. The accounting software has invoiced these delivery notes. Body: ids [..], invoice_ref (optional)."""
    db = get_db()
    d = request.get_json(force=True) or {}
    ids = [int(i) for i in d.get("ids", []) if str(i).isdigit()] if isinstance(d.get("ids"), list) else []
    if not ids:
        raise ApiError("Zgjidhni fletëdërgesat")
    ref = text(d, "invoice_ref")[:60]
    marks = ",".join("?" * len(ids))
    cur = db.execute(f"""UPDATE deliveries SET invoiced_at=datetime('now','localtime'), invoiced_by=?, invoice_ref=?
                         WHERE id IN ({marks}) AND invoiced_at IS NULL""", (g.user["username"], ref, *ids))
    audit(db, "delivery", None, "invoiced", ref, ids=ids, count=cur.rowcount)
    return jsonify(ok=True, marked=cur.rowcount)


def clean_num(v):
    """2000.0 -> 2000, so the file reads naturally in Excel and imports cleanly."""
    return int(v) if isinstance(v, float) and v.is_integer() else v


@app.get("/api/export/deliveries.csv")
def export_deliveries():
    """Delivery lines for the accounting software (Pro-Data): one row per delivered product, with price and VAT.
    ?pending=1: only notes not yet marked as invoiced."""
    db = get_db()
    pending = request.args.get("pending") == "1"
    ids = [r[0] for r in db.execute(f"SELECT id FROM deliveries {'WHERE invoiced_at IS NULL' if pending else ''} ORDER BY id")]

    rows = []                                  # built now: the response streams after the request's connection is closed
    for did in ids:
        dn = delivery_dict(db, did)
        for l in dn["lines"]:
            rows.append([clean_num(v) for v in [dn["number"], dn["created_at"][:10], dn["so_number"] or "", dn["customer_ref"], dn["customer"], dn["nui"], dn["vat_no"],
                       l["sku"], l["prodata_code"] or "", l["name"], l["customer_part"], l["qty"], l["unit"], l["unit_price"] if l["unit_price"] is not None else "",
                       l["vat_rate"], l["net"], l["vat"], round(l["net"] + l["vat"], 2), " ".join(x["lot"] for x in l["lots"] if x["lot"]),
                       dn["invoice_ref"] or ""]])
    return csv_response("deliveries.csv", ["Fletëdërgesa", "Data", "Porosia", "Porosia e klientit", "Klienti", "NUI", "Nr. TVSH",
                                           "Shifra", "Kodi Prodata", "Emërtimi", "Kodi i klientit", "Sasia", "Njësia", "Çmimi për njësi (EUR)",
                                           "TVSH %", "Vlera pa TVSH", "TVSH", "Gjithsej", "Lotet", "Fatura"], rows)


# ---------------------------------------------------------------- backups (admin only, see auth.allowed)
@app.get("/api/admin/backups")
def list_backups():
    cfg = backup.settings(DB_PATH)
    return jsonify(backups=backup.listing(DB_PATH), every_hours=cfg["hours"], keep=cfg["keep"], folder=cfg["dir"],
                   db_size=os.path.getsize(DB_PATH), offsite_configured=backup.offsite_configured(),
                   offsite=backup.offsite_status(DB_PATH))


@app.post("/api/admin/backups")
def make_backup():
    try:
        b = backup.make(DB_PATH)
        audit(get_db(), "backup", None, "create", b["name"], offsite=(b.get("offsite") or {}).get("ok"))
        return jsonify(b), 201
    except (OSError, sqlite3.Error) as e:
        raise ApiError(f"Kopja rezervë dështoi: {e}", 500)


@app.get("/api/admin/backups/<name>")
def download_backup(name):
    path = backup.path_of(DB_PATH, name)
    if not path:
        raise ApiError("Kopja nuk u gjet", 404)
    return send_from_directory(os.path.dirname(path), os.path.basename(path), as_attachment=True,
                               mimetype="application/gzip", max_age=0)


@app.get("/api/admin/backup-now.db")
def download_fresh_backup():
    """A consistent copy of the database as it is right now, straight to the browser (plain SQLite file)."""
    import tempfile
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        backup.snapshot(DB_PATH, tmp)
        with open(tmp, "rb") as f:
            data = f.read()
    finally:
        os.remove(tmp)
    stamp = date.today().isoformat()
    return Response(data, mimetype="application/vnd.sqlite3",
                    headers={"Content-Disposition": f"attachment; filename=vinex-stock-{stamp}.db"})



# ---------------------------------------------------------------- standard cost from engineering norms, selling prices
# Engineers propose norms (material per 1,000, scrap, operations, overhead) and selling prices; an admin approves.
# See costing.py for the calculation.
def operations_by_id(db):
    return {r["id"]: dict(r) for r in db.execute("SELECT * FROM operations")}


def norm_from_row(r):
    return {"material_id": r["material_id"], "material_per_1000": r["material_per_1000"], "scrap_pct": r["scrap_pct"],
            "overhead_pct": r["overhead_pct"], "kg_per_1000": r["kg_per_1000"], "operations": json.loads(r["operations"] or "[]")}


def norm_cost(db, product, norm, ops=None, products=None):
    """Cost per unit of `product` under `norm`, valued with today's material cost and operation rates."""
    p = dict(product)
    if norm.get("kg_per_1000"):
        p["kg_per_1000"] = norm["kg_per_1000"]               # a proposed weight counts in its own calculation
    if products is not None:
        mat = products.get(norm.get("material_id"))
    else:
        mat = db.execute("SELECT * FROM products WHERE id=?", (norm["material_id"],)).fetchone() if norm.get("material_id") else None
    return costing.compute(norm, p, dict(mat) if mat else None, ops if ops is not None else operations_by_id(db))


def norm_payload(db, product, d):
    """Validate a norm sent by the page."""
    sku = text(d, "material_sku")
    mat = None
    if sku:
        mat = db.execute("SELECT id, unit FROM products WHERE lower(sku)=lower(?)", (sku,)).fetchone()
        if not mat:
            raise ApiError(f"Lënda e parë '{sku}' nuk është artikull")
        if mat["id"] == product["id"]:
            raise ApiError("Një artikull nuk mund të prodhohet nga vetvetja")
    per = num(d.get("material_per_1000"), "Lënda për 1.000", 0, required=False, places=4)
    if mat and not per:
        raise ApiError("Shkruani sasinë e lëndës për 1.000")
    ops, out_ops = operations_by_id(db), []
    for o in d.get("operations") or []:
        if not isinstance(o, dict) or o.get("operation_id") in (None, ""):
            continue
        oid = int(o["operation_id"])
        if oid not in ops:
            raise ApiError("Operacioni nuk ekziston")
        out_ops.append({"operation_id": oid, "qty": num(o.get("qty"), f"Sasia ({ops[oid]['name']})", 0, required=False, places=4)})
    norm = {"material_id": mat["id"] if mat else None, "material_per_1000": per if mat else None,
            "scrap_pct": num(d.get("scrap_pct") or 0, "Skrapi %", 0, places=2),
            "overhead_pct": num(d.get("overhead_pct") or 0, "Shpenzimet e përgjithshme %", 0, places=2),
            "kg_per_1000": num(d.get("kg_per_1000"), "Pesha e 1.000 copëve", 0, required=False, places=4) or None,
            "operations": out_ops}
    if norm["scrap_pct"] > 100 or norm["overhead_pct"] > 500:
        raise ApiError("Skrapi ose shpenzimet e përgjithshme janë shumë të larta")
    if not mat and not out_ops:
        raise ApiError("Norma duhet të ketë lëndë të parë ose së paku një operacion")
    return norm


def costing_product(db, pid):
    p = db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not p:
        raise ApiError("Artikulli nuk u gjet", 404)
    return p


def norm_dict(db, r, product, ops):
    n = norm_from_row(r)
    mat = db.execute("SELECT sku, name, unit FROM products WHERE id=?", (r["material_id"],)).fetchone() if r["material_id"] else None
    return {**{k: r[k] for k in r.keys() if k != "operations"}, **n, "material_sku": mat["sku"] if mat else None,
            "material_unit": mat["unit"] if mat else None,
            "operations": [{**o, "name": ops.get(o["operation_id"], {}).get("name", "?"), "charge": ops.get(o["operation_id"], {}).get("charge")}
                           for o in n["operations"]],
            "today": norm_cost(db, product, n, ops)}


@app.get("/api/costing/operations")
def list_operations():
    return jsonify([dict(r) for r in get_db().execute("SELECT * FROM operations ORDER BY active DESC, name")])


def operation_fields(d):
    charge = text(d, "charge")
    if charge not in costing.CHARGES:
        raise ApiError("Mënyra e llogaritjes duhet të jetë për orë, për kg ose për 1.000")
    return {"name": text(d, "name", required=True), "charge": charge, "rate": num(d.get("rate"), "Tarifa", 0, places=4),
            "note": text(d, "note"), "active": 0 if d.get("active") is False else 1}


@app.post("/api/costing/operations")
def create_operation():
    f, db = operation_fields(request.get_json(force=True) or {}), get_db()
    try:
        cur = db.execute("INSERT INTO operations(name, charge, rate, note, active) VALUES (:name,:charge,:rate,:note,:active)", f)
    except sqlite3.IntegrityError:
        raise ApiError(f"Operacioni '{f['name']}' ekziston", 409)
    audit(db, "operation", cur.lastrowid, "create", f["name"], charge=f["charge"], rate=f["rate"])
    return jsonify(id=cur.lastrowid), 201


@app.put("/api/costing/operations/<int:oid>")
def update_operation(oid):
    f, db = operation_fields(request.get_json(force=True) or {}), get_db()
    before = db.execute("SELECT * FROM operations WHERE id=?", (oid,)).fetchone()
    if not before:
        raise ApiError("Operacioni nuk u gjet", 404)
    try:
        db.execute("UPDATE operations SET name=:name, charge=:charge, rate=:rate, note=:note, active=:active WHERE id=:id", {**f, "id": oid})
    except sqlite3.IntegrityError:
        raise ApiError(f"Operacioni '{f['name']}' ekziston", 409)
    changes = diff(dict(before), f, ("name", "charge", "rate", "note", "active"))
    if changes:
        audit(db, "operation", oid, "update", f["name"], **changes)
    return jsonify(ok=True)


@app.post("/api/costing/preview")
def preview_norm():
    """Engineers and admins: the cost a norm would give, without saving anything."""
    d = request.get_json(force=True) or {}
    db = get_db()
    p = costing_product(db, d.get("product_id"))
    return jsonify(norm_cost(db, p, norm_payload(db, p, d)))


def approve_norm(db, nid):
    r = db.execute("SELECT * FROM norm_versions WHERE id=?", (nid,)).fetchone()
    if not r:
        raise ApiError("Norma nuk u gjet", 404)
    if r["status"] != "proposed":
        raise ApiError("Kjo normë është vendosur tashmë")
    p = costing_product(db, r["product_id"])
    n = norm_from_row(r)
    calc = norm_cost(db, p, n)
    if calc["problems"]:
        raise ApiError("Norma nuk mund të miratohet: " + "; ".join(calc["problems"]))
    db.execute("UPDATE norm_versions SET status='superseded' WHERE product_id=? AND status='approved'", (p["id"],))
    db.execute("""UPDATE norm_versions SET status='approved', cost_at_approval=?, decided_by=?, decided_at=datetime('now','localtime'),
                  decision_note=? WHERE id=?""", (calc["total"], g.user["username"], text(request.get_json(silent=True) or {}, "note"), nid))
    # the approved norm is the product's standard cost; its material link and weight feed the raw-material forecast too
    db.execute("""UPDATE products SET standard_cost=?, norm_id=?, material_id=COALESCE(?, material_id),
                  material_per_1000=COALESCE(?, material_per_1000), kg_per_1000=COALESCE(?, kg_per_1000) WHERE id=?""",
               (calc["total"], nid, n["material_id"], n["material_per_1000"], n["kg_per_1000"], p["id"]))
    audit(db, "norm", nid, "approve", p["sku"], standard_cost=[p["standard_cost"], calc["total"]], proposed_by=r["proposed_by"])


@app.post("/api/costing/norms")
def propose_norm():
    """Engineers and admins propose; with approve=true an admin applies it at once. A new proposal replaces an
    older one still waiting for the same product."""
    d = request.get_json(force=True) or {}
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        p = costing_product(db, d.get("product_id"))
        n = norm_payload(db, p, d)
        calc = norm_cost(db, p, n)
        db.execute("UPDATE norm_versions SET status='superseded' WHERE product_id=? AND status='proposed'", (p["id"],))
        cur = db.execute("""INSERT INTO norm_versions(product_id, material_id, material_per_1000, scrap_pct, overhead_pct, kg_per_1000,
                            operations, note, cost, proposed_by) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                         (p["id"], n["material_id"], n["material_per_1000"], n["scrap_pct"], n["overhead_pct"], n["kg_per_1000"],
                          json.dumps(n["operations"]), text(d, "note"), calc["total"], g.user["username"]))
        audit(db, "norm", cur.lastrowid, "propose", p["sku"], cost=calc["total"])
        if d.get("approve") is True:
            if g.user["role"] != "admin":
                raise ApiError("Vetëm administratori miraton", 403)
            approve_norm(db, cur.lastrowid)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(id=cur.lastrowid, cost=calc["total"], problems=calc["problems"]), 201


@app.post("/api/costing/norms/<int:nid>/<any(approve, reject):action>")
def decide_norm(nid, action):
    """Admin only."""
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        if action == "approve":
            approve_norm(db, nid)
        else:
            r = db.execute("SELECT n.status, p.sku FROM norm_versions n JOIN products p ON p.id=n.product_id WHERE n.id=?", (nid,)).fetchone()
            if not r:
                raise ApiError("Norma nuk u gjet", 404)
            if r["status"] != "proposed":
                raise ApiError("Kjo normë është vendosur tashmë")
            note = text(request.get_json(silent=True) or {}, "note")
            db.execute("""UPDATE norm_versions SET status='rejected', decided_by=?, decided_at=datetime('now','localtime'), decision_note=?
                          WHERE id=?""", (g.user["username"], note, nid))
            audit(db, "norm", nid, "reject", r["sku"], note=note)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(ok=True)


def price_rows(db, items):
    """Validate price proposals [{product_id, price, note}]."""
    out = []
    for i, it in enumerate(items if isinstance(items, list) else [], start=1):
        if not isinstance(it, dict):
            raise ApiError(f"Rreshti {i} është i pavlefshëm")
        p = costing_product(db, it.get("product_id"))
        price = num(it.get("price"), f"Çmimi ({p['sku']})", 0.0001, places=6)
        out.append((p, price, text(it, "note")))
    if not out:
        raise ApiError("Asnjë çmim për t'u propozuar")
    return out


def apply_price(db, pp):
    p = costing_product(db, pp["product_id"])
    db.execute("UPDATE products SET sell_price=? WHERE id=?", (pp["price"], p["id"]))
    db.execute("INSERT INTO price_history(product_id, price, source) VALUES (?,?,?)", (p["id"], pp["price"], f"proposal {pp['id']}"))
    db.execute("""UPDATE price_proposals SET status='approved', decided_by=?, decided_at=datetime('now','localtime'), decision_note=?
                  WHERE id=?""", (g.user["username"], text(request.get_json(silent=True) or {}, "note"), pp["id"]))
    audit(db, "price", p["id"], "approve", p["sku"], price=[p["sell_price"], pp["price"]], proposed_by=pp["proposed_by"])


@app.post("/api/costing/prices")
def propose_prices():
    """Engineers and admins. Body: items [{product_id, price, note}], approve (admin: apply at once)."""
    d = request.get_json(force=True) or {}
    db = get_db()
    if d.get("approve") is True and g.user["role"] != "admin":
        raise ApiError("Vetëm administratori miraton", 403)
    db.execute("BEGIN IMMEDIATE")
    try:
        ids = []
        for p, price, note in price_rows(db, d.get("items")):
            basis = p["standard_cost"] if p["standard_cost"] is not None else p["unit_cost"]
            db.execute("UPDATE price_proposals SET status='superseded' WHERE product_id=? AND status='proposed'", (p["id"],))
            cur = db.execute("""INSERT INTO price_proposals(product_id, price, old_price, cost_basis, margin_pct, note, proposed_by)
                                VALUES (?,?,?,?,?,?,?)""", (p["id"], price, p["sell_price"], basis, costing.margin_pct(price, basis), note, g.user["username"]))
            ids.append(cur.lastrowid)
            if d.get("approve") is True:
                apply_price(db, db.execute("SELECT * FROM price_proposals WHERE id=?", (cur.lastrowid,)).fetchone())
        audit(db, "price", None, "propose", f"{len(ids)} çmime", approved=d.get("approve") is True)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(ids=ids), 201


@app.post("/api/costing/prices/decide")
def decide_prices():
    """Admin only. Body: ids [...], action approve | reject, note."""
    d = request.get_json(force=True) or {}
    action, ids = text(d, "action"), d.get("ids") if isinstance(d.get("ids"), list) else []
    if action not in ("approve", "reject") or not ids:
        raise ApiError("Zgjidhni çmimet dhe veprimin")
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        done = 0
        for pid_ in ids:
            pp = db.execute("SELECT * FROM price_proposals WHERE id=?", (pid_,)).fetchone()
            if not pp or pp["status"] != "proposed":
                continue
            if action == "approve":
                apply_price(db, pp)
            else:
                db.execute("""UPDATE price_proposals SET status='rejected', decided_by=?, decided_at=datetime('now','localtime'),
                              decision_note=? WHERE id=?""", (g.user["username"], text(d, "note"), pp["id"]))
                audit(db, "price", pp["product_id"], "reject", "", price=pp["price"])
            done += 1
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(done=done)


@app.get("/api/costing")
def costing_overview():
    """Per product: approved standard cost, the same norm valued today, real (average) cost, selling price, margin,
    and what is waiting for approval."""
    db = get_db()
    tol = float(get_setting(db, "cost_tolerance_pct") or 10)
    ops = operations_by_id(db)
    approved = {r["product_id"]: r for r in db.execute("SELECT * FROM norm_versions WHERE status='approved'")}
    pend_n = {r["product_id"]: r["id"] for r in db.execute("SELECT product_id, id FROM norm_versions WHERE status='proposed'")}
    pend_p = {r["product_id"]: r for r in db.execute("SELECT * FROM price_proposals WHERE status='proposed'")}
    rows = []
    all_products = {r["id"]: r for r in db.execute("SELECT * FROM products")}
    for p in db.execute("SELECT * FROM products WHERE active=1 ORDER BY sku"):
        n = approved.get(p["id"])
        today = norm_cost(db, p, norm_from_row(n), ops, all_products)["total"] if n else None
        std, actual = p["standard_cost"], p["unit_cost"]
        var = round((actual - std) / std * 100, 1) if std and actual is not None else None
        drift = round((today - std) / std * 100, 1) if std and today is not None else None
        pp = pend_p.get(p["id"])
        rows.append({"id": p["id"], "sku": p["sku"], "name": p["name"], "category": p["category"], "unit": p["unit"],
                     "standard_cost": std, "today_cost": today, "actual_cost": actual, "variance_pct": var, "drift_pct": drift,
                     "sell_price": p["sell_price"], "margin_pct": costing.margin_pct(p["sell_price"], std if std is not None else actual),
                     "norm_id": n["id"] if n else None, "norm_approved_at": n["decided_at"] if n else None,
                     "pending_norm": pend_n.get(p["id"]), "pending_price": dict(pp) if pp else None,
                     "off": bool(var is not None and abs(var) > tol), "drifted": bool(drift is not None and abs(drift) > tol)})
    return jsonify(products=rows, tolerance_pct=tol, default_margin_pct=float(get_setting(db, "default_margin_pct") or 25),
                   summary={"products": len(rows), "with_norm": sum(1 for r in rows if r["norm_id"]),
                            "pending": len(pend_n) + len(pend_p), "off": sum(1 for r in rows if r["off"]),
                            "drifted": sum(1 for r in rows if r["drifted"]), "with_price": sum(1 for r in rows if r["sell_price"])})


@app.get("/api/costing/product/<int:pid>")
def costing_detail(pid):
    db = get_db()
    p = costing_product(db, pid)
    ops = operations_by_id(db)
    norms = [norm_dict(db, r, p, ops) for r in db.execute(
        "SELECT * FROM norm_versions WHERE product_id=? ORDER BY id DESC LIMIT 20", (pid,))]
    prices = [dict(r) for r in db.execute("SELECT * FROM price_proposals WHERE product_id=? ORDER BY id DESC LIMIT 20", (pid,))]
    return jsonify(product=dict(p), approved=next((n for n in norms if n["status"] == "approved"), None),
                   pending=next((n for n in norms if n["status"] == "proposed"), None), history=norms, prices=prices)


@app.get("/api/costing/pending")
def costing_pending():
    db = get_db()
    norms = [dict(r) for r in db.execute(
        """SELECT n.id, n.product_id, n.cost, n.note, n.proposed_by, n.proposed_at, p.sku, p.name, p.unit, p.standard_cost
           FROM norm_versions n JOIN products p ON p.id=n.product_id WHERE n.status='proposed' ORDER BY n.id""")]
    prices = [dict(r) for r in db.execute(
        """SELECT pp.*, p.sku, p.name, p.unit, p.standard_cost FROM price_proposals pp JOIN products p ON p.id=pp.product_id
           WHERE pp.status='proposed' ORDER BY pp.id""")]
    return jsonify(norms=norms, prices=prices)


@app.get("/api/export/pricelist.csv")
def export_pricelist():
    rows = [[p["sku"], p["name"], p["category"], p["spec"], UNIT_SQ.get(p["unit"], p["unit"]), p["sell_price"],
             round(p["sell_price"] * 1000, 2) if p["unit"] == "pcs" else ""]
            for p in get_db().execute("SELECT * FROM products WHERE active=1 AND sell_price IS NOT NULL ORDER BY category, sku")]
    return csv_response("pricelist.csv", ["Shifra", "Emërtimi", "Kategoria", "Specifikimi", "Njësia", "Çmimi për njësi (€)", "Çmimi për 1.000 copë (€)"], rows)


@app.get("/api/export/costing.csv")
def export_costing():
    data = costing_overview().get_json()
    rows = [[r["sku"], r["name"], r["category"], UNIT_SQ.get(r["unit"], r["unit"]), r["standard_cost"] if r["standard_cost"] is not None else "",
             r["today_cost"] if r["today_cost"] is not None else "", r["actual_cost"] if r["actual_cost"] is not None else "",
             r["variance_pct"] if r["variance_pct"] is not None else "", r["sell_price"] if r["sell_price"] is not None else "",
             r["margin_pct"] if r["margin_pct"] is not None else ""] for r in data["products"]]
    return csv_response("costing.csv", ["Shifra", "Emërtimi", "Kategoria", "Njësia", "Kostoja standarde (€)", "Sipas normës sot (€)",
                                        "Kostoja reale (€)", "Diferenca %", "Çmimi i shitjes (€)", "Marzha %"], rows)



# ---------------------------------------------------------------- learned forecasts (ml.py)
_ml_memo = {}


def learned_forecasts(db):
    """ml.forecasts for every product, computed once per data version and day (about 1 s on 200,000 movements)."""
    key = (current_version(db), date.today().isoformat())
    with _cache_lock:
        hit = _ml_memo.get("forecasts")
    if hit and hit[0] == key:
        return hit[1]
    result = ml.forecasts(db)
    with _cache_lock:
        _ml_memo["forecasts"] = (key, result)
    return result


def learned_for_advice(db):
    return learned_forecasts(db) if get_setting(db, "ml_forecast") == "1" else None


@app.get("/api/ml/forecasts")
@cached(stale_ok=True)
def ml_forecasts():
    db = get_db()
    f = learned_forecasts(db)
    rows = []
    for p in db.execute("SELECT id, sku, name, category, unit FROM products WHERE active=1 ORDER BY sku"):
        r = f.get(p["id"])
        if not r:
            continue
        rows.append({**dict(p), **{k: r[k] for k in ("model", "pattern", "accuracy", "mae", "baseline_mae", "range", "limited", "weeks", "daily")},
                     "next4": round(sum(r["forecast"]), 1), "next30": round(r["daily"] * 30, 1),
                     "gain_pct": round((1 - r["mae"] / r["baseline_mae"]) * 100) if r["mae"] is not None and r["baseline_mae"] else None})
    modeled = [r for r in rows if not r["limited"]]
    acc = [r["accuracy"] for r in modeled if r["accuracy"] is not None]
    gains = [r["gain_pct"] for r in modeled if r["gain_pct"] is not None]
    count = lambda k: {v: sum(1 for r in modeled if r[k] == v) for v in sorted({r[k] for r in modeled})}
    return jsonify(products=rows, models=ml.MODEL_NAMES, patterns=ml.PATTERN_NAMES, in_use=get_setting(db, "ml_forecast") == "1",
                   summary={"products": len(rows), "modeled": len(modeled), "limited": len(rows) - len(modeled),
                            "median_accuracy": statistics.median(acc) if acc else None,
                            "median_gain_pct": statistics.median(gains) if gains else None,
                            "by_model": count("model"), "by_pattern": count("pattern")})


@app.get("/api/ml/product/<int:pid>")
def ml_product(pid):
    db = get_db()
    r = learned_forecasts(db).get(pid)
    p = db.execute("SELECT id, sku, name, unit FROM products WHERE id=?", (pid,)).fetchone()
    if not p:
        raise ApiError("Artikulli nuk u gjet", 404)
    return jsonify(product=dict(p), result=r, models=ml.MODEL_NAMES, patterns=ml.PATTERN_NAMES)


@app.get("/api/ml/typical")
def ml_typical():
    """Usual issue / receipt sizes of a product, for the "unusual quantity" check while booking."""
    pid = request.args.get("product_id", type=int)
    if not pid:
        raise ApiError("product_id mungon")
    return jsonify(ml.typical_quantities(get_db(), pid))


@app.get("/api/ml/customers")
@cached(stale_ok=True)
def ml_customers():
    return jsonify(ml.customer_rhythm(get_db()))


# ---------------------------------------------------------------- production orders
# planned -> started (raw material consumed, lot by lot, oldest heat first) -> done (finished goods booked in, as a lot
# that remembers the heats it was made from). Material per 1,000 and scrap come from the product's approved norm.
def material_plan(db, product, qty):
    """(material_id, quantity of material needed incl. scrap) for qty units of product, or (None, None)."""
    if not product["material_id"] or not product["material_per_1000"]:
        return None, None
    norm = db.execute("SELECT scrap_pct FROM norm_versions WHERE product_id=? AND status='approved'", (product["id"],)).fetchone()
    scrap = (norm["scrap_pct"] if norm else 0) or 0
    return product["material_id"], round(qty / 1000 * product["material_per_1000"] * (1 + scrap / 100), 3)


PROD_SELECT = f"""SELECT o.*, p.sku, p.name, p.unit, p.kg_per_1000, m.sku AS material_sku, m.name AS material_name, m.unit AS material_unit,
       COALESCE((SELECT -SUM(qty) FROM movements WHERE production_id=o.id AND product_id=o.material_id), 0) AS material_used
       FROM production_orders o JOIN products p ON p.id=o.product_id LEFT JOIN products m ON m.id=o.material_id"""


def production_dict(db, row):
    d = dict(row)
    d["material_used"] = round(d["material_used"] or 0, 3)
    theory = None
    if d["material_id"] and d["produced_qty"]:
        p = db.execute("SELECT material_per_1000 FROM products WHERE id=?", (d["product_id"],)).fetchone()
        theory = d["produced_qty"] / 1000 * (p["material_per_1000"] or 0)
    d["material_theory"] = round(theory, 3) if theory else None
    d["yield_pct"] = round(theory / d["material_used"] * 100, 1) if theory and d["material_used"] else None
    return d


@app.get("/api/production")
def list_production():
    db = get_db()
    where = "WHERE o.status IN ('planned','started')" if request.args.get("status") == "open" else ""
    rows = db.execute(PROD_SELECT + f" {where} ORDER BY o.id DESC LIMIT 500").fetchall()
    return jsonify([production_dict(db, r) for r in rows])


@app.get("/api/production/<int:oid>")
def get_production(oid):
    db = get_db()
    row = db.execute(PROD_SELECT + " WHERE o.id=?", (oid,)).fetchone()
    if not row:
        raise ApiError("Urdhri nuk u gjet", 404)
    d = production_dict(db, row)
    d["movements"] = [dict(r) for r in db.execute(MOVEMENT_SELECT + " WHERE m.production_id=? ORDER BY m.id", (oid,))]
    # raw material available, oldest lot first, for the start form
    d["material_lots"] = [dict(r) for r in db.execute(
        """SELECT b.location_id, l.name AS location, b.lot, ROUND(b.qty, 3) AS qty,
                  (SELECT MIN(created_at) FROM movements m WHERE m.product_id=b.product_id AND m.location_id=b.location_id AND m.lot=b.lot AND m.qty > 0) AS first_in,
                  (SELECT COUNT(*) FROM lot_files f WHERE f.lot = b.lot) AS certificates,
                  (SELECT status FROM lot_status s WHERE s.product_id=b.product_id AND s.lot=b.lot AND b.lot != '') AS qc
           FROM stock_balances b JOIN locations l ON l.id=b.location_id
           WHERE b.product_id=? AND b.qty > 0.0005 ORDER BY first_in, b.lot""", (row["material_id"],))] if row["material_id"] else []
    d["routing"] = [{"operation": s["operation"], "work_center": s["work_center"], "setup_min": s["setup_min"], "per_hour": s["per_hour"],
                     "note": s["note"], "hours": round(step_hours(s, row["qty"]), 2)} for s in routing_steps(db, row["product_id"])]
    return jsonify(d)


@app.post("/api/production")
def create_production():
    """Admin: plan an order for a quantity of a finished product."""
    db = get_db()
    d = request.get_json(force=True) or {}
    key = request_key(d)
    db.execute("BEGIN IMMEDIATE")
    try:
        done = replay(db, key)
        if done is not None:
            db.execute("ROLLBACK")
            return done
        p = require_product(db, d.get("product_id"))
        qty = num(d.get("qty"), "Sasia", 0.001)
        check_whole(db, p["id"], qty)
        mat, planned = material_plan(db, p, qty)
        year = date.today().year
        last = db.execute("SELECT number FROM production_orders WHERE number LIKE ? ORDER BY id DESC LIMIT 1", (f"PR-{year}-%",)).fetchone()
        number = f"PR-{year}-{(int(last['number'].rsplit('-', 1)[1]) + 1) if last else 1:04d}"
        due = date_or_none(d, "due_date", "Data e përfundimit")
        cur = db.execute("""INSERT INTO production_orders(number, product_id, qty, material_id, material_planned, note, created_by, lot, due_date)
                            VALUES (?,?,?,?,?,?,?,?,?)""", (number, p["id"], qty, mat, planned, text(d, "note"), g.user["username"], number, due))
        audit(db, "production", cur.lastrowid, "create", number, product=p["sku"], qty=qty)
        resp = remember(db, key, 201, {"id": cur.lastrowid, "number": number})
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return resp


def production_for_update(db, oid, allowed):
    o = db.execute("SELECT * FROM production_orders WHERE id=?", (oid,)).fetchone()
    if not o:
        raise ApiError("Urdhri nuk u gjet", 404)
    if o["status"] not in allowed:
        raise ApiError({"planned": "Urdhri ende nuk ka filluar", "started": "Urdhri ka filluar tashmë", "done": "Urdhri është përfunduar",
                        "cancelled": "Urdhri është anuluar"}[o["status"]])
    return o


def consume_lots(db, o, lots, operator):
    """Book the raw material taken for the order, lot by lot (each lot is a heat number)."""
    used = 0
    for i, l in enumerate(lots if isinstance(lots, list) else [], start=1):
        if not isinstance(l, dict) or l.get("qty") in (None, "", 0, "0"):
            continue
        qty = num(l.get("qty"), f"Sasia e lëndës (rreshti {i})", 0.001)
        lid, lot = l.get("location_id"), text(l, "lot")
        require_location(db, lid)
        have = available(db, o["material_id"], lid, lot)
        if qty > have + 1e-9:
            raise ApiError(f"Lënda në lotin {lot or '(pa lot)'}: {have:g} në dispozicion, {qty:g} të kërkuara")
        insert_movement(db, o["material_id"], lid, "OUT", -qty, lot, o["number"], "Lëndë për prodhim", operator, production_id=o["id"])
        used += qty
    return used


@app.post("/api/production/<int:oid>/start")
def start_production(oid):
    """Staff and admin: take the raw material out for the order. Body: lots [{location_id, lot, qty}], client_id."""
    db = get_db()
    d = request.get_json(force=True) or {}
    key = request_key(d)
    db.execute("BEGIN IMMEDIATE")
    try:
        done = replay(db, key)
        if done is not None:
            db.execute("ROLLBACK")
            return done
        o = production_for_update(db, oid, ("planned",))
        used = consume_lots(db, o, d.get("lots"), g.user["username"]) if o["material_id"] else 0
        if o["material_id"] and not used:
            raise ApiError("Zgjidhni lëndën (lotin dhe sasinë) që merrni për këtë urdhër")
        db.execute("UPDATE production_orders SET status='started', started_by=?, started_at=datetime('now','localtime') WHERE id=?",
                   (g.user["username"], oid))
        audit(db, "production", oid, "start", o["number"], material_used=used)
        resp = remember(db, key, 201, {"ok": True, "material_used": used})
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return resp


@app.post("/api/production/<int:oid>/finish")
def finish_production(oid):
    """Staff and admin: book the good pieces in. Body: qty, location_id, lot (default: the order number),
    extra_lots (more material taken during the run), client_id."""
    db = get_db()
    d = request.get_json(force=True) or {}
    key = request_key(d)
    db.execute("BEGIN IMMEDIATE")
    try:
        done = replay(db, key)
        if done is not None:
            db.execute("ROLLBACK")
            return done
        o = production_for_update(db, oid, ("started",))
        if o["material_id"]:
            consume_lots(db, o, d.get("extra_lots"), g.user["username"])
        qty = num(d.get("qty"), "Sasia e prodhuar", 0.001)
        check_whole(db, o["product_id"], qty)
        lid = d.get("location_id")
        require_location(db, lid)
        lot = text(d, "lot") or o["number"]
        p = db.execute("SELECT standard_cost, unit_cost FROM products WHERE id=?", (o["product_id"],)).fetchone()
        cost = p["standard_cost"]
        if cost is None and o["material_id"]:      # no standard cost: at least the material it took
            m_cost = db.execute("SELECT unit_cost FROM products WHERE id=?", (o["material_id"],)).fetchone()["unit_cost"]
            used = db.execute("SELECT -SUM(qty) FROM movements WHERE production_id=? AND product_id=?", (oid, o["material_id"])).fetchone()[0] or 0
            cost = round(used * m_cost / qty, 8) if m_cost is not None else None
        cost = receipt_cost(db, o["product_id"], qty, cost, f"Prodhimi {o['number']}")
        insert_movement(db, o["product_id"], lid, "IN", qty, lot, o["number"], "Prodhuar", g.user["username"], unit_cost=cost, production_id=oid)
        db.execute("""UPDATE production_orders SET status='done', produced_qty=?, lot=?, finished_by=?, finished_at=datetime('now','localtime')
                      WHERE id=?""", (qty, lot, g.user["username"], oid))
        audit(db, "production", oid, "finish", o["number"], produced=qty, lot=lot)
        resp = remember(db, key, 201, {"ok": True, "lot": lot})
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return resp


@app.post("/api/production/<int:oid>/cancel")
def cancel_production(oid):
    """Admin: cancel an order that has not started."""
    db = get_db()
    o = production_for_update(db, oid, ("planned",))
    db.execute("UPDATE production_orders SET status='cancelled' WHERE id=?", (oid,))
    audit(db, "production", oid, "cancel", o["number"])
    return jsonify(ok=True)


# ---------------------------------------------------------------- routings: the steps that make a product, and machine load
# A routing lists, in order, the operations a product goes through (cutting, heading, thread rolling, heat treatment...),
# each on a work center (a machine or line) with its setup time and how many units it makes per hour. From that:
#   - hours per 1,000 for each step, valued at the operation's rate: the cost per operation, and the "operations" of the norm
#   - the hours each open production order needs on each machine, by week, against the hours the machine has
def date_or_none(d, key, label):
    v = text(d, key)
    if v:
        try:
            date.fromisoformat(v)
        except ValueError:
            raise ApiError(f"{label} duhet të jetë si 2026-01-31")
    return v or None


@app.get("/api/work-centers")
def list_work_centers():
    return jsonify([dict(r) for r in get_db().execute(
        """SELECT w.*, (SELECT COUNT(DISTINCT product_id) FROM routing_steps s WHERE s.work_center_id=w.id) AS products
           FROM work_centers w ORDER BY w.active DESC, w.name""")])


def work_center_fields(d):
    f = {"name": text(d, "name", required=True), "hours_per_week": num(d.get("hours_per_week"), "Orë në javë", 0, places=2),
         "note": text(d, "note"), "active": 0 if d.get("active") is False else 1}
    if f["hours_per_week"] > 168:
        raise ApiError("Një javë ka 168 orë")
    return f


@app.post("/api/work-centers")
def create_work_center():
    """Admin: add a machine or line, with the hours it works in a normal week (shifts x hours x days)."""
    f, db = work_center_fields(request.get_json(force=True) or {}), get_db()
    try:
        cur = db.execute("INSERT INTO work_centers(name, hours_per_week, note, active) VALUES (:name,:hours_per_week,:note,:active)", f)
    except sqlite3.IntegrityError:
        raise ApiError(f"Makina '{f['name']}' ekziston", 409)
    audit(db, "work_center", cur.lastrowid, "create", f["name"], hours_per_week=f["hours_per_week"])
    return jsonify(id=cur.lastrowid), 201


@app.post("/api/work-centers/<int:wid>")
def update_work_center(wid):
    f, db = work_center_fields(request.get_json(force=True) or {}), get_db()
    before = db.execute("SELECT * FROM work_centers WHERE id=?", (wid,)).fetchone()
    if not before:
        raise ApiError("Makina nuk u gjet", 404)
    try:
        db.execute("UPDATE work_centers SET name=:name, hours_per_week=:hours_per_week, note=:note, active=:active WHERE id=:id", {**f, "id": wid})
    except sqlite3.IntegrityError:
        raise ApiError(f"Makina '{f['name']}' ekziston", 409)
    changes = diff(dict(before), f, ("name", "hours_per_week", "note", "active"))
    if changes:
        audit(db, "work_center", wid, "update", f["name"], **changes)
    return jsonify(ok=True)


def step_hours(step, qty):
    """Hours a step takes for qty units: setup once, then the run."""
    run = qty / step["per_hour"] if step["per_hour"] else 0
    return (step["setup_min"] or 0) / 60 + run


def routing_steps(db, pid):
    return [dict(r) for r in db.execute(
        """SELECT s.*, o.name AS operation, o.charge, o.rate, w.name AS work_center, w.active AS wc_active
           FROM routing_steps s JOIN operations o ON o.id=s.operation_id LEFT JOIN work_centers w ON w.id=s.work_center_id
           WHERE s.product_id=? ORDER BY s.position, s.id""", (pid,))]


def routing_norm_ops(steps, batch):
    """The norm's operations from the routing: for an hourly operation, hours per 1,000 (setup spread over the usual batch)."""
    out = []
    for s in steps:
        if s["charge"] == "hour":
            h = (1000 / s["per_hour"] if s["per_hour"] else 0) + ((s["setup_min"] or 0) / 60 * 1000 / batch if batch else 0)
            out.append({"operation_id": s["operation_id"], "qty": round(h, 4)})
        else:
            out.append({"operation_id": s["operation_id"], "qty": 1.0})
    return out


def routing_dict(db, product):
    pid = product["id"]
    r = db.execute("SELECT * FROM routings WHERE product_id=?", (pid,)).fetchone()
    steps = routing_steps(db, pid)
    batch = r["batch_qty"] if r else None
    ops = operations_by_id(db)
    norm_ops = routing_norm_ops(steps, batch)
    for s, o in zip(steps, norm_ops):
        calc = costing.compute({"operations": [o]}, dict(product), None, ops)
        s["hours_per_1000"] = round(1000 / s["per_hour"], 4) if s["per_hour"] else None
        s["norm_qty"] = o["qty"]
        s["cost"] = calc["operations"] if not calc["problems"] else None          # per ONE unit, like the norm
        s["problems"] = calc["problems"]
    total = costing.compute({"operations": norm_ops}, dict(product), None, ops) if steps else None
    approved = db.execute("SELECT * FROM norm_versions WHERE product_id=? AND status='approved'", (pid,)).fetchone()
    norm_ops_cost = norm_cost(db, product, norm_from_row(approved), ops)["operations"] if approved else None
    return {"product": {k: product[k] for k in ("id", "sku", "name", "unit", "kg_per_1000", "standard_cost")},
            "batch_qty": batch, "note": r["note"] if r else "", "updated_by": r["updated_by"] if r else None,
            "updated_at": r["updated_at"] if r else None, "steps": steps, "norm_operations": norm_ops,
            "operations_cost": total["operations"] if total else None, "problems": total["problems"] if total else [],
            "norm_operations_cost": norm_ops_cost,
            "hours_per_1000": round(sum(s["hours_per_1000"] or 0 for s in steps), 4) if steps else None}


@app.get("/api/routings")
def list_routings():
    db = get_db()
    rows = db.execute("""SELECT p.*, r.batch_qty, r.updated_at FROM routings r JOIN products p ON p.id=r.product_id ORDER BY p.sku""").fetchall()
    out = []
    for p in rows:
        d = routing_dict(db, p)
        out.append({**d["product"], "steps": len(d["steps"]), "hours_per_1000": d["hours_per_1000"], "batch_qty": d["batch_qty"],
                    "operations_cost": d["operations_cost"], "norm_operations_cost": d["norm_operations_cost"],
                    "work_centers": sorted({s["work_center"] for s in d["steps"] if s["work_center"]}), "updated_at": d["updated_at"]})
    return jsonify(out)


@app.get("/api/routings/<int:pid>")
def get_routing(pid):
    db = get_db()
    return jsonify(routing_dict(db, costing_product(db, pid)))


@app.post("/api/routings/<int:pid>")
def save_routing(pid):
    """Admins and engineers. Body: batch_qty (the usual order size, to spread setup time), note,
    steps [{operation_id, work_center_id, setup_min, per_hour, note}] in order. No steps removes the routing."""
    d = request.get_json(force=True) or {}
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        p = costing_product(db, pid)
        ops = operations_by_id(db)
        wcs = {r["id"]: r for r in db.execute("SELECT * FROM work_centers")}
        steps = []
        for i, s in enumerate(d.get("steps") or [], start=1):
            if not isinstance(s, dict) or s.get("operation_id") in (None, ""):
                continue
            oid = int(s["operation_id"])
            if oid not in ops:
                raise ApiError(f"Hapi {i}: operacioni nuk ekziston")
            wid = s.get("work_center_id")
            wid = int(wid) if wid not in (None, "") else None
            if wid is not None and wid not in wcs:
                raise ApiError(f"Hapi {i}: makina nuk ekziston")
            per_hour = num(s.get("per_hour"), f"Hapi {i}: njësi në orë", 0, required=False, places=3) or None
            if ops[oid]["charge"] == "hour" and not per_hour:
                raise ApiError(f"Hapi {i} ({ops[oid]['name']}): shkruani sa njësi bën në orë, se operacioni paguhet për orë")
            steps.append((len(steps) + 1, oid, wid, num(s.get("setup_min") or 0, f"Hapi {i}: koha e përgatitjes", 0, places=1),
                          per_hour, text(s, "note")))
        batch = num(d.get("batch_qty"), "Sasia e zakonshme e urdhrit", 0, required=False) or None
        old = [dict(r) for r in db.execute("SELECT operation_id, work_center_id, setup_min, per_hour FROM routing_steps WHERE product_id=? ORDER BY position", (pid,))]
        db.execute("DELETE FROM routing_steps WHERE product_id=?", (pid,))
        if steps:
            db.executemany("INSERT INTO routing_steps(product_id, position, operation_id, work_center_id, setup_min, per_hour, note) VALUES (?,?,?,?,?,?,?)",
                           [(pid, *s) for s in steps])
            db.execute("""INSERT INTO routings(product_id, batch_qty, note, updated_by) VALUES (?,?,?,?)
                          ON CONFLICT(product_id) DO UPDATE SET batch_qty=excluded.batch_qty, note=excluded.note,
                          updated_by=excluded.updated_by, updated_at=datetime('now','localtime')""",
                       (pid, batch, text(d, "note"), g.user["username"]))
        else:
            db.execute("DELETE FROM routings WHERE product_id=?", (pid,))
        audit(db, "routing", pid, "update" if old else "create", p["sku"], steps=[len(old), len(steps)], batch_qty=batch)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(routing_dict(db, p))


def week_start(day):
    return day - timedelta(days=day.weekday())


def capacity_plan(db, weeks=8):
    """Load per work center and week from open production orders. An order's hours fall in the week of its due date;
    with no date, or a date already past, they fall in the current week (that work is due now)."""
    weeks = max(1, min(int(weeks), 26))
    start = week_start(date.today())
    starts = [start + timedelta(weeks=i) for i in range(weeks)]
    wcs = [dict(r) for r in db.execute("SELECT id, name, hours_per_week, active FROM work_centers ORDER BY name")]
    load = {w["id"]: [0.0] * weeks for w in wcs}
    orders_by = {w["id"]: [[] for _ in range(weeks)] for w in wcs}
    later = {w["id"]: 0.0 for w in wcs}
    orders = db.execute("""SELECT o.id, o.number, o.qty, o.status, o.due_date, o.product_id, p.sku, p.name, p.unit
                           FROM production_orders o JOIN products p ON p.id=o.product_id
                           WHERE o.status IN ('planned','started') ORDER BY COALESCE(o.due_date, '0000'), o.id""").fetchall()
    unrouted, out_orders, today = [], [], date.today().isoformat()
    steps_cache = {}
    for o in orders:
        steps = steps_cache.setdefault(o["product_id"], routing_steps(db, o["product_id"]))
        if not steps:
            unrouted.append({"id": o["id"], "number": o["number"], "sku": o["sku"]})
            continue
        due = date.fromisoformat(o["due_date"]) if o["due_date"] else None
        idx = max(0, (week_start(due) - start).days // 7) if due else 0
        hours = 0.0
        for s in steps:
            h = step_hours(s, o["qty"])
            hours += h
            if not s["work_center_id"] or not h:
                continue
            if idx >= weeks:
                later[s["work_center_id"]] += h
            else:
                load[s["work_center_id"]][idx] += h
                orders_by[s["work_center_id"]][idx].append({"id": o["id"], "number": o["number"], "sku": o["sku"], "hours": round(h, 2)})
        out_orders.append({"id": o["id"], "number": o["number"], "sku": o["sku"], "name": o["name"], "qty": o["qty"], "unit": o["unit"],
                           "status": o["status"], "due_date": o["due_date"], "late": bool(o["due_date"] and o["due_date"] < today),
                           "hours": round(hours, 2), "week": idx if idx < weeks else None})
    result = []
    for w in wcs:
        if not w["active"] and not any(load[w["id"]]):
            continue
        cells = []
        for i in range(weeks):
            h = round(load[w["id"]][i], 2)
            pct = round(h / w["hours_per_week"] * 100) if w["hours_per_week"] else None
            cells.append({"hours": h, "pct": pct, "over": bool(h > w["hours_per_week"] + 1e-9), "orders": orders_by[w["id"]][i]})
        result.append({**w, "weeks": cells, "later": round(later[w["id"]], 2)})
    return {"weeks": [s.isoformat() for s in starts], "work_centers": result, "orders": out_orders, "unrouted": unrouted}


@app.get("/api/capacity")
def capacity():
    try:
        weeks = int(request.args.get("weeks", 8))
    except ValueError:
        raise ApiError("weeks duhet të jetë numër")
    return jsonify(capacity_plan(get_db(), weeks))


@app.post("/api/production/<int:oid>/due")
def set_production_due(oid):
    """Admin: move an order's due date (to level the machine load)."""
    db = get_db()
    o = production_for_update(db, oid, ("planned", "started"))
    due = date_or_none(request.get_json(force=True) or {}, "due_date", "Data")
    db.execute("UPDATE production_orders SET due_date=? WHERE id=?", (due, oid))
    audit(db, "production", oid, "due", o["number"], due_date=[o["due_date"], due])
    return jsonify(ok=True)


# ---------------------------------------------------------------- "Sot": what each role should do now
@app.get("/api/today")
def today_list():                       # not cached as a whole: it differs per role (the count plan inside is cached)
    """A short to-do list per role, built from records the app already keeps. Each item: a count, what it means,
    and the page where the work is done. Items with nothing to do are left out."""
    db = get_db()
    role = g.user["role"]
    items = []

    def add(key, count, label, tab, severity="todo", hint=""):
        if count:
            items.append({"key": key, "count": count, "label": label, "tab": tab, "severity": severity, "hint": hint})

    one = lambda sql, *a: db.execute(sql, a).fetchone()[0]
    today = date.today().isoformat()
    if role in ("admin", "staff"):
        add("prod_start", one("SELECT COUNT(*) FROM production_orders WHERE status='planned'"), "urdhra prodhimi për të filluar", "production")
        add("prod_finish", one("SELECT COUNT(*) FROM production_orders WHERE status='started'"), "urdhra prodhimi në punë, për t'u përfunduar", "production")
        late_po = one("SELECT COUNT(*) FROM purchase_orders WHERE status IN ('ordered','partial') AND expected_date < ?", today)
        add("po_late", late_po, "porosi blerjeje me vonesë", "purchases", "urgent", "Pritej të kishin ardhur")
        add("po_open", one("SELECT COUNT(*) FROM purchase_orders WHERE status IN ('ordered','partial')") - late_po,
            "porosi blerjeje që presin mallin", "purchases")
        late_so = one("SELECT COUNT(*) FROM sales_orders WHERE status IN ('confirmed','partial') AND due_date < ?", today)
        add("so_late", late_so, "porosi klientësh me vonesë", "sales", "urgent", "Data e dorëzimit ka kaluar")
        add("so_open", one("SELECT COUNT(*) FROM sales_orders WHERE status IN ('confirmed','partial')") - late_so,
            "porosi klientësh për t'u dërguar", "sales")
        on_hand = {r[0]: r[1] for r in db.execute("SELECT product_id, SUM(qty) FROM stock_balances GROUP BY product_id")}
        add("so_short", sum(1 for pid, q in reserved_by_orders(db).items() if q > (on_hand.get(pid) or 0) + 0.0005),
            "artikuj ku porositë e klientëve kërkojnë më shumë se stoku", "sales", "urgent", "Prodhoni ose blini mungesën")
        late_sc = one("SELECT COUNT(*) FROM subcontract_orders WHERE status IN ('sent','partial') AND expected_date < ?", today)
        add("sc_late", late_sc, "dërgesa te kooperantët me vonesë", "subcontract", "urgent", "Duhej të ishin kthyer")
        add("sc_open", one("SELECT COUNT(*) FROM subcontract_orders WHERE status IN ('sent','partial')") - late_sc,
            "dërgesa te kooperantët që presin kthimin", "subcontract")
        try:
            plan = stocktake_plan().get_json()
            add("counts", plan["due"], "artikuj për t'u numëruar sipas planit", "counting")
        except Exception:
            pass
    if role == "admin":
        add("approvals", one("SELECT COUNT(*) FROM pending_counts WHERE status='pending'"), "numërime që presin miratimin tuaj", "counting", "urgent")
        add("norms", one("SELECT COUNT(*) FROM norm_versions WHERE status='proposed'") + one("SELECT COUNT(*) FROM price_proposals WHERE status='proposed'"),
            "norma ose çmime që presin miratimin tuaj", "costing")
        add("to_invoice", one("""SELECT COUNT(*) FROM deliveries d WHERE d.invoiced_at IS NULL
                                 AND EXISTS(SELECT 1 FROM movements m WHERE m.delivery_id=d.id GROUP BY m.delivery_id HAVING ABS(SUM(m.qty)) > 0.0005)"""),
            "fletëdërgesa pa faturë (për Pro-Data)", "deliveries")
        stock = stock_summary(db)
        add("out", sum(1 for x in stock if x["min_stock"] > 0 and x["status"] == "out"), "artikuj pa stok", "an-reorder", "urgent")
        add("low", sum(1 for x in stock if x["min_stock"] > 0 and x["status"] == "low"), "artikuj nën minimum", "an-reorder")
        try:
            add("customers", sum(1 for c in ml.customer_rhythm(db) if c["status"] == "late"), "klientë që vonojnë porosinë e zakonshme", "an-ml", "info")
        except Exception:
            pass
        check = json.loads(get_setting(db, "balances_check") or "null")
        if check and not check["ok"]:
            add("balances", check["differences"], "diferenca në kontrollin e natës së stokut", "settings", "urgent")
    if role == "engineer":
        add("norms_mine", one("SELECT COUNT(*) FROM norm_versions WHERE status='rejected' AND proposed_by=? AND decided_at >= date('now','-14 days')",
                              g.user["username"]), "norma tuajat të refuzuara, për t'i rishikuar", "costing", "urgent")
        add("no_norm", one("SELECT COUNT(*) FROM products WHERE active=1 AND norm_id IS NULL AND material_id IS NOT NULL"),
            "artikuj të prodhuar pa normë të miratuar", "costing")
    if role in ("admin", "engineer"):
        late_cmp = one("SELECT COUNT(*) FROM complaints WHERE status='open' AND due_date < ?", today)
        add("cmp_late", late_cmp, "ankesa klientësh pas afatit", "complaints", "urgent", "Klienti pret përgjigjen 8D")
        add("cmp_open", one("SELECT COUNT(*) FROM complaints WHERE status='open'") - late_cmp, "ankesa klientësh të hapura", "complaints")
    if role == "admin":
        try:
            cap = capacity_plan(db, 2)
            over = sum(1 for w in cap["work_centers"] if any(c["over"] for c in w["weeks"]))
            add("cap_over", over, "makina të mbingarkuara këtë javë ose javën që vjen", "capacity", "urgent",
                "Shtyni urdhra ose shtoni turne")
        except Exception:
            pass
    if role in ("admin", "engineer"):
        add("no_routing", one("""SELECT COUNT(DISTINCT o.product_id) FROM production_orders o WHERE o.status IN ('planned','started')
                                 AND NOT EXISTS(SELECT 1 FROM routing_steps s WHERE s.product_id=o.product_id)"""),
            "artikuj në prodhim pa proces teknologjik", "capacity", "info", "Pa proces, ngarkesa e makinave nuk llogaritet")
    if role in ("admin", "engineer", "staff"):
        held = one("""SELECT COUNT(*) FROM lot_status s WHERE s.status='hold'
                      AND (SELECT SUM(b.qty) FROM stock_balances b WHERE b.product_id=s.product_id AND b.lot=s.lot) > 0.0005""")
        add("lots_held", held, "lote të bllokuara nga cilësia", "quality", "todo" if role == "staff" else "urgent",
            "Kontrolloni dhe lironi ose refuzoni" if role != "staff" else "Mos i dërgoni dhe mos i përdorni")
    order = {"urgent": 0, "todo": 1, "info": 2}
    items.sort(key=lambda i: order[i["severity"]])
    return jsonify(role=role, items=items)


# ---------------------------------------------------------------- customers
CUSTOMER_FIELDS = ("nui", "vat_no", "address", "phone", "email")


@app.get("/api/customers")
def list_customers():
    rows = get_db().execute(
        """SELECT c.id, c.name, c.active, c.nui, c.vat_no, c.address, c.phone, c.email, COUNT(m.id) AS issues, MAX(m.created_at) AS last
           FROM customers c LEFT JOIN movements m ON m.customer_id=c.id AND m.kind='OUT'
           GROUP BY c.id ORDER BY c.name""").fetchall()
    return jsonify([dict(r) for r in rows])


@app.put("/api/customers/<int:cid>")
def update_customer(cid):
    """Admin only. Rename or deactivate (inactive customers are not suggested any more)."""
    d = request.get_json(force=True) or {}
    db = get_db()
    before = db.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
    if not before:
        raise ApiError("Klienti nuk u gjet", 404)
    name, active = text(d, "name", required=True), 1 if d.get("active", True) else 0
    extra = {k: text(d, k, default=before[k])[:200] for k in CUSTOMER_FIELDS}
    try:
        db.execute(f"UPDATE customers SET name=?, active=?, {', '.join(k + '=?' for k in CUSTOMER_FIELDS)} WHERE id=?",
                   (name, active, *extra.values(), cid))
    except sqlite3.IntegrityError:
        raise ApiError(f"Klienti '{name}' ekziston", 409)
    audit(db, "customer", cid, "update", name, **diff(dict(before), {"name": name, "active": active, **extra}, ("name", "active", *CUSTOMER_FIELDS)))
    return jsonify(ok=True)


@app.get("/api/analytics/customers")
@cached(stale_ok=True)
def analytics_customers():
    return jsonify(analytics.customers(get_db(), analytics_filter()))


# ---------------------------------------------------------------- stocktake: approvals and the count plan
@app.get("/api/stocktake/pending")
def pending_counts():
    status = request.args.get("status", "pending")
    rows = get_db().execute(
        """SELECT pc.*, p.sku, p.name, p.unit, l.name AS location FROM pending_counts pc
           JOIN products p ON p.id=pc.product_id JOIN locations l ON l.id=pc.location_id
           WHERE pc.status=? ORDER BY pc.id DESC LIMIT 200""", (status,)).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/stocktake/pending/<int:cid>/<any(approve, reject):action>")
def decide_count(cid, action):
    """Admin only. Approve books the difference found at count time; reject drops it (count again)."""
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        c = db.execute("SELECT * FROM pending_counts WHERE id=?", (cid,)).fetchone()
        if not c:
            raise ApiError("Numërimi nuk u gjet", 404)
        if c["status"] != "pending":
            raise ApiError("Ky numërim është vendosur tashmë")
        mid = None
        reason = count_reason(request.get_json(silent=True) or {}) or c["reason"]
        if action == "approve":
            now_loc, now_lot = balance(db, c["product_id"], c["location_id"]), balance(db, c["product_id"], c["location_id"], c["lot"])
            if now_loc + c["delta"] < -1e-9 or (c["lot"] and now_lot + c["delta"] < -1e-9):
                raise ApiError("Stoku ka ndryshuar që nga numërimi dhe korrigjimi do ta çonte nën zero. Refuzojeni dhe numëroni përsëri.")
            note = reason_note(c["note"], reason) + \
                f"Stocktake: counted {c['counted']:g}, system had {c['system_qty']:g} (approved by {g.user['username']})"
            mid = insert_movement(db, c["product_id"], c["location_id"], "ADJUST", c["delta"], c["lot"], c["reference"], note, c["operator"])
            db.execute("INSERT INTO counts(product_id, location_id, lot, system_qty, counted, movement_id, operator, created_at, reason) VALUES (?,?,?,?,?,?,?,?,?)",
                       (c["product_id"], c["location_id"], c["lot"], c["system_qty"], c["counted"], mid, c["operator"], c["created_at"], reason))
        db.execute("UPDATE pending_counts SET status=?, decided_by=?, decided_at=datetime('now','localtime'), movement_id=?, reason=? WHERE id=?",
                   ("approved" if action == "approve" else "rejected", g.user["username"], mid, reason, cid))
        sku = db.execute("SELECT sku FROM products WHERE id=?", (c["product_id"],)).fetchone()["sku"]
        audit(db, "stocktake", cid, action, sku, delta=c["delta"], value=c["value"], counted_by=c["operator"], reason=reason)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(ok=True)


@app.get("/api/stocktake/reasons")
def stocktake_reasons():
    return jsonify([{"code": k, "label": v} for k, v in COUNT_REASONS.items()])


@app.post("/api/counts/<int:cid>/reason")
def set_count_reason(cid):
    """Explain a count difference afterwards (a blind count, or found out later). Admins any count; the person who
    counted their own, for 7 days. The booked movement stays as it is - only the explanation changes."""
    db = get_db()
    d = request.get_json(force=True) or {}
    reason = count_reason(d)
    db.execute("BEGIN IMMEDIATE")
    try:
        c = db.execute("""SELECT c.*, p.sku, julianday('now','localtime') - julianday(c.created_at) AS age FROM counts c
                          JOIN products p ON p.id=c.product_id WHERE c.id=?""", (cid,)).fetchone()
        if not c:
            raise ApiError("Numërimi nuk u gjet", 404)
        if g.user["role"] != "admin" and (c["operator"] != g.user["username"] or c["age"] > 7):
            raise ApiError("Arsyen e ndryshon administratori ose ai që numëroi (brenda 7 ditëve)", 403)
        if abs(c["counted"] - c["system_qty"]) < 0.0005:
            raise ApiError("Ky numërim përputhet me sistemin - nuk ka diferencë për të shpjeguar")
        db.execute("UPDATE counts SET reason=? WHERE id=?", (reason, cid))
        audit(db, "stocktake", cid, "reason", c["sku"], **diff({"reason": c["reason"]}, {"reason": reason}, ["reason"]))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(ok=True)


COUNT_EVERY = {"A": 30, "B": 90, "C": 180, None: 365}   # cycle counting: valuable items more often


@app.get("/api/stocktake/plan")
@cached(stale_ok=True)
def stocktake_plan():
    """Which products are due for counting: A items every 30 days, B every 90, C every 180, the rest once a year."""
    db = get_db()
    stock = stock_summary(db)
    classes = {i["id"]: i["abc"] for i in insights.compute(db, stock)["items"]}
    last = {r["product_id"]: r["d"] for r in db.execute("SELECT product_id, MAX(date(created_at)) AS d FROM counts GROUP BY product_id")}
    pending = {r["product_id"] for r in db.execute("SELECT product_id FROM pending_counts WHERE status='pending'")}
    today = date.today()
    out = []
    for s_ in stock:
        if s_["total"] <= 0 and s_["id"] not in last:
            continue                                          # never counted and nothing on hand: nothing to count
        cls = classes.get(s_["id"])
        every = COUNT_EVERY.get(cls, 365)
        seen = last.get(s_["id"])
        due = (date.fromisoformat(seen) + timedelta(days=every)) if seen else today
        out.append({"id": s_["id"], "sku": s_["sku"], "name": s_["name"], "unit": s_["unit"], "abc": cls, "every_days": every,
                    "last_count": seen, "due": due.isoformat(), "overdue_days": (today - due).days, "on_hand": s_["total"],
                    "locations": [l["location"] for l in s_["locations"]], "pending": s_["id"] in pending})
    out.sort(key=lambda r: (-r["overdue_days"], r["sku"]))
    return jsonify(items=out, due=sum(1 for r in out if r["overdue_days"] >= 0), every=COUNT_EVERY["A"] and
                   {"A": COUNT_EVERY["A"], "B": COUNT_EVERY["B"], "C": COUNT_EVERY["C"], "other": COUNT_EVERY[None]})


# ---------------------------------------------------------------- customer complaints (8D) and supplier ratings
SEVERITY = ("minor", "major", "critical")
D_FIELDS = ("d1_team", "d2_problem", "d3_containment", "d4_root_cause", "d5_action", "d6_verification", "d7_prevention", "d8_closure")


def lot_heats(db, pid, lot):
    """Steel heats a finished lot was made from - also through a subcontractor that turned it into another product."""
    if not lot:
        return []
    return [dict(r) for r in db.execute(
        """SELECT DISTINCT m.lot, m.product_id, p.sku, p.name, (SELECT COUNT(*) FROM lot_files f WHERE f.lot = m.lot) AS certificates
           FROM movements m JOIN production_orders o ON o.id=m.production_id JOIN products p ON p.id=m.product_id
           WHERE m.product_id=o.material_id AND m.lot != '' AND m.kind='OUT'
             AND m.production_id IN (SELECT production_id FROM movements WHERE lot=? AND kind='IN' AND production_id IS NOT NULL
                                     AND product_id IN (SELECT ? UNION SELECT product_id FROM sc_lines WHERE out_product_id=? AND lot=?))""",
        (lot, pid, pid, lot))]


def lot_suppliers(db, pid, lot):
    """Who sold us this lot (goods receipts against purchase orders)."""
    return [dict(r) for r in db.execute(
        """SELECT DISTINCT s.id, s.name, po.number FROM movements m JOIN po_lines pl ON pl.id=m.po_line_id
           JOIN purchase_orders po ON po.id=pl.po_id JOIN suppliers s ON s.id=po.supplier_id
           WHERE m.product_id=? AND m.lot=? AND m.kind='IN'""", (pid, lot))]


def complaint_scope(db, k):
    """How far the problem can reach: who else got the lot, what is left of it, its heats and their suppliers,
    and other finished lots made from the same heats."""
    pid, lot = k["product_id"], k["lot"]
    if not lot:
        return {"customers": [], "on_hand": [], "heats": [], "sibling_lots": [], "suppliers": []}
    customers = [dict(r) for r in db.execute(
        """SELECT c.name, ROUND(-SUM(m.qty), 3) AS qty FROM movements m JOIN customers c ON c.id=m.customer_id
           WHERE m.product_id=? AND m.lot=? AND m.kind IN ('OUT','IN') AND m.complaint_id IS NULL
           GROUP BY c.id HAVING SUM(m.qty) < -0.0005 ORDER BY 2 DESC""", (pid, lot))]
    on_hand = [dict(r) for r in db.execute(
        """SELECT l.name AS location, ROUND(b.qty, 3) AS qty FROM stock_balances b JOIN locations l ON l.id=b.location_id
           WHERE b.product_id=? AND b.lot=? AND b.qty > 0.0005""", (pid, lot))]
    heats = lot_heats(db, pid, lot)
    suppliers = {s["id"]: s for s in lot_suppliers(db, pid, lot)}
    for h in heats:
        h["suppliers"] = lot_suppliers(db, h["product_id"], h["lot"])
        suppliers.update({s["id"]: s for s in h["suppliers"]})
    sibling = []
    if heats:
        marks = ",".join("?" * len(heats))
        sibling = [dict(r) for r in db.execute(
            f"""SELECT DISTINCT o.lot, p.sku, o.number, (SELECT ROUND(SUM(b.qty), 3) FROM stock_balances b WHERE b.product_id=o.product_id
                                                      AND b.lot=o.lot) AS on_hand
                FROM production_orders o JOIN products p ON p.id=o.product_id
                WHERE o.lot IS NOT NULL AND o.lot != ? AND o.id IN (SELECT production_id FROM movements WHERE kind='OUT'
                      AND production_id IS NOT NULL AND lot IN ({marks}))""", [lot] + [h["lot"] for h in heats])]
    return {"customers": customers, "on_hand": on_hand, "heats": heats, "sibling_lots": sibling, "suppliers": list(suppliers.values())}


CMP_SELECT = """SELECT k.*, c.name AS customer, p.sku, p.name AS product, p.unit, d.number AS delivery,
                       (SELECT ROUND(SUM(m.qty), 3) FROM movements m WHERE m.complaint_id=k.id) AS returned
                FROM complaints k JOIN customers c ON c.id=k.customer_id JOIN products p ON p.id=k.product_id
                LEFT JOIN deliveries d ON d.id=k.delivery_id"""


def complaint_row(db, cid):
    k = db.execute(CMP_SELECT + " WHERE k.id=?", (cid,)).fetchone()
    if not k:
        raise ApiError("Ankesa nuk u gjet", 404)
    d = dict(k)
    d["late"] = d["status"] == "open" and bool(d["due_date"]) and d["due_date"] < date.today().isoformat()
    d["steps_done"] = sum(1 for f in D_FIELDS if d[f])
    return d


@app.get("/api/complaints")
def list_complaints():
    db = get_db()
    open_only = request.args.get("status") == "open"
    rows = db.execute(CMP_SELECT + (" WHERE k.status='open'" if open_only else "") + " ORDER BY k.id DESC LIMIT 300").fetchall()
    today = date.today().isoformat()
    out = []
    for r in rows:
        d = dict(r)
        d["late"] = d["status"] == "open" and bool(d["due_date"]) and d["due_date"] < today
        d["steps_done"] = sum(1 for f in D_FIELDS if d[f])
        for f in D_FIELDS:
            del d[f]
        out.append(d)
    return jsonify(out)


@app.get("/api/complaints/<int:cid>")
def get_complaint(cid):
    db = get_db()
    d = complaint_row(db, cid)
    d["scope"] = complaint_scope(db, d)
    st = lot_state(db, d["product_id"], d["lot"])
    d["lot_status"] = st["status"] if st else None
    d["company"] = {k: get_setting(db, k) for k in TEXT_SETTINGS}
    return jsonify(d)


def complaint_fields(d, partial=False):
    out = {}
    if not partial or "defect" in d:
        out["defect"] = text(d, "defect")[:200]
        if not out["defect"]:
            raise ApiError("Shkruani defektin (p.sh. filetë e dëmtuar, zink i hollë)")
    if not partial or "severity" in d:
        out["severity"] = text(d, "severity") or "major"
        if out["severity"] not in SEVERITY:
            raise ApiError("Rëndësia duhet të jetë minor, major ose critical")
    if not partial or "due_date" in d:
        due = text(d, "due_date") or None
        if due:
            try:
                date.fromisoformat(due)
            except ValueError:
                raise ApiError("Afati është i pavlefshëm")
        out["due_date"] = due
    if not partial or "qty" in d:
        out["qty"] = num(d.get("qty"), "Sasia e prekur", 0, required=False)
    if not partial or "customer_ref" in d:
        out["customer_ref"] = text(d, "customer_ref")[:80]
    for f in D_FIELDS:
        if f in d:
            out[f] = text(d, f)[:4000]
    return out


@app.post("/api/complaints")
def create_complaint():
    """Admin and engineer. Body: customer, product_id, lot, delivery_id, customer_ref, qty, defect, severity, due_date
    (default: 10 days), d2_problem, hold_lot (true: what is left of the lot is blocked), client_id."""
    db = get_db()
    d = request.get_json(force=True) or {}
    key = request_key(d)
    db.execute("BEGIN IMMEDIATE")
    try:
        done = replay(db, key)
        if done is not None:
            db.execute("ROLLBACK")
            return done
        cust = customer_id(db, text(d, "customer"))
        if not cust:
            raise ApiError("Shkruani klientin")
        p = product_exists(db, d.get("product_id"))
        lot = text(d, "lot")[:60]
        did = d.get("delivery_id") or None
        if did and not db.execute("SELECT 1 FROM deliveries WHERE id=?", (did,)).fetchone():
            raise ApiError("Fletëdërgesa nuk u gjet", 404)
        f = complaint_fields(d)
        if not f["due_date"]:
            f["due_date"] = (date.today() + timedelta(days=10)).isoformat()
        number = next_number(db, "complaints", "CMP")
        cols = ["number", "customer_id", "product_id", "lot", "delivery_id", "created_by"] + list(f)
        vals = [number, cust, p["id"], lot, did, g.user["username"]] + list(f.values())
        cid = db.execute(f"INSERT INTO complaints({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals).lastrowid
        held = False
        if d.get("hold_lot") is True and lot:
            st = lot_state(db, p["id"], lot)
            if not (st and st["status"] in ("hold", "rejected")):
                set_lot_state(db, p["id"], lot, "hold", "complaint", f"Ankesa {number}: {f['defect']}")
                held = True
        audit(db, "complaint", cid, "create", number, product=p["sku"], lot=lot, held=held)
        resp = remember(db, key, 201, {"id": cid, "number": number, "lot_held": held})
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return resp


@app.post("/api/complaints/<int:cid>/update")
def update_complaint(cid):
    """Admin and engineer fill in the 8D steps (d1_team ... d8_closure) and change defect, severity, due date, qty."""
    db = get_db()
    d = request.get_json(force=True) or {}
    k = complaint_row(db, cid)
    if k["status"] != "open":
        raise ApiError("Ankesa është mbyllur - rihapeni për ta ndryshuar")
    f = complaint_fields(d, partial=True)
    if not f:
        return jsonify(complaint_row(db, cid))
    db.execute(f"UPDATE complaints SET {', '.join(c + '=?' for c in f)} WHERE id=?", list(f.values()) + [cid])
    audit(db, "complaint", cid, "update", k["number"], **diff(k, f, list(f)))
    return jsonify(complaint_row(db, cid))


@app.post("/api/complaints/<int:cid>/status")
def complaint_status(cid):
    """Admin and engineer. status: closed (needs root cause D4 and action D5), rejected (not our fault: needs the reason
    in D8), open (reopen)."""
    db = get_db()
    d = request.get_json(force=True) or {}
    status = text(d, "status")
    if status not in ("open", "closed", "rejected"):
        raise ApiError("Statusi është i pavlefshëm")
    k = complaint_row(db, cid)
    if status == k["status"]:
        raise ApiError("Ankesa e ka tashmë këtë status")
    if status == "closed" and not (k["d4_root_cause"] and k["d5_action"]):
        raise ApiError("Para mbylljes plotësoni shkakun rrënjësor (D4) dhe veprimin korrigjues (D5)")
    if status == "rejected" and not k["d8_closure"]:
        raise ApiError("Shkruani te D8 pse ankesa nuk pranohet")
    if status == "open":
        db.execute("UPDATE complaints SET status='open', closed_by=NULL, closed_at=NULL WHERE id=?", (cid,))
    else:
        db.execute("UPDATE complaints SET status=?, closed_by=?, closed_at=datetime('now','localtime') WHERE id=?",
                   (status, g.user["username"], cid))
    audit(db, "complaint", cid, status, k["number"])
    return jsonify(complaint_row(db, cid))


@app.post("/api/complaints/<int:cid>/return")
def complaint_return(cid):
    """Staff and admin book the goods the customer sent back: they come in under the complaint's lot and the lot is held.
    Body: qty, location_id, client_id."""
    db = get_db()
    d = request.get_json(force=True) or {}
    key = request_key(d)
    db.execute("BEGIN IMMEDIATE")
    try:
        done = replay(db, key)
        if done is not None:
            db.execute("ROLLBACK")
            return done
        k = complaint_row(db, cid)
        if k["status"] != "open":
            raise ApiError("Ankesa është mbyllur")
        qty = num(d.get("qty"), "Sasia e kthyer", 0.001)
        check_whole(db, k["product_id"], qty, "Sasia e kthyer")
        lid = d.get("location_id")
        require_location(db, lid)
        insert_movement(db, k["product_id"], lid, "IN", qty, k["lot"], k["number"], "Kthyer nga klienti (ankesë)", g.user["username"],
                        customer=k["customer_id"], complaint_id=cid)
        if k["lot"]:
            st = lot_state(db, k["product_id"], k["lot"])
            if not (st and st["status"] in ("hold", "rejected")):
                set_lot_state(db, k["product_id"], k["lot"], "hold", "complaint", f"Kthim nga klienti, ankesa {k['number']}")
        audit(db, "complaint", cid, "return", k["number"], qty=qty)
        resp = remember(db, key, 201, {"returned": complaint_row(db, cid)["returned"]})
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return resp


@app.get("/api/supplier-ratings")
def supplier_ratings():
    """Per supplier over the last `days` (default 365): purchase orders on time, incoming inspections passed, and customer
    complaints traced back to their material. Score = average of the two rates, minus 10 points per complaint."""
    db = get_db()
    days = int(num(request.args.get("days") or 365, "Ditët", 1, places=0))
    since = (date.today() - timedelta(days=days)).isoformat()
    out = {}

    def row(sid, name):
        return out.setdefault(sid, {"id": sid, "name": name, "orders": 0, "on_time": 0, "inspections": 0, "passed": 0, "complaints": []})

    for r in db.execute(
            """SELECT s.id, s.name, po.id AS po_id, po.expected_date, MIN(m.created_at) AS first_in
               FROM purchase_orders po JOIN suppliers s ON s.id=po.supplier_id JOIN po_lines pl ON pl.po_id=po.id
               JOIN movements m ON m.po_line_id=pl.id AND m.kind='IN' AND m.reversal_of IS NULL
               GROUP BY po.id HAVING first_in >= ?""", (since,)):
        x = row(r["id"], r["name"])
        if r["expected_date"]:
            x["orders"] += 1
            x["on_time"] += r["first_in"][:10] <= r["expected_date"]
    for r in db.execute("SELECT product_id, lot, result FROM inspections WHERE stage='incoming' AND created_at >= ?", (since,)):
        for sup in lot_suppliers(db, r["product_id"], r["lot"]):
            x = row(sup["id"], sup["name"])
            x["inspections"] += 1
            x["passed"] += r["result"] == "pass"
    for k in db.execute("SELECT * FROM complaints WHERE created_at >= ? AND status != 'rejected'", (since,)):
        sups = {s["id"]: s for s in lot_suppliers(db, k["product_id"], k["lot"])} if k["lot"] else {}
        for h in lot_heats(db, k["product_id"], k["lot"]):
            sups.update({s["id"]: s for s in lot_suppliers(db, h["product_id"], h["lot"])})
        for sup in sups.values():
            row(sup["id"], sup["name"])["complaints"].append(k["number"])
    for x in out.values():
        x["on_time_pct"] = round(x["on_time"] / x["orders"] * 100) if x["orders"] else None
        x["pass_pct"] = round(x["passed"] / x["inspections"] * 100) if x["inspections"] else None
        rates = [v for v in (x["on_time_pct"], x["pass_pct"]) if v is not None]
        x["score"] = max(0, round(sum(rates) / len(rates)) - 10 * len(x["complaints"])) if rates else None
        x["grade"] = None if x["score"] is None else "A" if x["score"] >= 90 else "B" if x["score"] >= 75 else "C"
    return jsonify(days=days, suppliers=sorted(out.values(), key=lambda x: (x["score"] is None, -(x["score"] or 0), x["name"])))


# ---------------------------------------------------------------- subcontracting (plating, heat treatment)
SC_OPEN = ("sent", "partial")


def kg_for(p, qty):
    if p["unit"] == "kg":
        return qty
    return round(qty * p["kg_per_1000"] / 1000, 3) if p["kg_per_1000"] else None


def subcontractor_location(db, sup):
    """Stock at a subcontractor is still ours: it sits at a location for that supplier."""
    row = db.execute("SELECT id, active FROM locations WHERE supplier_id=?", (sup["id"],)).fetchone()
    if row:
        if not row["active"]:
            db.execute("UPDATE locations SET active=1 WHERE id=?", (row["id"],))
        return row["id"]
    name = f"Te kooperanti · {sup['name']}"
    if db.execute("SELECT 1 FROM locations WHERE name=?", (name,)).fetchone():
        name = f"{name} ({sup['id']})"
    return db.execute("INSERT INTO locations(name, supplier_id) VALUES (?,?)", (name, sup["id"])).lastrowid


def sc_line_rows(db, sc_id):
    return [dict(r) for r in db.execute(
        """SELECT l.*, p.sku, p.name, p.unit, p.unit_cost, o.sku AS out_sku, o.name AS out_name, o.unit AS out_unit,
                  COALESCE((SELECT SUM(qty) FROM sc_returns r WHERE r.sc_line_id=l.id AND r.kind='return'), 0) AS returned,
                  COALESCE((SELECT SUM(kg) FROM sc_returns r WHERE r.sc_line_id=l.id AND r.kind='return'), 0) AS kg_returned,
                  COALESCE((SELECT SUM(qty) FROM sc_returns r WHERE r.sc_line_id=l.id AND r.kind IN ('loss','cancel')), 0) AS written_off
           FROM sc_lines l JOIN products p ON p.id=l.product_id JOIN products o ON o.id=l.out_product_id WHERE l.sc_id=? ORDER BY l.id""", (sc_id,))]


def weight_diff(kg_sent, qty_sent, qty_back, kg_back):
    """% the returned weight differs from the sent weight for the same quantity (plating adds a little; losses show)."""
    if not qty_back or not kg_back or not kg_sent or not qty_sent:
        return None
    expect = kg_sent * qty_back / qty_sent
    pct = (kg_back - expect) / expect * 100
    return math.copysign(math.floor(abs(pct) * 10 + 0.5) / 10, pct)   # half up, as the page rounds it


def refresh_sc_status(db, sc_id):
    lines = sc_line_rows(db, sc_id)
    if all(l["returned"] + l["written_off"] >= l["qty"] - 1e-9 for l in lines):
        status = "received"
    elif any(l["returned"] > 0 for l in lines):
        status = "partial"
    else:
        status = "sent"
    db.execute("UPDATE subcontract_orders SET status=? WHERE id=? AND status IN ('sent','partial','received')", (status, sc_id))


SC_SELECT = """SELECT o.*, s.name AS supplier, l.name AS location FROM subcontract_orders o JOIN suppliers s ON s.id=o.supplier_id
               JOIN locations l ON l.id=o.location_id"""


def sc_dict(db, row):
    d = dict(row)
    tol = float(get_setting(db, "sc_weight_tol_pct") or 0)
    d["lines"] = sc_line_rows(db, row["id"])
    for l in d["lines"]:
        l["remaining"] = round(max(l["qty"] - l["returned"] - l["written_off"], 0), 3)
        l["weight_diff_pct"] = weight_diff(l["kg"], l["qty"], l["returned"], l["kg_returned"])
        l["weight_flag"] = l["weight_diff_pct"] is not None and tol > 0 and abs(l["weight_diff_pct"]) > tol
    d["kg_sent"] = round(sum(l["kg"] for l in d["lines"]), 3)
    d["kg_returned"] = round(sum(l["kg_returned"] for l in d["lines"]), 3)
    d["service_cost"] = round(d["kg_returned"] * d["price_per_kg"], 2) if d["price_per_kg"] else None
    d["late"] = d["status"] in SC_OPEN and bool(d["expected_date"]) and d["expected_date"] < date.today().isoformat()
    d["weight_flag"] = any(l["weight_flag"] for l in d["lines"])
    d["weight_tolerance_pct"] = tol
    return d


def lot_processes(db, lot):
    """The outside processing steps a lot went through (for the trace and the certificate)."""
    return [dict(r) for r in db.execute(
        """SELECT o.id, o.number, o.process, s.name AS supplier, o.created_at AS sent_at, o.status, l.product_id, l.out_product_id,
                  p.sku, q.sku AS out_sku, l.qty, (SELECT MAX(created_at) FROM sc_returns r WHERE r.sc_line_id=l.id AND r.kind='return') AS returned_at
           FROM sc_lines l JOIN subcontract_orders o ON o.id=l.sc_id JOIN suppliers s ON s.id=o.supplier_id
           JOIN products p ON p.id=l.product_id JOIN products q ON q.id=l.out_product_id
           WHERE l.lot = ? COLLATE NOCASE AND o.status != 'cancelled' ORDER BY o.id""", (lot,))]


@app.get("/api/subcontracts")
def list_subcontracts():
    db = get_db()
    open_only = request.args.get("status") == "open"
    rows = db.execute(SC_SELECT + (" WHERE o.status IN ('sent','partial')" if open_only else "") + " ORDER BY o.id DESC LIMIT 300").fetchall()
    out = []
    for r in rows:
        d = sc_dict(db, r)
        d["products"] = ", ".join(sorted({l["sku"] for l in d["lines"]}))
        d["qty"] = round(sum(l["qty"] for l in d["lines"]), 3)
        d["returned"] = round(sum(l["returned"] for l in d["lines"]), 3)
        del d["lines"]
        out.append(d)
    return jsonify(out)


@app.get("/api/subcontracts/<int:sc_id>")
def get_subcontract(sc_id):
    db = get_db()
    row = db.execute(SC_SELECT + " WHERE o.id=?", (sc_id,)).fetchone()
    if not row:
        raise ApiError("Dërgesa nuk u gjet", 404)
    d = sc_dict(db, row)
    d["returns"] = [dict(r) for r in db.execute(
        """SELECT r.*, l.lot AS sent_lot, p.sku, loc.name AS location FROM sc_returns r JOIN sc_lines l ON l.id=r.sc_line_id
           JOIN products p ON p.id=l.out_product_id LEFT JOIN locations loc ON loc.id=r.location_id
           WHERE l.sc_id=? ORDER BY r.id""", (sc_id,))]
    return jsonify(d)


@app.post("/api/subcontracts")
def create_subcontract():
    """Staff and admin, when the goods leave. Body: supplier_id, process, price_per_kg, expected_date, note,
    lines [{product_id, out_product_id (what comes back; default the same), location_id, lot, qty, kg}], client_id.
    The goods move to the subcontractor's location; they are still ours until they come back."""
    db = get_db()
    d = request.get_json(force=True) or {}
    key = request_key(d)
    db.execute("BEGIN IMMEDIATE")
    try:
        done = replay(db, key)
        if done is not None:
            db.execute("ROLLBACK")
            return done
        sup = db.execute("SELECT * FROM suppliers WHERE id=?", (d.get("supplier_id"),)).fetchone()
        if not sup:
            raise ApiError("Zgjidhni kooperantin (furnitorin)")
        if not sup["active"]:
            raise ApiError("Furnitori është joaktiv")
        process = text(d, "process")[:80]
        if not process:
            raise ApiError("Shkruani procesin (p.sh. zinkim, trajtim termik)")
        price = num(d.get("price_per_kg"), "Çmimi për kg", 0, required=False, places=4)
        expected = text(d, "expected_date") or None
        if expected:
            try:
                date.fromisoformat(expected)
            except ValueError:
                raise ApiError("Data e kthimit është e pavlefshme")
        to_loc = subcontractor_location(db, sup)
        lines = []
        for i, l in enumerate(d.get("lines") if isinstance(d.get("lines"), list) else [], start=1):
            if not isinstance(l, dict) or l.get("qty") in (None, "", 0, "0"):
                continue
            p = require_product(db, l.get("product_id"))
            out_p = require_product(db, l.get("out_product_id") or p["id"])
            qty = num(l.get("qty"), f"Sasia ({p['sku']})", 0.001)
            check_whole(db, p["id"], qty, f"Sasia ({p['sku']})")
            lid, lot = l.get("location_id"), text(l, "lot")
            require_location(db, lid)
            if int(lid) == to_loc:
                raise ApiError(f"{p['sku']}: malli është tashmë te kooperanti")
            st = lot_state(db, p["id"], lot)
            if st and st["status"] in ("hold", "rejected"):
                raise ApiError(f"Loti {lot} është {'i bllokuar' if st['status'] == 'hold' else 'i refuzuar'} nga cilësia - nuk dërgohet për përpunim")
            kg = num(l.get("kg"), f"Pesha ({p['sku']})", 0.001, required=False)
            kg = kg or kg_for(p, qty)
            if not kg:
                raise ApiError(f"{p['sku']}: shkruani peshën në kg (artikulli nuk ka peshë për 1.000 copë)")
            lines.append((p, out_p, lid, lot, qty, kg))
        if not lines:
            raise ApiError("Shtoni së paku një artikull me sasi")
        need = {}
        for p, out_p, lid, lot, qty, kg in lines:
            need[(p["id"], lid, lot)] = need.get((p["id"], lid, lot), 0) + qty
        for (pid, lid, lot), qty in need.items():
            have = available(db, pid, lid, lot)
            if qty > have + 1e-9:
                sku = db.execute("SELECT sku FROM products WHERE id=?", (pid,)).fetchone()["sku"]
                raise ApiError(f"{sku}{' (loti ' + lot + ')' if lot else ''}: {have:g} në dispozicion, {qty:g} të kërkuara")
        number = next_number(db, "subcontract_orders", "SC")
        sc_id = db.execute("""INSERT INTO subcontract_orders(number, supplier_id, location_id, process, price_per_kg, expected_date, note, created_by)
                              VALUES (?,?,?,?,?,?,?,?)""",
                           (number, sup["id"], to_loc, process, price, expected, text(d, "note")[:500], g.user["username"])).lastrowid
        reference = f"{number} / {process}"
        for p, out_p, lid, lot, qty, kg in lines:
            line_id = db.execute("INSERT INTO sc_lines(sc_id, product_id, out_product_id, lot, qty, kg) VALUES (?,?,?,?,?,?)",
                                 (sc_id, p["id"], out_p["id"], lot, qty, kg)).lastrowid
            tid = uuid.uuid4().hex[:12]
            insert_movement(db, p["id"], lid, "TRANSFER_OUT", -qty, lot, reference, f"Te {sup['name']}", g.user["username"], tid, sc_line_id=line_id)
            insert_movement(db, p["id"], to_loc, "TRANSFER_IN", qty, lot, reference, f"Te {sup['name']}", g.user["username"], tid, sc_line_id=line_id)
        audit(db, "subcontract", sc_id, "send", number, supplier=sup["name"], process=process, lines=len(lines))
        resp = remember(db, key, 201, {"id": sc_id, "number": number})
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return resp


@app.post("/api/subcontracts/<int:sc_id>/receive")
def receive_subcontract(sc_id):
    """Staff and admin, when goods come back. Body: returns [{line_id, qty, kg, location_id, lot}], note, client_id.
    The same product moves back; a different one (plated, hardened) is booked out of the sent product and into the new one,
    same lot unless another is given, at the sent cost plus the processing price per kg. Weights off by more than the
    tolerance are reported back."""
    db = get_db()
    d = request.get_json(force=True) or {}
    key = request_key(d)
    db.execute("BEGIN IMMEDIATE")
    try:
        done = replay(db, key)
        if done is not None:
            db.execute("ROLLBACK")
            return done
        o = db.execute(SC_SELECT + " WHERE o.id=?", (sc_id,)).fetchone()
        if not o:
            raise ApiError("Dërgesa nuk u gjet", 404)
        if o["status"] not in SC_OPEN:
            raise ApiError("Kjo dërgesë nuk pret më kthim")
        own = {l["id"]: l for l in sc_line_rows(db, sc_id)}
        tol = float(get_setting(db, "sc_weight_tol_pct") or 0)
        booked, warnings, operator = 0, [], g.user["username"]
        for r in d.get("returns") if isinstance(d.get("returns"), list) else []:
            if not isinstance(r, dict) or r.get("qty") in (None, "", 0, "0"):
                continue
            try:
                l = own[int(r.get("line_id"))]
            except (TypeError, ValueError, KeyError):
                raise ApiError("Rreshti nuk i përket kësaj dërgese")
            qty = num(r.get("qty"), f"Sasia ({l['out_sku']})", 0.001)
            check_whole(db, l["out_product_id"], qty, f"Sasia ({l['out_sku']})")
            remaining = l["qty"] - l["returned"] - l["written_off"]
            if qty > remaining + 1e-9:
                raise ApiError(f"{l['out_sku']}: presin kthim vetëm {remaining:g}")
            have = available(db, l["product_id"], o["location_id"], l["lot"])
            if qty > have + 1e-9:
                raise ApiError(f"{l['sku']}: te kooperanti janë vetëm {have:g}")
            lid = r.get("location_id")
            require_location(db, lid)
            if int(lid) == o["location_id"]:
                raise ApiError("Zgjidhni lokacionin ku hyn malli te ne")
            kg = num(r.get("kg"), f"Pesha ({l['out_sku']})", 0.001, required=False)
            diff = weight_diff(l["kg"], l["qty"], qty, kg)
            if diff is not None and tol > 0 and abs(diff) > tol:
                warnings.append(f"{l['out_sku']}{' loti ' + l['lot'] if l['lot'] else ''}: pesha ndryshon {diff:+g}% nga ajo e dërguar")
            reference, note = f"{o['number']} / {o['process']}", text(d, "note")
            per_unit = (o["price_per_kg"] or 0) * (kg if kg else l["kg"] * qty / l["qty"]) / qty
            if l["out_product_id"] == l["product_id"]:
                lot = l["lot"]
                tid = uuid.uuid4().hex[:12]
                insert_movement(db, l["product_id"], o["location_id"], "TRANSFER_OUT", -qty, lot, reference, note, operator, tid,
                                sc_line_id=l["id"], qc_check=False)
                insert_movement(db, l["product_id"], lid, "TRANSFER_IN", qty, lot, reference, note, operator, tid, sc_line_id=l["id"])
                if per_unit:                    # the processing adds to what the stock is worth
                    on_hand = max(product_on_hand(db, l["product_id"]), qty)
                    old = l["unit_cost"] or 0
                    record_cost(db, l["product_id"], round(old + per_unit * qty / on_hand, 6), "subcontract")
            else:
                lot = text(r, "lot") or l["lot"]
                insert_movement(db, l["product_id"], o["location_id"], "OUT", -qty, l["lot"], reference, note, operator,
                                sc_line_id=l["id"], qc_check=False)
                cost = (l["unit_cost"] or 0) + per_unit if (l["unit_cost"] or per_unit) else None
                cost = receipt_cost(db, l["out_product_id"], qty, round(cost, 6) if cost is not None else None, "subcontract")
                insert_movement(db, l["out_product_id"], lid, "IN", qty, lot, reference, note, operator, unit_cost=cost, sc_line_id=l["id"])
            db.execute("INSERT INTO sc_returns(sc_line_id, kind, qty, kg, location_id, lot, note, created_by) VALUES (?,?,?,?,?,?,?,?)",
                       (l["id"], "return", qty, kg, lid, lot, note[:500], operator))
            l["returned"] += qty
            booked += 1
        if not booked:
            raise ApiError("Shkruani sasinë që u kthye për së paku një rresht")
        refresh_sc_status(db, sc_id)
        status = db.execute("SELECT status FROM subcontract_orders WHERE id=?", (sc_id,)).fetchone()["status"]
        audit(db, "subcontract", sc_id, "receive", o["number"], lines=booked, warnings=warnings)
        resp = remember(db, key, 201, {"status": status, "warnings": warnings})
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return resp


@app.post("/api/subcontracts/<int:sc_id>/close")
def close_subcontract(sc_id):
    """Admin. Body: action 'close' (what has not come back is written off as lost at the subcontractor) or
    'cancel' (nothing came back yet: everything moves back where it was sent from), reason."""
    db = get_db()
    d = request.get_json(force=True) or {}
    action, reason = text(d, "action"), text(d, "reason")[:300]
    if action not in ("close", "cancel"):
        raise ApiError("Veprimi duhet të jetë 'close' ose 'cancel'")
    db.execute("BEGIN IMMEDIATE")
    try:
        o = db.execute(SC_SELECT + " WHERE o.id=?", (sc_id,)).fetchone()
        if not o:
            raise ApiError("Dërgesa nuk u gjet", 404)
        if o["status"] not in SC_OPEN:
            raise ApiError("Kjo dërgesë është mbyllur tashmë")
        lines = sc_line_rows(db, sc_id)
        if action == "cancel" and any(l["returned"] > 0 for l in lines):
            raise ApiError("Një pjesë është kthyer tashmë - mbylleni në vend që ta anuloni")
        if action == "close" and not reason:
            raise ApiError("Shkruani arsyen (p.sh. skrap te kooperanti)")
        operator, reference = g.user["username"], f"{o['number']} / {o['process']}"
        for l in lines:
            left = round(l["qty"] - l["returned"] - l["written_off"], 3)
            if left <= 0.0005:
                continue
            left = min(left, max(available(db, l["product_id"], o["location_id"], l["lot"]), 0))
            if left <= 0.0005:
                continue
            if action == "cancel":
                back = db.execute("""SELECT location_id FROM movements WHERE sc_line_id=? AND kind='TRANSFER_OUT' ORDER BY id LIMIT 1""",
                                  (l["id"],)).fetchone()["location_id"]
                tid = uuid.uuid4().hex[:12]
                insert_movement(db, l["product_id"], o["location_id"], "TRANSFER_OUT", -left, l["lot"], reference, "Anuluar", operator, tid,
                                sc_line_id=l["id"], qc_check=False)
                insert_movement(db, l["product_id"], back, "TRANSFER_IN", left, l["lot"], reference, "Anuluar", operator, tid, sc_line_id=l["id"])
            else:
                insert_movement(db, l["product_id"], o["location_id"], "OUT", -left, l["lot"], reference, f"Humbje te kooperanti: {reason}",
                                operator, sc_line_id=l["id"], qc_check=False)
            db.execute("INSERT INTO sc_returns(sc_line_id, kind, qty, note, created_by) VALUES (?,?,?,?,?)",
                       (l["id"], "cancel" if action == "cancel" else "loss", left, reason, operator))
        status = "cancelled" if action == "cancel" else "closed"
        db.execute("UPDATE subcontract_orders SET status=?, closed_by=?, closed_at=datetime('now','localtime'), close_reason=? WHERE id=?",
                   (status, operator, reason, sc_id))
        audit(db, "subcontract", sc_id, action, o["number"], reason=reason)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(status=status)


# ---------------------------------------------------------------- lot quality: inspection plans, inspections, holds
STAGES = ("incoming", "in_process", "final")
LOT_DECISIONS = ("hold", "released", "rejected")


def plan_rows(db, pid):
    return [dict(r) for r in db.execute("""SELECT id, characteristic, spec_min, spec_max, unit, method FROM inspection_plans
                                           WHERE product_id=? ORDER BY position, id""", (pid,))]


def spec_fields(it, i):
    name = text(it, "characteristic")[:80]
    lo = num(it.get("spec_min"), f"{name or 'Rreshti ' + str(i)}: min", required=False, places=4)
    hi = num(it.get("spec_max"), f"{name or 'Rreshti ' + str(i)}: max", required=False, places=4)
    if lo is not None and hi is not None and lo > hi:
        raise ApiError(f"{name}: minimumi është më i madh se maksimumi")
    return name, lo, hi, text(it, "unit")[:20], text(it, "method")[:80]


def product_exists(db, pid):
    p = db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not p:
        raise ApiError("Artikulli nuk u gjet", 404)
    return p


@app.get("/api/inspection-plans/<int:pid>")
def get_inspection_plan(pid):
    db = get_db()
    product_exists(db, pid)
    return jsonify(plan_rows(db, pid))


@app.post("/api/inspection-plans/<int:pid>")
def save_inspection_plan(pid):
    """Admin and engineer: replace what is checked on this product. Body: items [{characteristic, spec_min, spec_max, unit, method}]."""
    db = get_db()
    d = request.get_json(force=True) or {}
    items = d.get("items") if isinstance(d.get("items"), list) else []
    rows = []
    for i, it in enumerate(items, start=1):
        if isinstance(it, dict) and text(it, "characteristic"):
            rows.append(spec_fields(it, i))
    if len(rows) > 60:
        raise ApiError("Së shumti 60 karakteristika për artikull")
    db.execute("BEGIN IMMEDIATE")
    try:
        p = product_exists(db, pid)
        before = len(plan_rows(db, pid))
        db.execute("DELETE FROM inspection_plans WHERE product_id=?", (pid,))
        db.executemany("""INSERT INTO inspection_plans(product_id, characteristic, spec_min, spec_max, unit, method, position)
                          VALUES (?,?,?,?,?,?,?)""", [(pid, *r, n) for n, r in enumerate(rows)])
        audit(db, "inspection_plan", pid, "update", p["sku"], checks=[before, len(rows)])
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(plan_rows(db, pid))


def set_lot_state(db, pid, lot, status, source, reason, inspection_id=None):
    db.execute("""INSERT INTO lot_status(product_id, lot, status, source, reason, inspection_id, updated_by) VALUES (?,?,?,?,?,?,?)
                  ON CONFLICT(product_id, lot) DO UPDATE SET status=excluded.status, source=excluded.source, reason=excluded.reason,
                  inspection_id=excluded.inspection_id, updated_by=excluded.updated_by, updated_at=datetime('now','localtime')""",
               (pid, lot, status, source, reason[:300], inspection_id, g.user["username"]))


def inspection_dict(db, iid):
    i = db.execute("""SELECT i.*, p.sku, p.name AS product, p.unit FROM inspections i JOIN products p ON p.id=i.product_id
                      WHERE i.id=?""", (iid,)).fetchone()
    if not i:
        raise ApiError("Kontrolli nuk u gjet", 404)
    res = [dict(r) for r in db.execute("""SELECT characteristic, spec_min, spec_max, unit, method, value, ok FROM inspection_results
                                          WHERE inspection_id=? ORDER BY id""", (iid,))]
    for r in res:
        r["ok"] = bool(r["ok"])
    return {**dict(i), "results": res}


@app.post("/api/inspections")
def create_inspection():
    """Staff, engineer and admin record a check of a lot. Body: product_id, lot, stage (incoming / in_process / final),
    results [{characteristic, spec_min, spec_max, unit, method, value | ok}], result (pass / fail; needed when nothing is
    measured, and 'fail' always wins), sample_size, note, client_id. A failed check puts the lot on hold; a pass releases a lot
    that was only waiting for its check."""
    db = get_db()
    d = request.get_json(force=True) or {}
    key = request_key(d)
    db.execute("BEGIN IMMEDIATE")
    try:
        done = replay(db, key)
        if done is not None:
            db.execute("ROLLBACK")
            return done
        p = product_exists(db, d.get("product_id"))
        lot = text(d, "lot")[:60]
        if not lot:
            raise ApiError("Shkruani lotin që kontrollohet")
        stage = text(d, "stage") or "final"
        if stage not in STAGES:
            raise ApiError("Faza e kontrollit është e pavlefshme")
        results = []
        for i, it in enumerate(d.get("results") if isinstance(d.get("results"), list) else [], start=1):
            if not isinstance(it, dict) or not text(it, "characteristic"):
                continue
            name, lo, hi, unit, method = spec_fields(it, i)
            value = num(it.get("value"), name, required=False, places=4)
            if value is not None:
                ok = (lo is None or value >= lo - 1e-9) and (hi is None or value <= hi + 1e-9)
            elif it.get("ok") in (True, False):
                ok = it["ok"]
            else:
                continue                       # not measured
            results.append((name, lo, hi, unit, method, value, int(ok)))
        asked = text(d, "result")
        if asked not in ("", "pass", "fail"):
            raise ApiError("Rezultati duhet të jetë 'pass' ose 'fail'")
        if results:
            result = "fail" if asked == "fail" or not all(r[6] for r in results) else "pass"
        elif asked:
            result = asked
        else:
            raise ApiError("Shkruani matjet ose zgjidhni rezultatin")
        sample = num(d.get("sample_size"), "Mostra", 1, required=False, places=0)
        number = next_number(db, "inspections", "QC")
        cur = db.execute("""INSERT INTO inspections(number, product_id, lot, stage, result, sample_size, note, created_by)
                            VALUES (?,?,?,?,?,?,?,?)""",
                         (number, p["id"], lot, stage, result, int(sample) if sample else None, text(d, "note")[:500], g.user["username"]))
        iid = cur.lastrowid
        db.executemany("""INSERT INTO inspection_results(inspection_id, characteristic, spec_min, spec_max, unit, method, value, ok)
                          VALUES (?,?,?,?,?,?,?,?)""", [(iid, *r) for r in results])
        st = lot_state(db, p["id"], lot)
        if result == "fail" and not (st and st["status"] == "rejected"):
            bad = ", ".join(r[0] for r in results if not r[6])
            set_lot_state(db, p["id"], lot, "hold", "inspection", f"{number} dështoi" + (f": {bad}" if bad else ""), iid)
        elif result == "pass" and st and st["status"] == "hold" and st["source"] == "receipt":
            set_lot_state(db, p["id"], lot, "released", "inspection", f"{number} kaloi", iid)
        audit(db, "inspection", iid, "create", f"{number} {p['sku']} {lot}", result=result, stage=stage)
        st = lot_state(db, p["id"], lot)
        resp = remember(db, key, 201, {"id": iid, "number": number, "result": result, "lot_status": st["status"] if st else None})
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return resp


@app.get("/api/inspections")
def list_inspections():
    db = get_db()
    where, args = [], []
    if request.args.get("lot"):
        where.append("i.lot = ?")
        args.append(request.args["lot"].strip())
    if request.args.get("product_id"):
        where.append("i.product_id = ?")
        args.append(request.args["product_id"])
    rows = db.execute(f"""SELECT i.id, i.number, i.product_id, p.sku, p.name AS product, i.lot, i.stage, i.result, i.created_by, i.created_at,
                                 (SELECT COUNT(*) FROM inspection_results r WHERE r.inspection_id=i.id) AS checks,
                                 (SELECT COUNT(*) FROM inspection_results r WHERE r.inspection_id=i.id AND r.ok=0) AS failed
                          FROM inspections i JOIN products p ON p.id=i.product_id
                          {"WHERE " + " AND ".join(where) if where else ""} ORDER BY i.id DESC LIMIT 300""", args)
    return jsonify([dict(r) for r in rows])


@app.get("/api/inspections/<int:iid>")
def get_inspection(iid):
    return jsonify(inspection_dict(get_db(), iid))


@app.post("/api/lots/status")
def change_lot_status():
    """Put a lot on hold (staff, engineer, admin), or release or reject it (engineer, admin).
    Body: product_id, lot, status (hold / released / rejected), reason (needed for hold and reject)."""
    db = get_db()
    d = request.get_json(force=True) or {}
    status, reason = text(d, "status"), text(d, "reason")[:300]
    if status not in LOT_DECISIONS:
        raise ApiError("Statusi i lotit është i pavlefshëm")
    if status != "hold" and g.user["role"] not in ("admin", "engineer"):
        raise ApiError("Lotin e liron ose e refuzon vetëm admini ose inxhinieri", 403)
    if status != "released" and not reason:
        raise ApiError("Shkruani arsyen")
    db.execute("BEGIN IMMEDIATE")
    try:
        p = product_exists(db, d.get("product_id"))
        lot = text(d, "lot")[:60]
        if not lot:
            raise ApiError("Shkruani lotin")
        st = lot_state(db, p["id"], lot)
        if not st and status == "released":
            raise ApiError("Ky lot nuk është i bllokuar")
        set_lot_state(db, p["id"], lot, status, "manual", reason)
        audit(db, "lot", p["id"], status, f"{p['sku']} {lot}", reason=reason, before=st["status"] if st else None)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(product_id=p["id"], lot=lot, status=status)


@app.get("/api/quality")
def quality_overview():
    """The quality page: lots on hold or rejected that still have stock, recent inspections, and products with a plan."""
    db = get_db()
    lots = [dict(r) for r in db.execute(
        """SELECT s.product_id, p.sku, p.name, p.unit, s.lot, s.status, s.source, s.reason, s.updated_by, s.updated_at,
                  (SELECT ROUND(SUM(b.qty), 3) FROM stock_balances b WHERE b.product_id=s.product_id AND b.lot=s.lot) AS on_hand,
                  (SELECT GROUP_CONCAT(l.name, ', ') FROM stock_balances b JOIN locations l ON l.id=b.location_id
                   WHERE b.product_id=s.product_id AND b.lot=s.lot AND b.qty > 0.0005) AS locations
           FROM lot_status s JOIN products p ON p.id=s.product_id
           WHERE s.status IN ('hold','rejected') ORDER BY s.status DESC, s.updated_at DESC""")]
    lots = [l for l in lots if l["status"] == "hold" or (l["on_hand"] or 0) > 0.0005]
    plans = [dict(r) for r in db.execute(
        """SELECT p.id, p.sku, p.name, COUNT(ip.id) AS checks FROM inspection_plans ip JOIN products p ON p.id=ip.product_id
           GROUP BY p.id ORDER BY p.sku""")]
    return jsonify(lots=lots, inspections=list_inspections().get_json()[:100], plans=plans,
                   hold_new_lots=get_setting(db, "qc_hold_new_lots") == "1")


@app.get("/api/deliveries/<int:did>/certificate")
def delivery_certificate(did):
    """Inspection certificate for a delivery (EN 10204): per delivered lot, the latest passed check with its measured values
    and, for parts made here, the steel heats they were made from. Type 3.1 when every lot has measured results, else 2.2."""
    db = get_db()
    dn = delivery_dict(db, did)
    measured_all = True
    for l in dn["lines"]:
        for x in l["lots"]:
            x["inspection"], x["heats"], x["qc"] = None, [], None
            if not x["lot"]:
                measured_all = False
                continue
            st = lot_state(db, l["product_id"], x["lot"])
            x["qc"] = st["status"] if st else None
            row = db.execute("""SELECT id FROM inspections WHERE product_id=? AND lot=? AND result='pass'
                                ORDER BY stage='final' DESC, id DESC LIMIT 1""", (l["product_id"], x["lot"])).fetchone()
            if row:
                x["inspection"] = inspection_dict(db, row["id"])
            if not (x["inspection"] and x["inspection"]["results"]):
                measured_all = False
            x["heats"] = lot_heats(db, l["product_id"], x["lot"])
            x["processes"] = [p for p in lot_processes(db, x["lot"]) if p["out_product_id"] == l["product_id"]]
    dn["suggested_type"] = "3.1" if measured_all and dn["lines"] else "2.2"
    return jsonify(dn)


# ---------------------------------------------------------------- lot traceability and certificates
FILE_TYPES = {"application/pdf", "image/jpeg", "image/png", "image/webp"}
MAX_FILE = 10 * 1024 * 1024


@app.get("/api/trace")
def trace_lot():
    """Everything about a lot / heat number, across products: where it came from (supplier order, receipt),
    where it went (customers, references), what is left where, and its certificates."""
    lot = request.args.get("lot", "").strip()
    if not lot:
        raise ApiError("Shkruani lotin ose numrin e shkrirjes")
    db = get_db()
    moves = [dict(r) for r in db.execute(MOVEMENT_SELECT + " WHERE m.lot = ? COLLATE NOCASE ORDER BY m.id", (lot,))]
    sources = {r["line_id"]: r for r in db.execute(
        """SELECT pl.id AS line_id, po.number, po.id AS po_id, s.name AS supplier FROM po_lines pl
           JOIN purchase_orders po ON po.id=pl.po_id JOIN suppliers s ON s.id=po.supplier_id
           WHERE pl.id IN (SELECT po_line_id FROM movements WHERE lot = ? COLLATE NOCASE AND po_line_id IS NOT NULL)""", (lot,))}
    products = {}
    for m in moves:
        p = products.setdefault(m["product_id"], {"id": m["product_id"], "sku": m["sku"], "name": m["product"], "unit": m["unit"],
                                                  "received": 0, "issued": 0, "on_hand": {}, "customers": {}, "suppliers": set(), "first": m["created_at"]})
        if m["kind"] == "IN":
            p["received"] += m["qty"]
            if m["po_line_id"] in sources:
                src = sources[m["po_line_id"]]
                p["suppliers"].add(f"{src['supplier']} ({src['number']})")
        elif m["kind"] == "OUT":
            p["issued"] -= m["qty"]
            who = m["customer"] or m["reference"] or "—"
            p["customers"][who] = p["customers"].get(who, 0) - m["qty"]
        p["on_hand"][m["location"]] = p["on_hand"].get(m["location"], 0) + m["qty"]
    out = []
    for p in products.values():
        p["received"], p["issued"] = round(p["received"], 3), round(p["issued"], 3)
        p["on_hand"] = {k: round(v, 3) for k, v in p["on_hand"].items() if abs(v) > 0.0005}
        p["customers"] = [{"name": k, "qty": round(v, 3)} for k, v in sorted(p["customers"].items(), key=lambda kv: -kv[1]) if abs(v) > 0.0005]
        p["suppliers"] = sorted(p["suppliers"])
        out.append(p)
    files = [dict(r) for r in db.execute(
        """SELECT f.id, f.lot, f.filename, f.mime, f.size, f.note, f.uploaded_by, f.created_at, p.sku FROM lot_files f
           LEFT JOIN products p ON p.id=f.product_id WHERE f.lot = ? COLLATE NOCASE ORDER BY f.id""", (lot,))]
    # through production: a finished lot was made from these heats; a heat went into these finished lots
    made_from = [dict(r) for r in db.execute(
        """SELECT o.number, p.sku, m.lot, ROUND(-SUM(m.qty), 3) AS qty, p.unit FROM movements m JOIN production_orders o ON o.id=m.production_id
           JOIN products p ON p.id=m.product_id
           WHERE m.production_id IN (SELECT production_id FROM movements WHERE lot = ? COLLATE NOCASE AND kind='IN' AND production_id IS NOT NULL)
             AND m.product_id = o.material_id GROUP BY o.id, m.lot""", (lot,))]
    used_in = [dict(r) for r in db.execute(
        """SELECT o.number, p.sku, o.lot, o.produced_qty AS qty, p.unit, o.status FROM production_orders o JOIN products p ON p.id=o.product_id
           WHERE o.id IN (SELECT production_id FROM movements WHERE lot = ? COLLATE NOCASE AND kind='OUT' AND production_id IS NOT NULL)""", (lot,))]
    for p in out:
        st = lot_state(db, p["id"], lot)
        p["qc"] = {k: st[k] for k in ("status", "source", "reason", "updated_by", "updated_at")} if st else None
    inspections = [dict(r) for r in db.execute(
        """SELECT i.id, i.number, i.stage, i.result, i.created_by, i.created_at, p.sku, i.product_id FROM inspections i
           JOIN products p ON p.id=i.product_id WHERE i.lot = ? ORDER BY i.id DESC""", (lot,))]
    processes = lot_processes(db, lot)
    complaints = [dict(r) for r in db.execute(
        """SELECT k.id, k.number, k.defect, k.status, k.created_at, c.name AS customer, p.sku FROM complaints k
           JOIN customers c ON c.id=k.customer_id JOIN products p ON p.id=k.product_id WHERE k.lot = ? ORDER BY k.id DESC""", (lot,))]
    return jsonify(complaints=complaints, lot=lot, products=out, movements=moves[-1000:], movements_total=len(moves), files=files, made_from=made_from,
                   used_in=used_in, inspections=inspections, processes=processes)


@app.post("/api/lots/files")
def upload_lot_file():
    """Staff and admin. Body: lot, product_id (optional), filename, mime, data (base64), note."""
    import base64
    d = request.get_json(force=True) or {}
    lot, filename, mime = text(d, "lot", required=True), text(d, "filename", required=True)[:200], text(d, "mime").lower()
    if mime not in FILE_TYPES:
        raise ApiError("Lejohen vetëm PDF dhe fotografi (JPG, PNG, WebP)")
    try:
        data = base64.b64decode(str(d.get("data") or ""), validate=True)
    except ValueError:
        raise ApiError("Skedari nuk mund të lexohej")
    if not data:
        raise ApiError("Skedari është bosh")
    if len(data) > MAX_FILE:
        raise ApiError("Skedari është më i madh se 10 MB")
    if mime == "application/pdf" and not data.startswith(b"%PDF"):
        raise ApiError("Skedari nuk është PDF")
    pid = d.get("product_id") or None
    db = get_db()
    if pid and not db.execute("SELECT 1 FROM products WHERE id=?", (pid,)).fetchone():
        raise ApiError("Artikulli nuk u gjet", 404)
    cur = db.execute("INSERT INTO lot_files(lot, product_id, filename, mime, size, data, note, uploaded_by) VALUES (?,?,?,?,?,?,?,?)",
                     (lot, pid, filename, mime, len(data), data, text(d, "note"), g.user["username"]))
    audit(db, "certificate", cur.lastrowid, "upload", lot, file=filename)
    return jsonify(id=cur.lastrowid), 201


@app.get("/api/lots/files/<int:fid>")
def download_lot_file(fid):
    f = get_db().execute("SELECT filename, mime, data FROM lot_files WHERE id=?", (fid,)).fetchone()
    if not f:
        raise ApiError("Skedari nuk u gjet", 404)
    safe = re.sub(r'[^A-Za-z0-9._ -]', "_", f["filename"])
    return Response(f["data"], mimetype=f["mime"], headers={"Content-Disposition": f'inline; filename="{safe}"',
                                                             "Content-Security-Policy": "sandbox"})


@app.delete("/api/lots/files/<int:fid>")
def delete_lot_file(fid):
    db = get_db()
    f = db.execute("SELECT lot, filename FROM lot_files WHERE id=?", (fid,)).fetchone()
    if not f:
        raise ApiError("Skedari nuk u gjet", 404)
    db.execute("DELETE FROM lot_files WHERE id=?", (fid,))
    audit(db, "certificate", fid, "delete", f["lot"], file=f["filename"])
    return jsonify(ok=True)


# ---------------------------------------------------------------- settings (admin) and the public part every user needs
@app.get("/api/settings")
def public_settings():
    return jsonify(blind_counts=get_setting(get_db(), "blind_counts") == "1")


@app.get("/api/admin/settings")
def admin_settings():
    db = get_db()
    return jsonify(settings={k: get_setting(db, k) for k in SETTING_DEFAULTS}, channels=notify.channels(),
                   sentry=bool(os.environ.get("SENTRY_DSN")), offsite=backup.offsite_configured(),
                   prodata_pending=db.execute("SELECT COUNT(*) FROM movements WHERE prodata_synced=0").fetchone()[0])


@app.put("/api/admin/settings")
def update_settings():
    d = request.get_json(force=True) or {}
    db = get_db()
    changes = {}
    for k, v in d.items():
        if k not in SETTING_DEFAULTS:
            raise ApiError(f"Cilësim i panjohur: {k}")
        if k in ("blind_counts", "daily_alerts", "weekly_report", "error_alerts", "ml_forecast", "qc_hold_new_lots"):
            v = "1" if v in (True, 1, "1", "true") else "0"
        elif k in TEXT_SETTINGS:
            v = str(v if v is not None else "").strip()
            if len(v) > 200:
                raise ApiError("Teksti është shumë i gjatë")
        elif k == "default_vat":
            v = f"{num(v, 'TVSH', 0, places=2):g}"
            if float(v) not in VAT_RATES:
                raise ApiError("TVSH duhet të jetë 0, 8 ose 18%")
        elif k == "alert_hour":
            v = str(int(num(v, "Ora", 0, places=0)))
            if not 0 <= int(v) <= 23:
                raise ApiError("Ora duhet të jetë 0 deri 23")
        else:
            v = f"{num(v, k, 0, places=2):g}"
        old = get_setting(db, k)
        if old != v:
            set_setting(db, k, v)
            changes[k] = [old, v]
    if changes:
        audit(db, "settings", None, "update", "", **changes)
    return jsonify(ok=True)


@app.get("/api/admin/audit")
def list_audit():
    db = get_db()
    q, entity = request.args.get("q", "").strip(), request.args.get("entity", "").strip()
    where, args = [], []
    if q:
        where.append("(label LIKE ? OR username LIKE ? OR details LIKE ?)")
        args += [f"%{q}%"] * 3
    if entity:
        where.append("entity=?")
        args.append(entity)
    rows = db.execute("SELECT * FROM audit" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT 500", args)
    return jsonify([{**dict(r), "details": json.loads(r["details"] or "{}")} for r in rows])


# ---------------------------------------------------------------- alerts and the weekly report
def _lines(items, fmt_):
    return "\n".join(fmt_(i) for i in items)


def daily_alerts(db):
    """What became urgent since the last alert. None when there is nothing new."""
    stock = stock_summary(db)
    low = {s_["id"]: s_ for s_ in stock if s_["min_stock"] > 0 and s_["status"] != "ok"}
    seen = set(json.loads(get_setting(db, "notify:low_set") or "[]"))
    set_setting(db, "notify:low_set", json.dumps(sorted(low)))
    new_low = [low[i] for i in sorted(low, key=lambda i: low[i]["sku"]) if i not in seen]
    today = date.today().isoformat()
    late = {r["id"]: r for r in db.execute(
        """SELECT po.id, po.number, po.expected_date, s.name AS supplier FROM purchase_orders po JOIN suppliers s ON s.id=po.supplier_id
           WHERE po.status IN ('ordered','partial') AND po.expected_date < ?""", (today,))}
    seen_late = set(json.loads(get_setting(db, "notify:late_set") or "[]"))
    set_setting(db, "notify:late_set", json.dumps(sorted(late)))
    new_late = [late[i] for i in late if i not in seen_late]
    losses = db.execute(
        """SELECT p.sku, p.name, p.unit, m.qty, m.operator, -m.qty * COALESCE(p.unit_cost, 0) AS value FROM movements m JOIN products p ON p.id=m.product_id
           WHERE m.kind='ADJUST' AND m.qty < 0 AND m.reversal_of IS NULL AND m.created_at >= datetime('now','localtime','-1 day')
           ORDER BY value DESC""").fetchall()
    losses = [r for r in losses if (r["value"] or 0) >= 50]
    pending = db.execute("SELECT COUNT(*) FROM pending_counts WHERE status='pending'").fetchone()[0]
    cfg = backup.settings(DB_PATH)
    last = backup.listing(DB_PATH)
    stale = cfg["hours"] > 0 and (not last or (datetime.now() - datetime.fromisoformat(last[0]["created_at"])).total_seconds() > cfg["hours"] * 7200)
    off = backup.offsite_status(DB_PATH)
    off_failed = backup.offsite_configured() and off and not off.get("ok")
    parts = []
    if new_low:
        parts.append("Ranë nën minimum ose mbetën pa stok:\n" + _lines(new_low, lambda s_: f"  {s_['sku']} {s_['name']}: {s_['total']:g} (min {s_['min_stock']:g})"))
    if new_late:
        parts.append("Porosi me vonesë:\n" + _lines(new_late, lambda r: f"  {r['number']} {r['supplier']}, pritej më {r['expected_date']}"))
    if losses:
        parts.append("Humbje të mëdha në inventarizim (24 orët e fundit):\n" +
                     _lines(losses, lambda r: f"  {r['sku']}: {r['qty']:g} {r['unit']}, {r['value']:.2f} €, nga {r['operator']}"))
    if pending:
        parts.append(f"{pending} numërime presin miratimin e administratorit.")
    check = json.loads(get_setting(db, "balances_check") or "null")
    if check and not check["ok"] and get_setting(db, "notify:balances_reported") != check["at"]:
        set_setting(db, "notify:balances_reported", check["at"])
        parts.append(f"Kontrolli i natës gjeti {check['differences']} diferenca mes totaleve të stokut dhe historikut; "
                     "totalet u rillogaritën nga historiku. Njoftoni zhvilluesin.")
    slow = sum(1 for t in _slow if t > time.time() - 86400)
    if slow >= 20:
        parts.append(f"{slow} kërkesa të ngadalta (mbi {SLOW_MS} ms) në 24 orët e fundit.")
    waiting = db.execute("""SELECT (SELECT COUNT(*) FROM norm_versions WHERE status='proposed'),
                                   (SELECT COUNT(*) FROM price_proposals WHERE status='proposed')""").fetchone()
    if waiting[0] or waiting[1]:
        parts.append(f"Presin miratim: {waiting[0]} norma teknike dhe {waiting[1]} çmime shitjeje.")
    if stale:
        parts.append("Kopja rezervë automatike nuk është bërë prej kohësh. Kontrolloni faqen Kopjet rezervë.")
    if off_failed:
        parts.append(f"Kopja jashtë serverit dështoi: {off.get('error')}")
    if not parts:
        return None
    return f"Vinex Stock: {len(new_low)} artikuj nën minimum, {len(new_late)} porosi me vonesë", "\n\n".join(parts), None


def weekly_report(db):
    """Monday summary for management."""
    from html import escape
    stock = stock_summary(db)
    data = insights.compute(db, stock, supplier_lead=supplier_lead_times(db), learned=learned_for_advice(db))
    order = [i for i in data["items"] if i["status"] == "order_now" and i["order_qty"]]
    low = [s_ for s_ in stock if s_["min_stock"] > 0 and s_["status"] != "ok"]
    week_ago = (date.today() - timedelta(days=7)).isoformat()
    anomalies = [a for a in data["anomalies"] if a["date"] >= week_ago]
    flows = db.execute("""SELECT kind, COUNT(*) AS n FROM movements WHERE created_at >= ? AND reversal_of IS NULL GROUP BY kind""",
                       (week_ago,)).fetchall()
    flow = {r["kind"]: r["n"] for r in flows}
    value = sum(s_["total"] * s_["unit_cost"] for s_ in stock if s_["unit_cost"] and s_["total"] > 0)
    open_po = db.execute("""SELECT COUNT(*) AS n, SUM(CASE WHEN expected_date < ? THEN 1 ELSE 0 END) AS late FROM purchase_orders
                            WHERE status IN ('ordered','partial')""", (date.today().isoformat(),)).fetchone()
    counts = db.execute("SELECT COUNT(*) AS n, SUM(ABS(counted - system_qty) < 0.0005) AS exact FROM counts WHERE created_at >= ?", (week_ago,)).fetchone()
    eur = lambda v: f"{v:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")
    head = [("Vlera e stokut", eur(value)), ("Pranime / dalje në 7 ditë", f"{flow.get('IN', 0)} / {flow.get('OUT', 0)}"),
            ("Porosi blerjeje të hapura", f"{open_po['n']}" + (f", {open_po['late']} me vonesë" if open_po["late"] else "")),
            ("Nën minimum ose pa stok", str(len(low))),
            ("Numërime këtë javë", f"{counts['n']}" + (f", {round(100 * (counts['exact'] or 0) / counts['n'])}% të sakta" if counts["n"] else ""))]
    text_ = ["Përmbledhja javore e stokut, " + date.today().strftime("%d.%m.%Y"), ""] + [f"{k}: {v}" for k, v in head]
    if order:
        text_ += ["", "Për t'u porositur tani:"] + [f"  {i['sku']} {i['name']}: porosit {i['order_qty']:g} {i['unit']} "
                                                    f"(në stok {i['on_hand']:g}, mjafton {i['cover_days'] if i['cover_days'] is not None else '—'} ditë)" for i in order[:20]]
    if anomalies:
        text_ += ["", "Lëvizje të pazakonta:"] + [f"  {a['date']} {a['sku']}: {a['reason']}" for a in anomalies[:10]]
    order_cells = lambda i: (i["sku"], i["name"], "{:g} {}".format(i["order_qty"], i["unit"]))
    rows = lambda items, cols: "".join("<tr>" + "".join(f"<td style='padding:4px 10px 4px 0;border-bottom:1px solid #ddd'>{escape(str(c))}</td>" for c in cols(i)) + "</tr>" for i in items)
    html = (f"<div style='font-family:Arial,sans-serif;font-size:14px'><h2 style='margin:0 0 12px'>Përmbledhja javore e stokut</h2>"
            f"<table>{rows(head, lambda kv: kv)}</table>"
            + (f"<h3>Për t'u porositur tani</h3><table>{rows(order[:20], order_cells)}</table>" if order else "")
            + (f"<h3>Lëvizje të pazakonta</h3><table>{rows(anomalies[:10], lambda a: (a['date'], a['sku'], a['reason']))}</table>" if anomalies else "")
            + "</div>")
    return "Vinex Stock: përmbledhja javore", "\n".join(text_), html


@app.get("/api/admin/notify/preview")
def notify_preview():
    db = get_db()
    subject, body, _ = weekly_report(db)
    return jsonify(subject=subject, text=body)


@app.post("/api/admin/notify/<any(test, report):what>")
def notify_send(what):
    db = get_db()
    msg = ("Vinex Stock: provë", f"Njoftimet punojnë. Dërguar nga {g.user['username']}.", None) if what == "test" else weekly_report(db)
    try:
        result = notify.send(*msg)
    except notify.NotConfigured as e:
        raise ApiError(str(e))
    audit(db, "notify", None, what, "", result=result)
    if not any(v == "ok" for v in result.values()):
        raise ApiError("Dërgimi dështoi: " + "; ".join(f"{k}: {v}" for k, v in result.items()))
    return jsonify(result=result)


def _alert_on_error(sender, exception, **_):
    try:
        db = connect()
        on = get_setting(db, "error_alerts") == "1"
        db.close()
    except Exception:
        on = True
    if on:
        notify.error_alert(request.path, exception)


got_request_exception.connect(_alert_on_error, app)
if os.environ.get("SENTRY_DSN"):
    try:                                                   # optional: pip install sentry-sdk[flask]
        import sentry_sdk
        sentry_sdk.init(dsn=os.environ["SENTRY_DSN"], traces_sample_rate=0, send_default_pii=False)
    except ImportError:
        print("[sentry] SENTRY_DSN is set but sentry-sdk is not installed", flush=True)


# ---------------------------------------------------------------- running stock totals: check and rebuild
def run_balance_check(db, repair=True):
    """Compare running totals with the ledger; on any difference rebuild them (the ledger is the truth)."""
    diffs = check_balances(db)
    if diffs and repair:
        rebuild_balances(db)
    result = {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "ok": not diffs, "differences": len(diffs),
              "examples": diffs[:5], "rebuilt": bool(diffs and repair)}
    set_setting(db, "balances_check", json.dumps(result))
    if diffs:
        print(f"[balances] {len(diffs)} differences from the ledger - rebuilt: {diffs[:3]}", flush=True)
    return result


@app.get("/api/admin/balances")
def balances_status():
    db = get_db()
    return jsonify(last=json.loads(get_setting(db, "balances_check") or "null"),
                   rows=db.execute("SELECT COUNT(*) FROM stock_balances").fetchone()[0],
                   slow_requests_24h=sum(1 for t in _slow if t > time.time() - 86400))


@app.post("/api/admin/balances/<any(check, rebuild):action>")
def balances_action(action):
    db = get_db()
    if action == "rebuild":
        rebuild_balances(db)
        audit(db, "balances", None, "rebuild", "")
        return jsonify(run_balance_check(db, repair=False))
    return jsonify(run_balance_check(db))


def start_maintenance():
    """Once a night (after 02:00): check the running totals against the ledger."""
    if os.environ.get("VINEX_MAINTENANCE", "1") == "0":
        return None

    def loop():
        time.sleep(120)
        while True:
            db = None
            try:
                db = connect()
                last = json.loads(get_setting(db, "balances_check") or "null")
                if datetime.now().hour >= 2 and (not last or last["at"][:10] != date.today().isoformat()):
                    run_balance_check(db)
                learned_forecasts(db)          # keep the learned forecasts ready, so the ML page opens at once
            except Exception as e:
                print(f"[maintenance] failed: {e}", flush=True)
            finally:
                if db is not None:
                    db.close()
            time.sleep(600)

    t = threading.Thread(target=loop, name="vinex-maintenance", daemon=True)
    t.start()
    return t


# ---------------------------------------------------------------- Prodata bridge until the API is known
@app.get("/api/prodata/pending.csv")
def prodata_pending_csv():
    """Movements not yet entered in Prodata, oldest first, for entering or importing by hand."""
    rows = lambda db: db.execute(MOVEMENT_SELECT + " WHERE m.prodata_synced=0 ORDER BY m.id")
    return csv_response("prodata-pending.csv", ["ID", "Data", "Lloji", "Shifra", "Kodi Prodata", "Artikulli", "Lokacioni", "Sasia", "Njësia",
                                                "Kostoja për njësi", "Loti", "Referenca", "Klienti", "Përdoruesi"],
                        lambda db: ([r["id"], r["created_at"], KIND_SQ.get(r["kind"], r["kind"]), r["sku"], r["prodata_code"] or "", r["product"],
                          r["location"], r["qty"], UNIT_SQ.get(r["unit"], r["unit"]), r["unit_cost"] if r["unit_cost"] is not None else "",
                          r["lot"], r["reference"], r["customer"] or "", r["operator"]] for r in rows(db)))


@app.post("/api/prodata/mark-synced")
def prodata_mark_synced():
    """Admin only. Marks movements up to `up_to_id` as entered in Prodata (the ID column of the export)."""
    d = request.get_json(force=True) or {}
    up_to = num(d.get("up_to_id"), "up_to_id", 1, places=0)
    db = get_db()
    n = db.execute("UPDATE movements SET prodata_synced=1 WHERE prodata_synced=0 AND id<=?", (int(up_to),)).rowcount
    audit(db, "prodata", None, "mark-synced", "", up_to_id=int(up_to), movements=n)
    return jsonify(marked=n)


# ---------------------------------------------------------------- Prodata (optional)
@app.get("/api/prodata/status")
def prodata_status():
    db = get_db()
    pending = db.execute("SELECT COUNT(*) FROM movements WHERE prodata_synced=0").fetchone()[0]
    return jsonify({**prodata.status(), "pending_movements": pending})


@app.post("/api/prodata/sync")
def prodata_sync():
    try:
        result = prodata.sync(get_db())
    except prodata.ProdataNotConfigured as e:
        raise ApiError(str(e), 501)
    return jsonify(result)


@app.get("/healthz")
def healthz():
    get_db().execute("SELECT 1")
    return "ok"


def run_seed():
    """One-time data load from the VINEX_SEED variable, for when nobody can upload the CSVs in the browser.
    VINEX_SEED = base64(gzip(JSON {"key": "...", "steps": [["products" | "opening-stock", "<csv text>"], ...]})).
    Each step goes through the normal import code, runs once (remembered in settings under its key) and
    stops at the first failing step so nothing later is booked on top of it. The data itself never lives in git."""
    raw = os.environ.get("VINEX_SEED", "").strip()
    if not raw:
        return
    import base64, json
    try:
        import fcntl
    except ImportError:                              # Windows: single process, no lock needed
        fcntl = None
    try:
        seed = json.loads(gzip.decompress(base64.b64decode(raw)))
    except Exception as e:
        print(f"[seed] VINEX_SEED could not be read: {e}", flush=True)
        return
    views = {"products": import_products, "opening-stock": import_opening_stock}
    db = connect()                                   # booked under a real account: the one named, else the first admin
    row = db.execute("SELECT username FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()
    db.close()
    operator = seed.get("user") or (row["username"] if row else "admin")
    with open(DB_PATH + ".seed.lock", "w") as lock:
        if fcntl:
            fcntl.flock(lock, fcntl.LOCK_EX)             # only one process loads the seed
        for i, (kind, body) in enumerate(seed["steps"], start=1):
            key = f"seed:{seed['key']}:{i}"
            db = connect()
            done = db.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone()
            db.close()
            if done:
                continue
            with app.test_request_context(method="POST", json={"csv": body}):
                g.user = {"username": operator}
                try:
                    resp = views[kind]()
                except ApiError as e:
                    print(f"[seed] {key} {kind} failed: {e.message}", flush=True)
                    return
                resp, status = (resp if isinstance(resp, tuple) else (resp, 200))
                result = resp.get_json()
            if status != 200:
                print(f"[seed] {key} {kind} failed: {result}", flush=True)
                return
            db = connect()
            db.execute("INSERT INTO settings(key, value) VALUES (?, ?)", (key, json.dumps(result)))
            db.execute("""INSERT INTO settings(key, value) VALUES ('data_version', '1')
                          ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1""")
            db.close()
            print(f"[seed] {key} {kind} ok: {result}", flush=True)


init_db()
auth.init(app, get_db, connect, ApiError, audit)  # login, roles, user management; guards every /api route
run_seed()
backup.start_scheduler(DB_PATH)       # daily copy of the database (VINEX_BACKUP_HOURS=0 turns it off)
notify.start_scheduler(connect, get_setting, set_setting, daily_alerts, weekly_report)   # email / Telegram, when configured
start_maintenance()                    # nightly check of the running stock totals against the ledger

if __name__ == "__main__":
    # Local use. 127.0.0.1 = this PC only; set VINEX_HOST=0.0.0.0 to let other PCs/phones on the LAN open it.
    # Hosted use (Railway etc.) runs `gunicorn app:app` - see Procfile.
    # Hosting platforms (Railway etc.) set PORT and need the app reachable from outside the container.
    default_host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
    # HTTPS on the factory network (phone cameras only scan on https): VINEX_TLS_CERT and VINEX_TLS_KEY point to a
    # certificate and its key, e.g. from `tailscale cert`. Easier: `tailscale serve --bg 5000` - see README.
    cert, key = os.environ.get("VINEX_TLS_CERT", "").strip(), os.environ.get("VINEX_TLS_KEY", "").strip()
    app.run(host=os.environ.get("VINEX_HOST", default_host), port=int(os.environ.get("PORT") or os.environ.get("VINEX_PORT", "5000")),
            ssl_context=(cert, key) if cert and key else None)
