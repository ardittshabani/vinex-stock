"""Vinex Fasteners - Stock Management (prototype).

Stock is an append-only ledger of movements; quantities on hand are always
computed from the ledger, so every number can be traced back to who did what.
"""
import csv
import functools
import gzip
import io
import math
import os
import sqlite3
import threading
import uuid
from datetime import date, timedelta

from flask import Flask, Response, g, jsonify, request, send_from_directory

import analytics
import auth
import backup
import insights
import prodata

BASE = os.path.dirname(os.path.abspath(__file__))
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
    role TEXT NOT NULL CHECK(role IN ('admin','staff','viewer')),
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
CREATE INDEX IF NOT EXISTS ix_po_lines_product ON po_lines(product_id);
"""

app = Flask(__name__, static_folder=os.path.join(BASE, "static"), static_url_path="/static")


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


def cached(fn):
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        db = get_db()
        v = data_version(db)
        key = (fn.__name__, request.full_path, v["value"] if v else "0", date.today().isoformat())
        with _cache_lock:
            hit = _cache.get(key)
        if hit is not None:
            return Response(hit, mimetype="application/json")
        resp = fn(*a, **kw)
        if resp.status_code == 200:
            with _cache_lock:
                if len(_cache) > 64:
                    _cache.clear()
                _cache[key] = resp.get_data()
        return resp
    return wrapper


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
    return resp


@app.after_request
def compress_and_cache(resp):
    path = request.path
    if path.startswith(("/static/vendor/", "/static/icons/")):
        resp.headers["Cache-Control"] = "public, max-age=2592000"   # 30 days: fonts, scanner, icons
    text_types = ("application/json", "text/html", "text/csv", "text/javascript", "application/javascript", "text/css")
    if resp.direct_passthrough and resp.mimetype in text_types:
        resp.direct_passthrough = False          # static text files (page, scanner script) are compressed too
    if (resp.status_code == 200 and not resp.direct_passthrough and "gzip" in request.headers.get("Accept-Encoding", "")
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


def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    db = connect()
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    # upgrade databases created by an earlier version
    for table, column, ddl in (("products", "barcode", "ALTER TABLE products ADD COLUMN barcode TEXT"),
                               ("movements", "reversal_of", "ALTER TABLE movements ADD COLUMN reversal_of INTEGER"),
                               ("products", "material_id", "ALTER TABLE products ADD COLUMN material_id INTEGER REFERENCES products(id)"),
                               ("products", "material_per_1000", "ALTER TABLE products ADD COLUMN material_per_1000 REAL"),
                               ("products", "kg_per_1000", "ALTER TABLE products ADD COLUMN kg_per_1000 REAL"),
                               ("movements", "po_line_id", "ALTER TABLE movements ADD COLUMN po_line_id INTEGER REFERENCES po_lines(id)")):
        if column not in {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}:
            db.execute(ddl)
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_products_barcode ON products(barcode) WHERE barcode IS NOT NULL")
    # indexes for the queries that grow with the number of movements
    for ddl in ("CREATE INDEX IF NOT EXISTS ix_mov_reversal ON movements(reversal_of) WHERE reversal_of IS NOT NULL",
                "CREATE INDEX IF NOT EXISTS ix_mov_kind_created ON movements(kind, created_at)",
                "CREATE INDEX IF NOT EXISTS ix_mov_product_created ON movements(product_id, created_at)",
                "CREATE INDEX IF NOT EXISTS ix_mov_product_lot ON movements(product_id, location_id, lot)",
                "CREATE INDEX IF NOT EXISTS ix_mov_po_line ON movements(po_line_id) WHERE po_line_id IS NOT NULL"):
        db.execute(ddl)
    # stocktakes recorded before the counts table existed: rebuild them from the adjustment notes
    if not db.execute("SELECT 1 FROM settings WHERE key='counts_backfilled'").fetchone():
        import re
        for m in db.execute("SELECT * FROM movements WHERE kind='ADJUST' AND reversal_of IS NULL AND note LIKE '%Stocktake: counted%'").fetchall():
            hit = re.search(r"Stocktake: counted (-?[\d.e+]+), system had (-?[\d.e+]+)", m["note"])
            if hit:
                db.execute("INSERT INTO counts(product_id, location_id, lot, system_qty, counted, movement_id, operator, created_at) VALUES (?,?,?,?,?,?,?,?)",
                           (m["product_id"], m["location_id"], m["lot"] or "", float(hit[2]), float(hit[1]), m["id"], m["operator"], m["created_at"]))
        db.execute("INSERT INTO settings(key, value) VALUES ('counts_backfilled', '1')")
    db.execute("DELETE FROM requests WHERE created_at < datetime('now', '-30 days')")
    db.execute("PRAGMA optimize=0x10002")       # refresh query planner statistics
    if db.execute("SELECT COUNT(*) FROM locations").fetchone()[0] == 0:
        db.execute("INSERT INTO locations(name) VALUES ('Main warehouse')")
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
        v = round(float(str(value).replace(",", ".")) if isinstance(value, str) and value.count(",") == 1 and "." not in value else float(value), places)
    except (TypeError, ValueError, OverflowError):
        raise ApiError(f"{field} duhet të jetë numër")
    if not math.isfinite(v):  # "inf" / "nan" would poison the ledger: every later sum is inf or NaN
        raise ApiError(f"{field} duhet të jetë numër")
    if minimum is not None and v < minimum:
        raise ApiError(f"{field} duhet të jetë së paku {minimum:g}")
    return v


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


# ---------------------------------------------------------------- stock logic
def balance(db, product_id, location_id, lot=""):
    q = "SELECT COALESCE(SUM(qty),0) FROM movements WHERE product_id=? AND location_id=?"
    args = [product_id, location_id]
    if lot:
        q += " AND lot=?"
        args.append(lot)
    return round(db.execute(q, args).fetchone()[0], 3)


def available(db, product_id, location_id, lot=""):
    """What can be taken out: the lot balance, but never more than the location holds in total
    (an issue booked without a lot draws the location down while the lot balances stay as they were)."""
    have = balance(db, product_id, location_id)
    return min(have, balance(db, product_id, location_id, lot)) if lot else have


def insert_movement(db, product_id, location_id, kind, qty, lot, reference, note, operator, transfer_id=None):
    cur = db.execute(
        """INSERT INTO movements(product_id, location_id, kind, qty, lot, reference, note, operator, transfer_id)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (product_id, location_id, kind, qty, lot, reference, note, operator, transfer_id),
    )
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
        """SELECT m.product_id, m.location_id, l.name AS location, ROUND(SUM(m.qty),3) AS qty
           FROM movements m JOIN locations l ON l.id=m.location_id
           GROUP BY m.product_id, m.location_id HAVING ABS(SUM(m.qty)) > 0.0005
           ORDER BY l.name"""
    ).fetchall()
    by_product = {}
    for r in rows:
        by_product.setdefault(r["product_id"], []).append(
            {"location_id": r["location_id"], "location": r["location"], "qty": r["qty"]}
        )
    on_order = on_order_by_product(db)
    out = []
    for p in products:
        locs = by_product.get(p["id"], [])
        total = round(sum(x["qty"] for x in locs), 3)
        status = "out" if total <= 0 else ("low" if p["min_stock"] > 0 and total <= p["min_stock"] else "ok")
        out.append({**dict(p), "total": total, "locations": locs, "status": status, "on_order": on_order.get(p["id"], 0)})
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
           WHERE kind IN ('IN','OUT') AND date(created_at) >= ? GROUP BY d, kind""",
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
    return jsonify([dict(r) for r in db.execute(q)])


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


def duplicate_message(e, f):
    return f"Barkodi '{f['barcode']}' përdoret nga një artikull tjetër" if "barcode" in str(e).lower() else f"Shifra '{f['sku']}' ekziston"


@app.post("/api/products")
def create_product():
    db = get_db()
    payload = request.get_json(force=True) or {}
    f = product_fields(payload)
    db.execute("BEGIN IMMEDIATE")
    try:
        cur = db.execute(
            """INSERT INTO products(sku,name,category,spec,unit,min_stock,unit_cost,prodata_code,barcode,kg_per_1000)
               VALUES (:sku,:name,:category,:spec,:unit,:min_stock,:unit_cost,:prodata_code,:barcode,:kg_per_1000)""",
            f,
        )
        set_material(db, cur.lastrowid, payload)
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
        cur = db.execute(
            """UPDATE products SET sku=:sku,name=:name,category=:category,spec=:spec,unit=:unit,
               min_stock=:min_stock,unit_cost=:unit_cost,prodata_code=:prodata_code,barcode=:barcode,active=:active,
               kg_per_1000=:kg_per_1000 WHERE id=:id""",
            f,
        )
        if cur.rowcount == 0:
            raise ApiError("Artikulli nuk u gjet", 404)
        set_material(db, pid, payload)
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
        db.execute("DELETE FROM movements WHERE product_id=?", (pid,))
        db.execute("DELETE FROM products WHERE id=?", (pid,))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(ok=True, deleted_sku=p["sku"], movements_deleted=moves if with_history else 0)


@app.get("/api/lookup")
def lookup():
    """Find a product from a scanned code: barcode first, then SKU, then Prodata code."""
    code = request.args.get("code", "").strip()
    if not code:
        raise ApiError("Kodi është i detyrueshëm")
    p = get_db().execute(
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
    return jsonify(id=cur.lastrowid), 201


@app.put("/api/locations/<int:lid>")
def update_location(lid):
    db = get_db()
    payload = request.get_json(force=True) or {}
    name = text(payload, "name", required=True)
    active = 1 if payload.get("active", True) else 0
    if not active:
        on_hand = db.execute("SELECT COALESCE(SUM(qty),0) FROM movements WHERE location_id=?", (lid,)).fetchone()[0]
        if abs(on_hand) > 0.0005:
            raise ApiError("Lokacioni ka ende stok - transferojeni para se ta çaktivizoni")
    try:
        cur = db.execute("UPDATE locations SET name=?, active=? WHERE id=?", (name, active, lid))
    except sqlite3.IntegrityError:
        raise ApiError(f"Lokacioni '{name}' ekziston", 409)
    if cur.rowcount == 0:
        raise ApiError("Lokacioni nuk u gjet", 404)
    return jsonify(ok=True)


# ---------------------------------------------------------------- stock views
@app.get("/api/stock")
def get_stock():
    return jsonify(stock_summary(get_db()))


@app.get("/api/stock/detail")
def stock_detail():
    db = get_db()
    pid = request.args.get("product_id", type=int)
    rows = db.execute(
        """SELECT l.name AS location, m.lot, ROUND(SUM(m.qty),3) AS qty
           FROM movements m JOIN locations l ON l.id=m.location_id
           WHERE m.product_id=? GROUP BY m.location_id, m.lot
           HAVING ABS(SUM(m.qty)) > 0.0005 ORDER BY l.name, m.lot""",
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
    return jsonify(qty=balance(db, pid, lid, lot))


@app.get("/api/dashboard")
@cached
def dashboard():
    db = get_db()
    stock = stock_summary(db)
    today = db.execute("SELECT COUNT(*) FROM movements WHERE date(created_at)=date('now','localtime')").fetchone()[0]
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
       p.sku, p.name AS product, p.unit, l.name AS location
       FROM movements m JOIN products p ON p.id=m.product_id JOIN locations l ON l.id=m.location_id"""


def query_movements(db, limit):
    q, kind, pid = request.args.get("q", "").strip(), request.args.get("kind", "").strip(), request.args.get("product_id", type=int)
    where, args = [], []
    if q:
        where.append("(p.sku LIKE ? OR p.name LIKE ? OR m.reference LIKE ? OR m.lot LIKE ? OR l.name LIKE ?)")
        args += [f"%{q}%"] * 5
    if kind:
        where.append("m.kind=?")
        args.append(kind)
    if pid:
        where.append("m.product_id=?")
        args.append(pid)
    sql = MOVEMENT_SELECT + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY m.id DESC LIMIT ?"
    return db.execute(sql, args + [limit]).fetchall()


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
            insert_movement(db, pid, lid, "IN", qty, lot, reference, note, operator)

        elif kind == "OUT":
            qty = num(d.get("qty"), "Sasia", 0.001)
            check_whole(db, pid, qty)
            have = available(db, pid, lid, lot)
            if qty > have + 1e-9:
                raise ApiError(f"Stok i pamjaftueshëm{' në lotin ' + lot if lot else ''}: {have:g} në dispozicion, {qty:g} të kërkuara")
            insert_movement(db, pid, lid, "OUT", -qty, lot, reference, note, operator)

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
            have = balance(db, pid, lid, lot)
            delta = round(counted - have, 3)
            mid = None
            if abs(delta) >= 0.0005:
                mid = insert_movement(db, pid, lid, "ADJUST", delta, lot, reference,
                                      (note + " | " if note else "") + f"Stocktake: counted {counted:g}, system had {have:g}", operator)
            # every count is recorded, matching or not, so count accuracy can be measured
            db.execute("INSERT INTO counts(product_id, location_id, lot, system_qty, counted, movement_id, operator) VALUES (?,?,?,?,?,?,?)",
                       (pid, lid, lot or "", have, counted, mid, operator))
            if mid is None:
                result, status = {"ok": True, "changed": False, "message": "Numërimi përputhet me sistemin - nuk nevojitet korrigjim"}, 200
        resp = remember(db, key, status, result)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return resp


REVERSE_KIND = {"IN": "OUT", "OUT": "IN", "ADJUST": "ADJUST", "TRANSFER_IN": "TRANSFER_OUT", "TRANSFER_OUT": "TRANSFER_IN"}


@app.post("/api/movements/<int:mid>/reverse")
def reverse_movement(mid):
    """Admin only (see auth.allowed). Books the opposite movement - both legs of a transfer - so a
    mistake is undone without rewriting history."""
    db = get_db()
    reason = text(request.get_json(force=True) or {}, "note")
    db.execute("BEGIN IMMEDIATE")
    try:
        m = db.execute("SELECT * FROM movements WHERE id=?", (mid,)).fetchone()
        if not m:
            raise ApiError("Lëvizja nuk u gjet", 404)
        if m["reversal_of"] is not None:
            raise ApiError("Një stornim nuk mund të stornohet - regjistroni një lëvizje të re")
        legs = db.execute("SELECT * FROM movements WHERE transfer_id=?", (m["transfer_id"],)).fetchall() if m["transfer_id"] else [m]
        marks = ",".join("?" * len(legs))
        if db.execute(f"SELECT 1 FROM movements WHERE reversal_of IN ({marks}) LIMIT 1", [r["id"] for r in legs]).fetchone():
            raise ApiError("Kjo lëvizje është stornuar tashmë")
        new_ids = []
        for r in legs:
            note = f"Reversal of #{r['id']}" + (f": {reason}" if reason else "")
            cur = db.execute(
                """INSERT INTO movements(product_id, location_id, kind, qty, lot, reference, note, operator, reversal_of, po_line_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (r["product_id"], r["location_id"], REVERSE_KIND[r["kind"]], -r["qty"], r["lot"], r["reference"], note,
                 g.user["username"], r["id"], r["po_line_id"]),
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
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return jsonify(ok=True, reversal_ids=new_ids), 201


# ---------------------------------------------------------------- CSV import / export
def csv_safe(v):
    """Text starting with = + - @ (or tab / CR) is run as a formula by Excel; a leading ' keeps it as text.
    Numbers are left alone, so negative quantities stay numbers."""
    return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def csv_response(filename, header, rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows([csv_safe(v) for v in r] for r in rows)
    return Response(
        "﻿" + buf.getvalue(),  # BOM so Excel opens it with correct encoding
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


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
    rows = [[r["created_at"], KIND_SQ.get(r["kind"], r["kind"]), r["sku"], r["product"], r["location"], r["qty"], UNIT_SQ.get(r["unit"], r["unit"]),
             r["lot"], r["reference"], r["note"], r["operator"]]
            for r in query_movements(get_db(), 100000)]
    return csv_response("movements.csv", ["Data", "Lloji", "Shifra", "Artikulli", "Lokacioni", "Sasia", "Njësia", "Loti", "Referenca", "Shënimi", "Përdoruesi"], rows)


def insights_params():
    lead = request.args.get("lead_days", 14, type=int)
    window = request.args.get("window", 90, type=int)
    if lead is None or not 1 <= lead <= 365:
        raise ApiError("Koha e furnizimit duhet të jetë 1 deri 365 ditë")
    if window is None or not 14 <= window <= 730:
        raise ApiError("Periudha e historikut duhet të jetë 14 deri 730 ditë")
    return lead, window


@app.get("/api/insights")
@cached
def get_insights():
    db = get_db()
    lead, window = insights_params()
    return jsonify(insights.compute(db, stock_summary(db), lead_days=lead, window=window))


@app.get("/api/insights/value")
@cached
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
@cached
def analytics_overview():
    db = get_db()
    return jsonify(analytics.overview(db, analytics_filter(), stock_summary(db)))


@app.get("/api/analytics/product/<int:pid>")
@cached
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
@cached
def analytics_activity():
    return jsonify(analytics.activity(get_db(), analytics_filter()))


@app.get("/api/analytics/stocktake")
@cached
def analytics_stocktake():
    return jsonify(analytics.stocktake(get_db(), analytics_filter()))


@app.get("/api/export/insights.csv")
def export_insights():
    db = get_db()
    lead, window = insights_params()
    data = insights.compute(db, stock_summary(db), lead_days=lead, window=window)
    label = {"order_now": "Porosit tani", "watch": "Porosit së shpejti", "ok": "Mjafton", "no_demand": "Pa kërkesë"}
    rows = [[i["sku"], i["name"], UNIT_SQ.get(i["unit"], i["unit"]), label[i["status"]], i["on_hand"], i["avg_daily"], i["cover_days"],
             i["stockout_date"], i["reorder_point"], i["safety_stock"], i["order_qty"], i["forecast_30d"],
             i["trend_pct"], (i["abc"] or "") + (i["xyz"] or ""), i["history_days"]] for i in data["items"]]
    return csv_response("insights.csv", ["Shifra", "Emërtimi", "Njësia", "Këshilla", "Në stok", "Dalje mesatare në ditë", "Ditë stoku të mbetura",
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
                    db.execute("""UPDATE products SET name=:name,category=:category,spec=:spec,unit=:unit,min_stock=:min_stock,
                                  unit_cost=:unit_cost,prodata_code=:prodata_code,barcode=:barcode,kg_per_1000=:kg_per_1000 WHERE sku=:sku""", f)
                    updated += 1
                else:
                    db.execute("""INSERT INTO products(sku,name,category,spec,unit,min_stock,unit_cost,prodata_code,barcode,kg_per_1000)
                                  VALUES (:sku,:name,:category,:spec,:unit,:min_stock,:unit_cost,:prodata_code,:barcode,:kg_per_1000)""", f)
                    created += 1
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
        db.execute("COMMIT" if not errors else "ROLLBACK")
    except Exception:
        db.execute("ROLLBACK")
        raise
    if errors:
        return jsonify(error="Nothing was imported. " + " | ".join(errors[:5])), 400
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
                mid = insert_movement(db, p["id"], loc_id, "IN", qty, (row.get("lot") or "").strip(), "OPENING", "Stoku fillestar", operator)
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


@app.get("/api/suppliers")
def list_suppliers():
    """Every supplier with its open orders and the lead time it really delivers in (order date to full receipt)."""
    db = get_db()
    rows = db.execute(
        """SELECT s.*,
             (SELECT COUNT(*) FROM purchase_orders po WHERE po.supplier_id=s.id AND po.status IN ('ordered','partial')) AS open_orders
           FROM suppliers s ORDER BY s.name""").fetchall()
    actual = {}
    for r in db.execute(
            """SELECT po.supplier_id, julianday(MAX(date(m.created_at))) - julianday(po.order_date) AS days
               FROM purchase_orders po JOIN po_lines pl ON pl.po_id=po.id JOIN movements m ON m.po_line_id=pl.id
               WHERE po.status='received' AND po.order_date IS NOT NULL AND m.qty > 0 AND m.reversal_of IS NULL
               GROUP BY po.id"""):
        actual.setdefault(r["supplier_id"], []).append(max(r["days"], 0))
    out = []
    for r in rows:
        ds = actual.get(r["id"], [])
        out.append({**dict(r), "actual_lead_days": round(sum(ds) / len(ds), 1) if ds else None,
                    "actual_lead_max": round(max(ds)) if ds else None, "deliveries": len(ds)})
    return jsonify(out)


@app.post("/api/suppliers")
def create_supplier():
    f = supplier_fields(request.get_json(force=True) or {})
    try:
        cur = get_db().execute("INSERT INTO suppliers(name, contact, phone, email, note, lead_days) VALUES (:name,:contact,:phone,:email,:note,:lead_days)", f)
    except sqlite3.IntegrityError:
        raise ApiError(f"Furnitori '{f['name']}' ekziston", 409)
    return jsonify(id=cur.lastrowid), 201


@app.put("/api/suppliers/<int:sid>")
def update_supplier(sid):
    d = request.get_json(force=True) or {}
    f = {**supplier_fields(d), "id": sid, "active": 1 if d.get("active", True) else 0}
    try:
        cur = get_db().execute("""UPDATE suppliers SET name=:name, contact=:contact, phone=:phone, email=:email, note=:note,
                                  lead_days=:lead_days, active=:active WHERE id=:id""", f)
    except sqlite3.IntegrityError:
        raise ApiError(f"Furnitori '{f['name']}' ekziston", 409)
    if cur.rowcount == 0:
        raise ApiError("Furnitori nuk u gjet", 404)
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
        po = db.execute("SELECT status FROM purchase_orders WHERE id=?", (po_id,)).fetchone()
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
            mid = insert_movement(db, p["id"], lid, "IN", qty, text(l, "lot"), reference, text(d, "note"), g.user["username"])
            db.execute("UPDATE movements SET po_line_id=? WHERE id=?", (line["id"], mid))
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


# ---------------------------------------------------------------- backups (admin only, see auth.allowed)
@app.get("/api/admin/backups")
def list_backups():
    cfg = backup.settings(DB_PATH)
    return jsonify(backups=backup.listing(DB_PATH), every_hours=cfg["hours"], keep=cfg["keep"], folder=cfg["dir"],
                   db_size=os.path.getsize(DB_PATH))


@app.post("/api/admin/backups")
def make_backup():
    try:
        return jsonify(backup.make(DB_PATH)), 201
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
auth.init(app, get_db, connect, ApiError)  # login, roles, user management; guards every /api route
run_seed()
backup.start_scheduler(DB_PATH)       # daily copy of the database (VINEX_BACKUP_HOURS=0 turns it off)

if __name__ == "__main__":
    # Local use. 127.0.0.1 = this PC only; set VINEX_HOST=0.0.0.0 to let other PCs/phones on the LAN open it.
    # Hosted use (Railway etc.) runs `gunicorn app:app` - see Procfile.
    # Hosting platforms (Railway etc.) set PORT and need the app reachable from outside the container.
    default_host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
    app.run(host=os.environ.get("VINEX_HOST", default_host), port=int(os.environ.get("PORT") or os.environ.get("VINEX_PORT", "5000")))
