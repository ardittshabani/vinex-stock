"""Run with:  python -m unittest test_app -v   (uses a throwaway database)"""
import json
import os
import tempfile
import unittest
from datetime import date, timedelta

_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["VINEX_STOCK_DB"] = _tmp.name
os.environ["VINEX_ADMIN_PASSWORD"] = "test-admin-pw"
os.environ["VINEX_BACKUP_HOURS"] = "0"          # no background thread in tests
os.environ["VINEX_BACKUP_DIR"] = tempfile.mkdtemp()
os.environ["VINEX_CACHE_REFRESH"] = "0"        # background refresh is tested on its own
os.environ["VINEX_MAINTENANCE"] = "0"

import app as stock  # noqa: E402  (must come after the env vars)
import auth  # noqa: E402

ADMIN_PW = "test-admin-pw"


def client_as(username, password):
    c = stock.app.test_client()
    r = c.post("/api/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.get_json()
    return c


class StockTests(unittest.TestCase):
    def setUp(self):
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history", "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "production_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        db.execute("INSERT INTO locations(name) VALUES ('Main'),('Packing')")
        db.close()
        self.c = client_as("admin", ADMIN_PW)
        self.pid = self.c.post("/api/products", json={"sku": "B1", "name": "Bolt", "min_stock": 100}).get_json()["id"]
        self.main, self.pack = [l["id"] for l in self.c.get("/api/locations").get_json()]

    def move(self, kind, qty=None, loc=None, **kw):
        body = {"kind": kind, "product_id": self.pid, "location_id": loc or self.main, **kw}
        if qty is not None:
            body["qty"] = qty
        return self.c.post("/api/movements", json=body)

    def total(self):
        return self.c.get("/api/stock").get_json()[0]["total"]

    def test_receive_and_issue(self):
        self.assertEqual(self.move("IN", 500, lot="L1").status_code, 201)
        self.assertEqual(self.move("OUT", 120, lot="L1").status_code, 201)
        self.assertEqual(self.total(), 380)

    def test_cannot_issue_more_than_on_hand(self):
        self.move("IN", 50)
        r = self.move("OUT", 51)
        self.assertEqual(r.status_code, 400)
        self.assertIn("Stok i pamjaftueshëm", r.get_json()["error"])
        self.assertEqual(self.total(), 50)

    def test_lot_is_checked_separately(self):
        self.move("IN", 100, lot="A")
        self.move("IN", 100, lot="B")
        self.assertEqual(self.move("OUT", 150, lot="A").status_code, 400)  # only 100 in lot A
        self.assertEqual(self.move("OUT", 150).status_code, 201)           # no lot -> whole location

    def test_lot_issue_cannot_take_location_below_zero(self):
        self.move("IN", 10, lot="A")
        self.assertEqual(self.move("OUT", 10).status_code, 201)                # no lot: location now empty
        self.assertEqual(self.move("OUT", 5, lot="A").status_code, 400)        # lot A still says 10, location has 0
        self.assertEqual(self.move("TRANSFER", 5, lot="A", to_location_id=self.pack).status_code, 400)
        self.assertEqual(self.total(), 0)

    def test_infinite_and_nan_quantities_rejected(self):
        for bad in ("inf", "-inf", "nan", 1e999):
            r = self.move("IN", bad)
            self.assertEqual(r.status_code, 400, bad)
        self.assertEqual(self.move("ADJUST", counted="inf").status_code, 400)
        r = self.c.post("/api/products", json={"sku": "X9", "name": "x", "unit_cost": "inf", "min_stock": "nan"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.total(), 0)

    def test_malformed_import_body_is_a_400(self):
        self.assertEqual(self.c.post("/api/import/products", json=[1]).status_code, 400)
        self.assertEqual(self.c.post("/api/import/products", json={"csv": 5}).status_code, 400)

    def test_csv_export_neutralises_formulas(self):
        self.c.post("/api/products", json={"sku": "=1+1", "name": "@SUM(A1)"})
        self.move("IN", 5)
        self.move("OUT", 2)
        body = self.c.get("/api/export/stock.csv").get_data(as_text=True)
        self.assertIn("'=1+1,'@SUM(A1)", body)
        moves = self.c.get("/api/export/movements.csv").get_data(as_text=True)
        self.assertIn(",-2.0,", moves)                                          # negative numbers stay numbers

    def test_transfer_moves_stock_and_keeps_total(self):
        self.move("IN", 300, lot="L1")
        r = self.move("TRANSFER", 100, lot="L1", to_location_id=self.pack)
        self.assertEqual(r.status_code, 201)
        locs = {l["location"]: l["qty"] for l in self.c.get("/api/stock").get_json()[0]["locations"]}
        self.assertEqual(locs, {"Main": 200, "Packing": 100})
        self.assertEqual(self.total(), 300)

    def test_transfer_same_location_rejected(self):
        self.move("IN", 10)
        self.assertEqual(self.move("TRANSFER", 5, to_location_id=self.main).status_code, 400)

    def test_stocktake_adjusts_to_counted(self):
        self.move("IN", 200)
        r = self.c.post("/api/movements", json={"kind": "ADJUST", "product_id": self.pid, "location_id": self.main, "counted": 180})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(self.total(), 180)
        again = self.c.post("/api/movements", json={"kind": "ADJUST", "product_id": self.pid, "location_id": self.main, "counted": 180})
        self.assertFalse(again.get_json()["changed"])

    def test_low_stock_status(self):
        self.assertEqual(self.c.get("/api/stock").get_json()[0]["status"], "out")
        self.move("IN", 90)
        self.assertEqual(self.c.get("/api/stock").get_json()[0]["status"], "low")
        self.move("IN", 100)
        self.assertEqual(self.c.get("/api/stock").get_json()[0]["status"], "ok")

    def test_bad_input(self):
        self.assertEqual(self.move("IN", 0).status_code, 400)
        self.assertEqual(self.move("IN", -5).status_code, 400)
        self.assertEqual(self.move("IN", "abc").status_code, 400)
        self.assertEqual(self.move("NOPE", 1).status_code, 400)
        self.assertEqual(self.c.post("/api/movements", json={"kind": "IN", "product_id": 999, "location_id": self.main, "qty": 1}).status_code, 404)

    def test_duplicate_sku(self):
        self.assertEqual(self.c.post("/api/products", json={"sku": "B1", "name": "Dup"}).status_code, 409)

    def test_delete_product_without_history(self):
        pid = self.c.post("/api/products", json={"sku": "TMP", "name": "Temp"}).get_json()["id"]
        r = self.c.delete(f"/api/products/{pid}", json={})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("TMP", [p["sku"] for p in self.c.get("/api/products?all=1").get_json()])
        self.assertEqual(self.c.delete(f"/api/products/{pid}", json={}).status_code, 404)

    def test_delete_product_with_movements_needs_confirmation_flag(self):
        self.move("IN", 10)
        self.move("OUT", 3)
        r = self.c.delete(f"/api/products/{self.pid}", json={})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["movements"], 2)
        self.assertEqual(len(self.c.get("/api/movements").get_json()), 2)  # nothing was touched
        r = self.c.delete(f"/api/products/{self.pid}", json={"with_history": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["movements_deleted"], 2)
        self.assertEqual(self.c.get("/api/movements").get_json(), [])
        self.assertEqual(self.c.get("/api/products?all=1").get_json(), [])

    def test_delete_product_removes_its_stocktake_counts_only(self):
        other = self.c.post("/api/products", json={"sku": "B2", "name": "Other"}).get_json()["id"]
        self.move("IN", 10)
        self.move("ADJUST", 8)
        self.c.post("/api/movements", json={"kind": "IN", "product_id": other, "location_id": self.main, "qty": 5})
        self.assertEqual(self.c.delete(f"/api/products/{self.pid}", json={"with_history": True}).status_code, 200)
        db = stock.connect()
        self.assertEqual(db.execute("SELECT COUNT(*) FROM counts WHERE product_id=?", (self.pid,)).fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM movements WHERE product_id=?", (other,)).fetchone()[0], 1)
        db.close()

    def test_cannot_delete_raw_material_still_in_use(self):
        rm = self.c.post("/api/products", json={"sku": "RM", "name": "Rod", "unit": "kg"}).get_json()["id"]
        self.c.put(f"/api/products/{self.pid}", json={"sku": "B1", "name": "Bolt", "material_sku": "RM", "material_per_1000": 20})
        r = self.c.delete(f"/api/products/{rm}", json={"with_history": True})
        self.assertEqual(r.status_code, 409)
        self.assertIn("B1", r.get_json()["error"])

    def test_only_admin_can_delete_products(self):
        self.c.post("/api/users", json={"username": "kim", "password": "password-kim", "role": "staff"})
        kim = client_as("kim", "password-kim")
        self.assertEqual(kim.delete(f"/api/products/{self.pid}", json={"with_history": True}).status_code, 403)
        self.assertEqual(len(self.c.get("/api/products").get_json()), 1)

    def test_deactivate_location_with_stock_blocked(self):
        self.move("IN", 10)
        r = self.c.put(f"/api/locations/{self.main}", json={"name": "Main", "active": False})
        self.assertEqual(r.status_code, 400)

    def test_import_products_and_opening_stock(self):
        r = self.c.post("/api/import/products", json={"csv": "sku,name,unit,min_stock\nN1,Nut,pcs,50\nB1,Bolt renamed,pcs,100\n"})
        self.assertEqual(r.get_json(), {"created": 1, "updated": 1})
        r = self.c.post("/api/import/opening-stock", json={"csv": "sku,location,qty,lot\nN1,Rack 7,400,X1\nB1,Main,25,\n"})
        self.assertEqual(r.get_json(), {"imported": 2})
        by_sku = {s["sku"]: s["total"] for s in self.c.get("/api/stock").get_json()}
        self.assertEqual(by_sku, {"B1": 25, "N1": 400})

    def test_bad_import_is_all_or_nothing(self):
        r = self.c.post("/api/import/opening-stock", json={"csv": "sku,location,qty\nB1,Main,10\nNOPE,Main,5\n"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.total(), 0)

    def test_exports_and_dashboard(self):
        self.move("IN", 40)
        self.assertIn("B1", self.c.get("/api/export/stock.csv").get_data(as_text=True))
        self.assertIn("Pranim", self.c.get("/api/export/movements.csv").get_data(as_text=True))
        d = self.c.get("/api/dashboard").get_json()
        self.assertEqual((d["products"], d["low_count"], d["movements_today"]), (1, 1, 1))

    def test_barcode_lookup_and_uniqueness(self):
        self.c.put(f"/api/products/{self.pid}", json={"sku": "B1", "name": "Bolt", "min_stock": 100, "barcode": "5901234123457"})
        self.assertEqual(self.c.get("/api/lookup?code=5901234123457").get_json()["sku"], "B1")
        self.assertEqual(self.c.get("/api/lookup?code=b1").get_json()["id"], self.pid)  # SKU, case-insensitive
        self.assertEqual(self.c.get("/api/lookup?code=nope").status_code, 404)
        r = self.c.post("/api/products", json={"sku": "B2", "name": "Other", "barcode": "5901234123457"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("Barkodi", r.get_json()["error"])
        self.assertEqual(self.c.post("/api/products", json={"sku": "B3", "name": "x"}).status_code, 201)  # empty barcodes don't clash
        self.assertEqual(self.c.post("/api/products", json={"sku": "B4", "name": "y"}).status_code, 201)

    def test_reverse_receipt(self):
        self.move("IN", 100, lot="L1")
        mid = self.c.get("/api/movements").get_json()[0]["id"]
        self.assertEqual(self.c.post(f"/api/movements/{mid}/reverse", json={"note": "typo"}).status_code, 201)
        self.assertEqual(self.total(), 0)
        self.assertEqual(self.c.post(f"/api/movements/{mid}/reverse", json={}).status_code, 400)  # already reversed
        rows = self.c.get("/api/movements").get_json()
        self.assertTrue(rows[1]["reversed"])
        self.assertEqual(rows[0]["reversal_of"], mid)
        self.assertIn("typo", rows[0]["note"])
        self.assertEqual(self.c.post(f"/api/movements/{rows[0]['id']}/reverse", json={}).status_code, 400)  # a reversal can't be reversed

    def test_cannot_reverse_receipt_that_was_already_used(self):
        self.move("IN", 100)
        mid = self.c.get("/api/movements").get_json()[0]["id"]
        self.move("OUT", 80)
        self.assertEqual(self.c.post(f"/api/movements/{mid}/reverse", json={}).status_code, 400)
        self.assertEqual(self.total(), 20)

    def test_reverse_transfer_restores_both_locations(self):
        self.move("IN", 100)
        self.move("TRANSFER", 40, to_location_id=self.pack)
        leg = next(r for r in self.c.get("/api/movements").get_json() if r["kind"] == "TRANSFER_OUT")
        self.assertEqual(self.c.post(f"/api/movements/{leg['id']}/reverse", json={}).status_code, 201)
        locs = {l["location"]: l["qty"] for l in self.c.get("/api/stock").get_json()[0]["locations"]}
        self.assertEqual(locs, {"Main": 100})

    def test_reverse_lot_receipt_cannot_drive_location_negative(self):
        self.move("IN", 100, lot="X")
        mid = self.c.get("/api/movements").get_json()[0]["id"]
        self.move("OUT", 100)  # no lot given: drains the location
        self.assertEqual(self.c.post(f"/api/movements/{mid}/reverse", json={}).status_code, 400)

    def test_reorder_list_and_dashboard_activity(self):
        self.move("IN", 40)  # minimum is 100
        csv_text = self.c.get("/api/export/reorder.csv").get_data(as_text=True)
        self.assertIn("B1", csv_text)
        self.assertIn(",60", csv_text)  # shortfall
        act = self.c.get("/api/dashboard").get_json()["activity"]
        self.assertEqual(len(act), 14)
        self.assertEqual(act[-1]["in"], 1)

    def test_prodata_not_configured(self):
        self.assertEqual(self.c.post("/api/prodata/sync", json={}).status_code, 501)
        self.assertFalse(self.c.get("/api/prodata/status").get_json()["configured"])


class AuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = client_as("admin", ADMIN_PW)
        for name, role in (("sam", "staff"), ("vic", "viewer")):
            cls.admin.post("/api/users", json={"username": name, "password": "password-" + name, "role": role})
        db = stock.connect()
        db.execute("DELETE FROM counts"); db.execute("DELETE FROM pending_counts"); db.execute("DELETE FROM lot_files"); db.execute("DELETE FROM cost_history"); db.execute("DELETE FROM norm_versions"); db.execute("DELETE FROM price_proposals"); db.execute("DELETE FROM price_history"); db.execute("DELETE FROM movements"); db.execute("DELETE FROM customers"); db.execute("DELETE FROM po_lines"); db.execute("DELETE FROM purchase_orders"); db.execute("DELETE FROM products"); db.execute("DELETE FROM locations")
        db.execute("INSERT INTO locations(name) VALUES ('Main')")
        db.close()
        cls.pid = cls.admin.post("/api/products", json={"sku": "AUTH1", "name": "Auth bolt"}).get_json()["id"]
        cls.lid = cls.admin.get("/api/locations").get_json()[0]["id"]

    def test_everything_requires_login(self):
        anon = stock.app.test_client()
        for path in ("/api/stock", "/api/products", "/api/dashboard", "/api/export/stock.csv", "/api/users", "/api/me"):
            self.assertEqual(anon.get(path).status_code, 401, path)
        self.assertEqual(anon.post("/api/movements", json={}).status_code, 401)
        self.assertEqual(anon.get("/healthz").status_code, 200)
        self.assertEqual(anon.get("/").status_code, 200)  # the page itself shows the login form

    def test_wrong_password_and_unknown_user(self):
        c = stock.app.test_client()
        self.assertEqual(c.post("/api/login", json={"username": "admin", "password": "nope"}).status_code, 401)
        self.assertEqual(c.post("/api/login", json={"username": "ghost", "password": "nope"}).status_code, 401)

    def test_staff_can_book_movements_but_not_edit_catalogue(self):
        sam = client_as("sam", "password-sam")
        r = sam.post("/api/movements", json={"kind": "IN", "product_id": self.pid, "location_id": self.lid, "qty": 5})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(sam.get("/api/movements").get_json()[0]["operator"], "sam")  # operator comes from the login
        self.assertEqual(sam.post("/api/products", json={"sku": "X", "name": "X"}).status_code, 403)
        self.assertEqual(sam.post("/api/locations", json={"name": "X"}).status_code, 403)
        self.assertEqual(sam.post("/api/import/products", json={"csv": "sku,name\nX,X"}).status_code, 403)
        self.assertEqual(sam.get("/api/users").status_code, 403)
        self.assertEqual(sam.post("/api/movements/1/reverse", json={}).status_code, 403)  # reversing is admin-only
        self.assertEqual(sam.post("/api/prodata/sync", json={}).status_code, 403)

    def test_operator_in_request_is_ignored(self):
        sam = client_as("sam", "password-sam")
        sam.post("/api/movements", json={"kind": "IN", "product_id": self.pid, "location_id": self.lid, "qty": 1, "operator": "someone else"})
        self.assertEqual(sam.get("/api/movements").get_json()[0]["operator"], "sam")

    def test_viewer_is_read_only(self):
        vic = client_as("vic", "password-vic")
        self.assertEqual(vic.get("/api/stock").status_code, 200)
        self.assertEqual(vic.post("/api/movements", json={"kind": "IN", "product_id": self.pid, "location_id": self.lid, "qty": 1}).status_code, 403)

    def test_json_required_for_writes(self):
        r = self.admin.post("/api/products", data="sku=A&name=B", content_type="application/x-www-form-urlencoded")
        self.assertEqual(r.status_code, 415)

    def test_change_own_password_signs_out_other_sessions(self):
        self.admin.post("/api/users", json={"username": "tmp", "password": "first-password", "role": "staff"})
        a, b = client_as("tmp", "first-password"), client_as("tmp", "first-password")
        self.assertEqual(a.post("/api/me/password", json={"current": "wrong", "new": "second-password"}).status_code, 400)
        self.assertEqual(a.post("/api/me/password", json={"current": "first-password", "new": "short"}).status_code, 400)
        self.assertEqual(a.post("/api/me/password", json={"current": "first-password", "new": "second-password"}).status_code, 200)
        self.assertEqual(a.get("/api/me").status_code, 200)   # this session stays signed in
        self.assertEqual(b.get("/api/me").status_code, 401)   # the other one is signed out
        client_as("tmp", "second-password")

    def test_deactivated_user_is_signed_out_and_cannot_log_in(self):
        uid = self.admin.post("/api/users", json={"username": "gone", "password": "gone-password", "role": "staff"}).get_json()["id"]
        c = client_as("gone", "gone-password")
        self.admin.put(f"/api/users/{uid}", json={"active": False})
        self.assertEqual(c.get("/api/me").status_code, 401)
        r = stock.app.test_client().post("/api/login", json={"username": "gone", "password": "gone-password"})
        self.assertEqual(r.status_code, 401)

    def test_admin_reset_of_password(self):
        uid = self.admin.post("/api/users", json={"username": "reset1", "password": "old-password", "role": "staff"}).get_json()["id"]
        old = client_as("reset1", "old-password")
        self.admin.put(f"/api/users/{uid}", json={"password": "new-password"})
        self.assertEqual(old.get("/api/me").status_code, 401)
        client_as("reset1", "new-password")

    def test_cannot_remove_last_admin(self):
        me = self.admin.get("/api/me").get_json()["id"]
        self.assertEqual(self.admin.put(f"/api/users/{me}", json={"role": "staff"}).status_code, 400)
        self.assertEqual(self.admin.put(f"/api/users/{me}", json={"active": False}).status_code, 400)

    def test_user_validation(self):
        self.assertEqual(self.admin.post("/api/users", json={"username": "a", "password": "long-enough-pw", "role": "staff"}).status_code, 400)
        self.assertEqual(self.admin.post("/api/users", json={"username": "okname", "password": "short", "role": "staff"}).status_code, 400)
        self.assertEqual(self.admin.post("/api/users", json={"username": "okname", "password": "long-enough-pw", "role": "boss"}).status_code, 400)
        self.assertEqual(self.admin.post("/api/users", json={"username": "SAM", "password": "long-enough-pw", "role": "staff"}).status_code, 409)  # case-insensitive

    def test_lockout_after_repeated_failures(self):
        c = stock.app.test_client()
        auth._fails.clear()
        for _ in range(auth.MAX_FAILS):
            self.assertEqual(c.post("/api/login", json={"username": "vic", "password": "bad"}).status_code, 401)
        self.assertEqual(c.post("/api/login", json={"username": "vic", "password": "password-vic"}).status_code, 429)  # even the right one
        auth._fails.clear()
        self.assertEqual(c.post("/api/login", json={"username": "vic", "password": "password-vic"}).status_code, 200)


class MigrationTests(unittest.TestCase):
    def test_old_database_is_upgraded(self):
        import sqlite3
        path = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
        old = sqlite3.connect(path)
        old.executescript("""
            CREATE TABLE products(id INTEGER PRIMARY KEY AUTOINCREMENT, sku TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT '', spec TEXT NOT NULL DEFAULT '', unit TEXT NOT NULL DEFAULT 'pcs',
                min_stock REAL NOT NULL DEFAULT 0, unit_cost REAL, prodata_code TEXT, active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now')));
            CREATE TABLE movements(id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER NOT NULL, location_id INTEGER NOT NULL,
                kind TEXT NOT NULL, qty REAL NOT NULL, lot TEXT NOT NULL DEFAULT '', reference TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '', operator TEXT NOT NULL DEFAULT '', transfer_id TEXT,
                prodata_synced INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')));
            INSERT INTO products(sku, name) VALUES ('OLD1', 'Old product');""")
        old.commit()
        old.close()
        original = stock.DB_PATH
        stock.DB_PATH = path
        try:
            stock.init_db()
            stock.init_db()  # must be safe to repeat
            db = stock.connect()
            self.assertIn("barcode", {r["name"] for r in db.execute("PRAGMA table_info(products)")})
            self.assertIn("reversal_of", {r["name"] for r in db.execute("PRAGMA table_info(movements)")})
            self.assertEqual(db.execute("SELECT sku FROM products").fetchone()["sku"], "OLD1")
            db.close()
        finally:
            stock.DB_PATH = original


if __name__ == "__main__":
    unittest.main()


class InsightsTests(unittest.TestCase):
    """Analytics on a ledger with known demand."""

    def setUp(self):
        from datetime import date, timedelta
        import insights
        self.insights, self.today = insights, date.today()
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history", "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "production_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        db.execute("INSERT INTO locations(name) VALUES ('Main')")
        loc = db.execute("SELECT id FROM locations").fetchone()[0]
        rows = [("STEADY", 1000, 1.0), ("SLOW", 0, 2.0), ("SPIKY", 0, 0.5)]
        self.ids = {}
        for sku, mn, cost in rows:
            self.ids[sku] = db.execute("INSERT INTO products(sku,name,min_stock,unit_cost) VALUES (?,?,?,?)", (sku, sku, mn, cost)).lastrowid
        start = self.today - timedelta(days=89)

        def mv(sku, kind, qty, d):
            db.execute("INSERT INTO movements(product_id,location_id,kind,qty,created_at,operator) VALUES (?,?,?,?,?,?)",
                       (self.ids[sku], loc, kind, qty, f"{d} 10:00:00", "t"))
        mv("STEADY", "IN", 20000, start)
        mv("SLOW", "IN", 500, start)
        mv("SPIKY", "IN", 10000, start)
        for i in range(90):                      # 100 a day, every day
            mv("STEADY", "OUT", -100, start + timedelta(days=i))
        for i in range(0, 90, 3):                # 10 every third day, one huge issue
            mv("SPIKY", "OUT", -(500 if i == 45 else 10), start + timedelta(days=i))
        db.commit()
        db.close()
        self.c = client_as("admin", ADMIN_PW)

    def item(self, data, sku):
        return next(i for i in data["items"] if i["sku"] == sku)

    def test_steady_demand_numbers(self):
        d = self.c.get("/api/insights?lead_days=10&window=90").get_json()
        s = self.item(d, "STEADY")
        self.assertEqual(s["on_hand"], 11000)
        self.assertEqual(s["avg_daily"], 100)
        self.assertEqual(s["cover_days"], 110)
        self.assertEqual(s["safety_stock"], 0)          # no variation -> no safety stock
        self.assertEqual(s["reorder_point"], 1000)      # 100/day * 10 days
        self.assertEqual(s["status"], "ok")
        self.assertEqual(s["xyz"], "X")
        self.assertEqual(s["abc"], "A")
        self.assertEqual(s["forecast_30d"], 3000)
        self.assertEqual(len(s["spark"]), 30)

    def test_order_now_and_quantity(self):
        d = self.c.get("/api/insights?lead_days=120&window=90").get_json()
        s = self.item(d, "STEADY")
        self.assertEqual(s["status"], "order_now")      # 11,000 on hand < 12,000 needed over the lead time
        self.assertEqual(s["order_qty"], 4000)          # up to 12,000 + 30 days (3,000), rounded up

    def test_slow_stock_and_no_demand(self):
        d = self.c.get("/api/insights").get_json()
        self.assertEqual([r["sku"] for r in d["slow"]], ["SLOW"])
        self.assertEqual(d["slow"][0]["value_on_hand"], 1000)
        self.assertEqual(self.item(d, "SLOW")["status"], "no_demand")

    def test_unusual_issue_is_flagged(self):
        d = self.c.get("/api/insights").get_json()
        flagged = [a for a in d["anomalies"] if a["sku"] == "SPIKY"]
        self.assertEqual(len(flagged), 1)
        self.assertEqual(flagged[0]["qty"], 500)

    def test_reversed_issue_is_not_demand(self):
        mid = stock.connect().execute("SELECT MAX(id) FROM movements WHERE kind='OUT' AND product_id=?", (self.ids["STEADY"],)).fetchone()[0]
        self.assertEqual(self.c.post(f"/api/movements/{mid}/reverse", json={}).status_code, 201)
        s = self.item(self.c.get("/api/insights?window=90").get_json(), "STEADY")
        self.assertLess(s["avg_daily"], 100)

    def test_bad_params_and_csv(self):
        self.assertEqual(self.c.get("/api/insights?lead_days=0").status_code, 400)
        r = self.c.get("/api/export/insights.csv")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Porosia e sugjeruar", r.get_data(as_text=True))

    def test_round_up(self):
        r = self.insights.round_up
        self.assertEqual([r(0), r(7.2), r(141), r(1201), r(12001)], [0, 8, 150, 1300, 13000])


class MaterialTests(unittest.TestCase):
    """Raw material requirements from finished goods."""

    def setUp(self):
        from datetime import date, timedelta
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history", "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "production_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        db.execute("INSERT INTO locations(name) VALUES ('Main')")
        db.close()
        self.c = client_as("admin", ADMIN_PW)
        p = lambda **kw: self.c.post("/api/products", json=kw)
        self.wire = p(sku="WIRE", name="Wire rod", unit="kg").get_json()["id"]
        r = p(sku="BOLT", name="Bolt", material_sku="wire", material_per_1000=20)
        self.assertEqual(r.status_code, 201, r.get_json())
        self.bolt = r.get_json()["id"]
        db = stock.connect()
        loc = db.execute("SELECT id FROM locations").fetchone()[0]
        start = date.today() - timedelta(days=89)
        ins = lambda pid, kind, q, d: db.execute(
            "INSERT INTO movements(product_id,location_id,kind,qty,created_at,operator) VALUES (?,?,?,?,?,'t')", (pid, loc, kind, q, f"{d} 10:00:00"))
        ins(self.wire, "IN", 500, start)
        ins(self.bolt, "IN", 100000, start)
        for i in range(90):                                   # 1,000 bolts a day -> 20 kg wire a day
            ins(self.bolt, "OUT", -1000, start + timedelta(days=i))
        db.commit()
        db.close()

    def test_link_saved_and_validated(self):
        prod = next(x for x in self.c.get("/api/products").get_json() if x["sku"] == "BOLT")
        self.assertEqual((prod["material_id"], prod["material_per_1000"]), (self.wire, 20))
        bad = lambda **kw: self.c.put(f"/api/products/{self.bolt}", json={"sku": "BOLT", "name": "Bolt", **kw}).status_code
        self.assertEqual(bad(material_sku="NOPE", material_per_1000=5), 400)
        self.assertEqual(bad(material_sku="BOLT", material_per_1000=5), 400)
        self.assertEqual(bad(material_sku="WIRE", material_per_1000=0), 400)
        self.assertEqual(self.c.put(f"/api/products/{self.wire}", json={"sku": "WIRE", "name": "W", "material_sku": "BOLT", "material_per_1000": 1}).status_code, 400)
        self.assertEqual(bad(), 200)   # no material field -> link kept
        prod = next(x for x in self.c.get("/api/products").get_json() if x["sku"] == "BOLT")
        self.assertEqual(prod["material_id"], self.wire)
        self.assertEqual(bad(material_sku=""), 200)   # empty -> unlinked
        prod = next(x for x in self.c.get("/api/products").get_json() if x["sku"] == "BOLT")
        self.assertIsNone(prod["material_id"])

    def test_requirement_numbers(self):
        d = self.c.get("/api/insights?lead_days=5&window=90").get_json()
        m = d["materials"][0]
        self.assertEqual(m["sku"], "WIRE")
        self.assertEqual(m["need_per_day"], 20)
        self.assertEqual(m["need_30d"], 600)
        self.assertEqual(m["need_now"], 0)            # 10,000 bolts on hand cover the 5-day lead time
        self.assertEqual(m["cover_days"], 25)          # 500 kg / 20 kg a day
        self.assertEqual(m["status"], "watch")         # 500 < 100 + 600
        d = self.c.get("/api/insights?lead_days=30&window=90").get_json()
        m = d["materials"][0]
        self.assertEqual(m["need_now"], 1000)          # make 50,000 bolts (up to 30+30 days) x 20 kg/1000
        self.assertEqual(m["status"], "order_now")
        self.assertEqual(m["order_qty"], 1700)         # 1000 + 20*30 + 20*30 - 500 = 1700
        self.assertEqual(d["summary"]["materials_short"], 1)

    def test_csv_import_links(self):
        csv = "sku,name,unit,material_sku,material_per_1000\nNUT,Nut,pcs,ROD,5\nROD,Rod,kg,,\n"
        r = self.c.post("/api/import/products", json={"csv": csv})
        self.assertEqual(r.status_code, 200, r.get_json())
        prods = {x["sku"]: x for x in self.c.get("/api/products").get_json()}
        self.assertEqual(prods["NUT"]["material_id"], prods["ROD"]["id"])
        r = self.c.post("/api/import/products", json={"csv": "sku,name,material_sku,material_per_1000\nNUT,Nut,MISSING,5\n"})
        self.assertEqual(r.status_code, 400)


class ValueTurnoverTests(unittest.TestCase):
    def setUp(self):
        from datetime import date, timedelta
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history", "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "production_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        db.execute("INSERT INTO locations(name) VALUES ('Main')")
        loc = db.execute("SELECT id FROM locations").fetchone()[0]
        pid = db.execute("INSERT INTO products(sku,name,category,unit_cost) VALUES ('P','P','Bolts',2)").lastrowid
        db.execute("INSERT INTO products(sku,name) VALUES ('NOCOST','N')")
        today = date.today()
        ins = lambda kind, q, d: db.execute(
            "INSERT INTO movements(product_id,location_id,kind,qty,created_at,operator) VALUES (?,?,?,?,?,'t')", (pid, loc, kind, q, f"{d} 10:00:00"))
        ins("IN", 300, today - timedelta(days=100))
        for i in range(30):                      # issue 10 and receive 10 each day: stock stays at 300
            d = today - timedelta(days=i)
            ins("OUT", -10, d)
            ins("IN", 10, d)
        db.commit()
        db.close()
        self.c = client_as("admin", ADMIN_PW)

    def test_turnover_numbers(self):
        d = self.c.get("/api/insights/value?window=30").get_json()
        s = d["summary"]
        self.assertEqual(s["value_now"], 600)
        self.assertEqual(s["avg_value"], 600)
        self.assertEqual(s["turnover"], 12.2)    # 600 issued / 600 average x 365/30
        self.assertEqual(s["days"], 30)
        self.assertEqual(s["missing_cost"], 1)
        self.assertEqual(d["categories"][0]["category"], "Bolts")
        self.assertEqual(d["months"][-1]["by_category"], {"Bolts": 600})
        self.assertEqual(len(d["months"]), 12)
        self.assertEqual(self.c.get("/api/export/turnover.csv").status_code, 200)


class CacheTests(unittest.TestCase):
    def test_saving_a_movement_refreshes_cached_numbers(self):
        c = client_as("admin", ADMIN_PW)
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history", "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "production_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        loc = db.execute("INSERT INTO locations(name) VALUES ('Main')").lastrowid
        db.close()
        pid = c.post("/api/products", json={"sku": "C1", "name": "Cached"}).get_json()["id"]
        before = c.get("/api/dashboard").get_json()["movements_today"]
        self.assertEqual(c.get("/api/dashboard").get_json()["movements_today"], before)   # served from cache
        self.assertEqual(c.post("/api/movements", json={"kind": "IN", "product_id": pid, "location_id": loc, "qty": 5}).status_code, 201)
        self.assertEqual(c.get("/api/dashboard").get_json()["movements_today"], before + 1)

    def test_gzip(self):
        c = client_as("admin", ADMIN_PW)
        r = c.get("/", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r.headers.get("Content-Encoding"), "gzip")
        import gzip as gz
        self.assertIn(b"<!DOCTYPE html>", gz.decompress(r.data))


class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        from datetime import date, timedelta
        self.today = date.today()
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history", "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "production_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        self.loc = db.execute("INSERT INTO locations(name) VALUES ('Main')").lastrowid
        self.loc2 = db.execute("INSERT INTO locations(name) VALUES ('Hall B')").lastrowid
        self.pid = db.execute("INSERT INTO products(sku,name,category,unit_cost) VALUES ('B1','Bolt','Bolts',0.5)").lastrowid
        self.nid = db.execute("INSERT INTO products(sku,name,category,unit_cost) VALUES ('N1','Nut','Nuts',0.1)").lastrowid
        ins = lambda pid, kind, q, d, h=10, op="t", loc=None: db.execute(
            "INSERT INTO movements(product_id,location_id,kind,qty,created_at,operator) VALUES (?,?,?,?,?,?)",
            (pid, loc or self.loc, kind, q, f"{d} {h:02d}:00:00", op))
        start = self.today - timedelta(days=179)
        ins(self.pid, "IN", 100000, start)
        ins(self.nid, "IN", 5000, start)
        for i in range(180):                         # 100 bolts a day for 180 days, at 9:00 on the last 90 days
            d = start + timedelta(days=i)
            ins(self.pid, "OUT", -100, d, h=9 if i >= 90 else 14, op="ana" if i % 2 else "ben")
        ins(self.nid, "OUT", -1000, self.today, h=8, op="ana")
        db.commit()
        db.close()
        self.c = client_as("admin", ADMIN_PW)

    def test_overview_period_comparison(self):
        d = self.c.get("/api/analytics/overview").get_json()     # last 90 days vs the 90 before
        self.assertEqual(d["kpi"]["issued_value"], 90 * 100 * 0.5 + 100)
        self.assertEqual(d["previous"]["issued_value"], 90 * 100 * 0.5)
        self.assertAlmostEqual(d["change"]["issued_value"], 2.2, places=1)
        self.assertEqual(d["top_products"][0]["sku"], "B1")
        self.assertEqual({c["category"] for c in d["categories"]}, {"Bolts", "Nuts"})
        d = self.c.get("/api/analytics/overview?category=Nuts").get_json()
        self.assertEqual(d["kpi"]["issued_value"], 100)
        self.assertEqual(d["previous"]["issued_value"], 0)
        self.assertIsNone(d["change"]["issued_value"])
        self.assertEqual(self.c.get(f"/api/analytics/overview?location_id={self.loc2}").get_json()["kpi"]["issued_value"], 0)

    def test_bad_filters(self):
        self.assertEqual(self.c.get("/api/analytics/overview?from=2026-02-30").status_code, 400)
        self.assertEqual(self.c.get("/api/analytics/overview?from=2026-05-01&to=2026-01-01").status_code, 400)
        self.assertEqual(self.c.get("/api/analytics/product/99999").status_code, 404)

    def test_product_deep_dive(self):
        d = self.c.get(f"/api/analytics/product/{self.pid}").get_json()
        self.assertEqual(d["period"]["days"], 180)                 # starts at the first movement, not a year back
        self.assertEqual(d["summary"]["issued"], 18000)
        self.assertEqual(d["summary"]["avg_per_day"], 100)
        self.assertEqual(d["daily"][-1]["stock"], 100000 - 18000)
        self.assertEqual(len(d["forecast"]), 12)
        self.assertAlmostEqual(d["forecast"][0]["mid"], 700, delta=1)   # steady 700 a week
        self.assertAlmostEqual(sum(w["share"] for w in d["weekday"]), 100, delta=0.5)   # rounded shares

    def test_holt_forecast(self):
        import analytics
        self.assertEqual(analytics.holt_forecast([5] * 6), [])
        f = analytics.holt_forecast([10, 20, 30, 40, 50, 60, 70, 80, 90, 100])
        self.assertAlmostEqual(f[0]["mid"], 110, delta=0.5)
        self.assertLessEqual(f[0]["low"], f[0]["mid"])
        self.assertGreater(f[5]["high"] - f[5]["low"], f[0]["high"] - f[0]["low"] - 1e-9)

    def test_activity(self):
        d = self.c.get("/api/analytics/activity").get_json()
        self.assertEqual(d["totals"]["issued"], 91)
        self.assertEqual(d["totals"]["busiest_slot"]["hour"], 9)
        self.assertEqual(sum(map(sum, d["heatmap"])), 91)
        self.assertEqual({p["operator"] for p in d["people"]}, {"ana", "ben"})

    def test_stocktake_accuracy(self):
        post = lambda counted: self.c.post("/api/movements", json={"kind": "ADJUST", "product_id": self.nid, "location_id": self.loc, "counted": counted})
        self.assertEqual(post(4000).status_code, 200)                    # matches: recorded, no movement
        self.assertEqual(post(3990).status_code, 201)                    # 10 missing
        d = self.c.get("/api/analytics/stocktake").get_json()
        self.assertEqual(d["summary"]["counts"], 2)
        self.assertEqual(d["summary"]["accuracy"], 50)
        self.assertEqual(d["summary"]["loss"], 1.0)
        self.assertEqual(d["differences"][0]["diff"], -10)
        mid = stock.connect().execute("SELECT MAX(id) FROM movements WHERE kind='ADJUST'").fetchone()[0]
        self.assertEqual(self.c.post(f"/api/movements/{mid}/reverse", json={}).status_code, 201)
        d = self.c.get("/api/analytics/stocktake").get_json()
        self.assertEqual((d["summary"]["counts"], d["summary"]["accuracy"]), (1, 100))   # the wrong count is dropped


class UnitTests(unittest.TestCase):
    def setUp(self):
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history", "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "production_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        self.loc = db.execute("INSERT INTO locations(name) VALUES ('Main')").lastrowid
        db.commit(); db.close()
        self.c = client_as("admin", ADMIN_PW)

    def test_kg_is_default_and_pieces_are_whole(self):
        kg = self.c.post("/api/products", json={"sku": "W", "name": "Wire"}).get_json()["id"]
        pcs = self.c.post("/api/products", json={"sku": "B", "name": "Bolt", "unit": "unit"}).get_json()["id"]
        units = {p["sku"]: p["unit"] for p in self.c.get("/api/products").get_json()}
        self.assertEqual(units, {"W": "kg", "B": "pcs"})
        mv = lambda pid, q: self.c.post("/api/movements", json={"kind": "IN", "product_id": pid, "location_id": self.loc, "qty": q})
        self.assertEqual(mv(kg, 12.5).status_code, 201)
        self.assertEqual(mv(pcs, 2.5).status_code, 400)
        self.assertEqual(mv(pcs, 3).status_code, 201)
        r = self.c.post("/api/movements", json={"kind": "ADJUST", "product_id": pcs, "location_id": self.loc, "counted": 1.5})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.c.post("/api/products", json={"sku": "X", "name": "X", "unit": "box"}).status_code, 400)


class OpeningStockTests(unittest.TestCase):
    def setUp(self):
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history", "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "production_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        db.commit(); db.close()
        self.c = client_as("admin", ADMIN_PW)

    def test_dated_opening_stock_and_metres(self):
        csv = "sku,name,unit,unit_cost\nP1,Pahi elastike,M,10.45\nB1,Bulon,KG,1.4583\n"
        self.assertEqual(self.c.post("/api/import/products", json={"csv": csv}).status_code, 200)
        units = {p["sku"]: p["unit"] for p in self.c.get("/api/products").get_json()}
        self.assertEqual(units, {"P1": "m", "B1": "kg"})
        r = self.c.post("/api/import/opening-stock", json={"csv": "sku,location,qty,date\nP1,Magazina kryesore,1998.5,2025-12-31\nB1,Magazina kryesore,320,2025-12-31\n"})
        self.assertEqual(r.status_code, 200, r.get_json())
        dates = {r["created_at"] for r in self.c.get("/api/movements").get_json()}
        self.assertEqual(dates, {"2025-12-31 23:59:00"})
        # opening stock is stock that was already there: not a receipt in analytics
        o = self.c.get("/api/analytics/overview?from=2025-12-01&to=2025-12-31").get_json()
        self.assertEqual(o["kpi"]["received_value"], 0)
        self.assertAlmostEqual(o["stock"]["value"], 1998.5 * 10.45 + 320 * 1.4583, places=2)
        bad = self.c.post("/api/import/opening-stock", json={"csv": "sku,location,qty,date\nB1,Magazina kryesore,1,2099-01-01\n"})
        self.assertEqual(bad.status_code, 400)


class DoubleBookingTests(unittest.TestCase):
    def setUp(self):
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history", "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "production_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        db.execute("INSERT INTO locations(name) VALUES ('Main')")
        db.close()
        self.c = client_as("admin", ADMIN_PW)
        self.pid = self.c.post("/api/products", json={"sku": "D1", "name": "Nut"}).get_json()["id"]
        self.loc = self.c.get("/api/locations").get_json()[0]["id"]

    def post(self, **kw):
        return self.c.post("/api/movements", json={"kind": "IN", "product_id": self.pid, "location_id": self.loc, "qty": 5, **kw})

    def total(self):
        return self.c.get("/api/stock").get_json()[0]["total"]

    def test_same_client_id_books_once(self):
        a, b = self.post(client_id="tap-0001-abcdef"), self.post(client_id="tap-0001-abcdef")
        self.assertEqual((a.status_code, b.status_code), (201, 201))
        self.assertEqual(a.get_json(), b.get_json())
        self.assertEqual(self.total(), 5)
        self.post(client_id="tap-0002-abcdef")
        self.post()                                                   # no id: old clients still work
        self.assertEqual(self.total(), 15)

    def test_failed_request_can_be_retried_with_same_id(self):
        r = self.c.post("/api/movements", json={"kind": "OUT", "product_id": self.pid, "location_id": self.loc, "qty": 5, "client_id": "retry-000001"})
        self.assertEqual(r.status_code, 400)                          # nothing on hand: refused, and not remembered
        self.post()
        r = self.c.post("/api/movements", json={"kind": "OUT", "product_id": self.pid, "location_id": self.loc, "qty": 5, "client_id": "retry-000001"})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(self.total(), 0)

    def test_ids_are_per_user_and_validated(self):
        self.assertEqual(self.post(client_id="short").status_code, 400)
        self.assertEqual(self.post(client_id=123456789).status_code, 400)
        self.c.post("/api/users", json={"username": "dbl", "password": "dbl-pass-1", "role": "staff"})
        other = client_as("dbl", "dbl-pass-1")
        self.post(client_id="shared-id-0001")
        other.post("/api/movements", json={"kind": "IN", "product_id": self.pid, "location_id": self.loc, "qty": 5, "client_id": "shared-id-0001"})
        self.assertEqual(self.total(), 10)

    def test_stocktake_replay(self):
        self.post()
        a = self.c.post("/api/movements", json={"kind": "ADJUST", "product_id": self.pid, "location_id": self.loc, "counted": 3, "client_id": "count-000001"})
        b = self.c.post("/api/movements", json={"kind": "ADJUST", "product_id": self.pid, "location_id": self.loc, "counted": 3, "client_id": "count-000001"})
        self.assertEqual(a.get_json(), b.get_json())
        self.assertEqual(self.total(), 3)
        db = stock.connect()
        self.assertEqual(db.execute("SELECT COUNT(*) FROM counts").fetchone()[0], 1)
        db.close()


class PurchaseOrderTests(unittest.TestCase):
    def setUp(self):
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history", "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "production_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        db.execute("DELETE FROM users WHERE username != 'admin'")
        db.execute("INSERT INTO locations(name) VALUES ('Main')")
        db.close()
        self.c = client_as("admin", ADMIN_PW)
        self.bolt = self.c.post("/api/products", json={"sku": "P1", "name": "Bolt", "unit": "pcs", "unit_cost": 0.1}).get_json()["id"]
        self.rod = self.c.post("/api/products", json={"sku": "R1", "name": "Wire rod"}).get_json()["id"]
        self.loc = self.c.get("/api/locations").get_json()[0]["id"]
        self.sup = self.c.post("/api/suppliers", json={"name": "Steel Co", "lead_days": 21}).get_json()["id"]

    def make(self, send=True, **kw):
        body = {"supplier_id": self.sup, "send": send, "expected_date": "2026-01-15",
                "lines": [{"product_id": self.bolt, "qty": 1000, "unit_cost": 0.09}, {"product_id": self.rod, "qty": 500.5}], **kw}
        r = self.c.post("/api/purchase-orders", json=body)
        self.assertEqual(r.status_code, 201, r.get_json())
        return r.get_json()["id"]

    def po(self, pid):
        return self.c.get(f"/api/purchase-orders/{pid}").get_json()

    def receive(self, pid, lines, client=None, **kw):
        return (client or self.c).post(f"/api/purchase-orders/{pid}/receive", json={"location_id": self.loc, "lines": lines, **kw})

    def test_numbering_and_validation(self):
        a, b = self.make(), self.make(send=False)
        self.assertRegex(self.po(a)["number"], r"^PO-\d{4}-0001$")
        self.assertTrue(self.po(b)["number"].endswith("-0002"))
        self.assertEqual(self.po(b)["status"], "draft")
        self.assertEqual(self.po(a)["value"], 90)
        bad = [{"lines": []}, {"lines": [{"product_id": self.bolt, "qty": 1.5}]},   # pieces are whole numbers
               {"lines": [{"product_id": self.bolt, "qty": 1}, {"product_id": self.bolt, "qty": 2}]}, {"supplier_id": 999}]
        for b_ in bad:
            self.assertEqual(self.c.post("/api/purchase-orders", json={"supplier_id": self.sup, **b_}).status_code, 400, b_)

    def test_receive_partial_then_full_and_reverse(self):
        pid = self.make()
        lines = {l["sku"]: l for l in self.po(pid)["lines"]}
        r = self.receive(pid, [{"line_id": lines["P1"]["id"], "qty": 400, "lot": "H1"}], reference="DN-7")
        self.assertEqual(r.get_json()["status"], "partial")
        po = self.po(pid)
        self.assertEqual({l["sku"]: l["remaining"] for l in po["lines"]}, {"P1": 600, "R1": 500.5})
        self.assertEqual(po["receipts"][0]["reference"], po["number"] + " / DN-7")
        self.assertEqual(po["receipts"][0]["lot"], "H1")
        stock_ = {s["sku"]: s for s in self.c.get("/api/stock").get_json()}
        self.assertEqual((stock_["P1"]["total"], stock_["P1"]["on_order"]), (400, 600))
        r = self.receive(pid, [{"line_id": lines["P1"]["id"], "qty": 600}, {"line_id": lines["R1"]["id"], "qty": 500.5}])
        self.assertEqual(r.get_json()["status"], "received")
        self.assertEqual(self.c.get("/api/stock").get_json()[0]["on_order"], 0)
        self.assertEqual(self.receive(pid, [{"line_id": lines["P1"]["id"], "qty": 1}]).status_code, 400)  # closed for receipts
        # reversing a receipt reopens the order
        mid = self.po(pid)["receipts"][-1]["id"]
        self.assertEqual(self.c.post(f"/api/movements/{mid}/reverse", json={}).status_code, 201)
        self.assertEqual(self.po(pid)["status"], "partial")
        self.assertEqual({l["sku"]: l["remaining"] for l in self.po(pid)["lines"]}["R1"], 500.5)

    def test_receive_rules(self):
        draft = self.make(send=False)
        line = self.po(draft)["lines"][0]["id"]
        self.assertEqual(self.receive(draft, [{"line_id": line, "qty": 1}]).status_code, 400)   # not sent yet
        pid = self.make()
        other = self.po(pid)["lines"][0]["id"]
        self.assertEqual(self.receive(pid, [{"line_id": line, "qty": 1}]).status_code, 400)     # line of another order
        self.assertEqual(self.receive(pid, [{"line_id": other, "qty": 0}]).status_code, 400)    # nothing to book
        self.assertEqual(self.receive(pid, [{"line_id": other, "qty": 2.5}]).status_code, 400)  # whole pieces

    def test_receive_twice_with_same_id_books_once(self):
        pid = self.make()
        line = self.po(pid)["lines"][0]["id"]
        for _ in range(2):
            self.assertEqual(self.receive(pid, [{"line_id": line, "qty": 100}], client_id="recv-00000001").status_code, 201)
        self.assertEqual(self.po(pid)["lines"][0]["received"], 100)

    def test_status_changes_and_editing(self):
        draft = self.make(send=False)
        self.assertEqual(self.c.post(f"/api/purchase-orders/{draft}/status", json={"status": "closed"}).status_code, 400)
        r = self.c.put(f"/api/purchase-orders/{draft}", json={"supplier_id": self.sup, "lines": [{"product_id": self.rod, "qty": 7}], "note": "x"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual([l["qty"] for l in self.po(draft)["lines"]], [7])
        self.assertEqual(self.c.post(f"/api/purchase-orders/{draft}/status", json={"status": "ordered"}).status_code, 200)
        self.assertIsNotNone(self.po(draft)["order_date"])
        line = self.po(draft)["lines"][0]["id"]
        self.receive(draft, [{"line_id": line, "qty": 3}])
        self.assertEqual(self.c.put(f"/api/purchase-orders/{draft}", json={"lines": [{"product_id": self.rod, "qty": 9}]}).status_code, 400)
        self.assertEqual(self.c.post(f"/api/purchase-orders/{draft}/status", json={"status": "cancelled"}).status_code, 400)
        self.assertEqual(self.c.post(f"/api/purchase-orders/{draft}/status", json={"status": "closed"}).status_code, 200)
        self.assertEqual(self.c.get("/api/stock").get_json()[1]["on_order"], 0)               # closed: no longer expected
        open_ = self.c.get("/api/purchase-orders?status=open").get_json()
        self.assertEqual(open_, [])

    def test_roles(self):
        pid = self.make()
        line = self.po(pid)["lines"][0]["id"]
        self.c.post("/api/users", json={"username": "store1", "password": "store-pass-1", "role": "staff"})
        self.c.post("/api/users", json={"username": "look1", "password": "look-pass-1", "role": "viewer"})
        staff, viewer = client_as("store1", "store-pass-1"), client_as("look1", "look-pass-1")
        self.assertEqual(self.receive(pid, [{"line_id": line, "qty": 1}], client=staff).status_code, 201)
        self.assertEqual(staff.post("/api/purchase-orders", json={"supplier_id": self.sup}).status_code, 403)
        self.assertEqual(staff.post("/api/suppliers", json={"name": "X"}).status_code, 403)
        self.assertEqual(self.receive(pid, [{"line_id": line, "qty": 1}], client=viewer).status_code, 403)
        self.assertEqual(viewer.get("/api/purchase-orders").status_code, 200)

    def test_reorder_advice_counts_what_is_on_order(self):
        db = stock.connect()
        for i in range(40):   # steady use of 10 pcs a day, nothing left
            db.execute("INSERT INTO movements(product_id, location_id, kind, qty, created_at) VALUES (?,?,?,?, datetime('now','localtime', ?))",
                       (self.bolt, self.loc, "IN" if i == 0 else "OUT", 400 if i == 0 else -10, f"-{40 - i} days"))
        db.close()
        item = lambda: next(i for i in self.c.get("/api/insights").get_json()["items"] if i["sku"] == "P1")
        self.assertEqual(item()["status"], "order_now")
        self.c.post("/api/purchase-orders", json={"supplier_id": self.sup, "send": True, "lines": [{"product_id": self.bolt, "qty": 1000}]})
        self.assertEqual(item()["on_order"], 1000)
        self.assertEqual(item()["order_qty"], 0)
        self.assertNotEqual(item()["status"], "order_now")

    def test_supplier_lead_time_and_delete_guard(self):
        pid = self.make()
        db = stock.connect()
        db.execute("UPDATE purchase_orders SET order_date=date('now','localtime','-12 days') WHERE id=?", (pid,))
        db.close()
        lines = self.po(pid)["lines"]
        self.receive(pid, [{"line_id": l["id"], "qty": l["qty"]} for l in lines])
        s = self.c.get("/api/suppliers").get_json()[0]
        self.assertEqual((s["actual_lead_days"], s["deliveries"]), (12, 1))
        self.assertEqual(self.c.post("/api/suppliers", json={"name": "steel co"}).status_code, 409)
        self.assertEqual(self.c.delete(f"/api/products/{self.rod}", json={"with_history": True}).status_code, 409)


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.c = client_as("admin", ADMIN_PW)

    def test_make_list_download_and_prune(self):
        import gzip, sqlite3, time
        os.environ["VINEX_BACKUP_KEEP"] = "2"
        try:
            names = []
            for _ in range(3):
                r = self.c.post("/api/admin/backups", json={})
                self.assertEqual(r.status_code, 201)
                names.append(r.get_json()["name"])
                time.sleep(1.05)                                  # names have one-second resolution
            listed = [b["name"] for b in self.c.get("/api/admin/backups").get_json()["backups"]]
            self.assertEqual(listed, names[:0:-1])                # newest first, oldest pruned
        finally:
            del os.environ["VINEX_BACKUP_KEEP"]
        r = self.c.get(f"/api/admin/backups/{listed[0]}")
        self.assertEqual(r.status_code, 200)
        path = os.path.join(stock.backup.settings(stock.DB_PATH)["dir"], "check.db")
        with open(path, "wb") as f:
            f.write(gzip.decompress(r.get_data()))
        r.close()
        db = sqlite3.connect(path)
        self.assertEqual(db.execute("SELECT username FROM users WHERE username='admin'").fetchone()[0], "admin")
        db.close()
        os.remove(path)
        self.assertEqual(self.c.get("/api/admin/backups/..%2Fstock.db").status_code, 404)
        fresh = self.c.get("/api/admin/backup-now.db")
        self.assertTrue(fresh.get_data().startswith(b"SQLite format 3"))

    def test_only_admin(self):
        self.c.post("/api/users", json={"username": "look2", "password": "look-pass-2", "role": "viewer"})
        v = client_as("look2", "look-pass-2")
        self.assertEqual(v.get("/api/admin/backups").status_code, 403)
        self.assertEqual(v.get("/api/admin/backup-now.db").status_code, 403)

    def test_due(self):
        os.environ["VINEX_BACKUP_HOURS"] = "24"
        try:
            self.c.post("/api/admin/backups", json={})
            self.assertFalse(stock.backup.due(stock.DB_PATH))
        finally:
            os.environ["VINEX_BACKUP_HOURS"] = "0"


class EnhancementTests(unittest.TestCase):
    """Cost on receipts, supplier lead time, customers, stocktake approval and plan, traceability, settings, change log."""

    def setUp(self):
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history", "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "production_orders", "customers", "po_lines",
                  "purchase_orders", "products", "suppliers", "locations", "audit"):
            db.execute(f"DELETE FROM {t}")
        db.execute("DELETE FROM users WHERE username != 'admin'")
        db.execute("DELETE FROM settings WHERE key IN ('approval_value','approval_pct','blind_counts')")
        db.execute("INSERT INTO locations(name) VALUES ('Main'),('Rack B')")
        db.close()
        self.c = client_as("admin", ADMIN_PW)
        self.pid = self.c.post("/api/products", json={"sku": "E1", "name": "Bolt", "unit": "kg", "unit_cost": 2}).get_json()["id"]
        self.main, self.rack = [l["id"] for l in self.c.get("/api/locations").get_json()]

    def mv(self, client=None, **kw):
        return (client or self.c).post("/api/movements", json={"product_id": self.pid, "location_id": self.main, **kw})

    def product(self):
        return next(p for p in self.c.get("/api/products?all=1").get_json() if p["id"] == self.pid)

    def staff(self):
        self.c.post("/api/users", json={"username": "st1", "password": "staff-pass-1", "role": "staff"})
        return client_as("st1", "staff-pass-1")

    def test_numbers_typed_the_albanian_way(self):
        for typed, want in (("1.234,5", 1234.5), ("1,234.5", 1234.5), ("12,5", 12.5), ("1.234.567", 1234567), ("1 234,5", 1234.5), ("0.5", 0.5)):
            self.assertEqual(stock.num(typed, "x"), want, typed)

    def test_receipt_cost_moving_average_and_history(self):
        self.mv(kind="IN", qty=100)                                   # no price: keeps 2.00, stored on the receipt
        self.mv(kind="IN", qty=100, unit_cost="3")                     # (100*2 + 100*3) / 200 = 2.5
        self.assertEqual(self.product()["unit_cost"], 2.5)
        moves = self.c.get("/api/movements").get_json()
        self.assertEqual(sorted(m["unit_cost"] for m in moves), [2, 3])
        db = stock.connect()
        self.assertEqual([r[0] for r in db.execute("SELECT cost FROM cost_history WHERE product_id=? ORDER BY id", (self.pid,))], [2, 2.5])
        db.close()
        self.mv(kind="OUT", qty=200)                                   # empty: the next receipt sets the cost outright
        self.mv(kind="IN", qty=10, unit_cost=4)
        self.assertEqual(self.product()["unit_cost"], 4)

    def test_month_end_value_uses_the_cost_of_its_time(self):
        db = stock.connect()
        db.execute("INSERT INTO movements(product_id, location_id, kind, qty, created_at) VALUES (?,?, 'IN', 10, datetime('now','localtime','-70 days'))", (self.pid, self.main))
        db.execute("UPDATE cost_history SET created_at=datetime('now','localtime','-80 days') WHERE product_id=?", (self.pid,))
        db.close()
        before = self.c.get("/api/insights/value").get_json()["months"]
        self.c.put(f"/api/products/{self.pid}", json={"sku": "E1", "name": "Bolt", "unit": "kg", "unit_cost": 5})
        after = self.c.get("/api/insights/value").get_json()["months"]
        self.assertEqual(after[-3]["total"], before[-3]["total"])       # two months ago: still valued at 2.00
        self.assertEqual(after[-1]["total"], 50)                         # today: the new cost

    def test_supplier_lead_time_drives_the_advice(self):
        sid = self.c.post("/api/suppliers", json={"name": "Wire Co", "lead_days": 40}).get_json()["id"]
        self.c.put(f"/api/products/{self.pid}", json={"sku": "E1", "name": "Bolt", "unit_cost": 2, "supplier_id": sid})
        db = stock.connect()
        for i in range(30):
            db.execute("INSERT INTO movements(product_id, location_id, kind, qty, created_at) VALUES (?,?,?,?, datetime('now','localtime', ?))",
                       (self.pid, self.main, "IN" if i == 0 else "OUT", 1000 if i == 0 else -5, f"-{30 - i} days"))
        db.close()
        item = next(i for i in self.c.get("/api/insights").get_json()["items"] if i["id"] == self.pid)
        self.assertEqual((item["lead_days"], item["lead_source"]), (40, "supplier"))
        self.assertEqual(self.c.put(f"/api/products/{self.pid}", json={"sku": "E1", "name": "Bolt", "supplier_id": 999}).status_code, 400)

    def test_customers_on_issues_and_analytics(self):
        self.mv(kind="IN", qty=100)
        self.mv(kind="OUT", qty=30, customer="Ndërtimi Sh.p.k.")
        self.mv(kind="OUT", qty=10, customer="ndërtimi sh.p.k.")       # same customer, any case
        self.mv(kind="OUT", qty=5)
        cs = self.c.get("/api/customers").get_json()
        self.assertEqual([(c["name"], c["issues"]) for c in cs], [("Ndërtimi Sh.p.k.", 2)])
        d = self.c.get("/api/analytics/customers").get_json()
        top = d["customers"][0]
        self.assertEqual((top["name"], top["value"]), ("Ndërtimi Sh.p.k.", 80))
        self.assertEqual(d["summary"]["with_customer_pct"], round(80 / 90 * 100, 1))
        csv_ = self.c.get("/api/export/movements.csv").get_data(as_text=True)
        self.assertIn("Ndërtimi Sh.p.k.", csv_)

    def test_large_staff_loss_waits_for_approval(self):
        self.mv(kind="IN", qty=100)
        st = self.staff()
        r = self.mv(client=st, kind="ADJUST", counted=95)               # 5 kg = 10 €, 5 %: under both limits
        self.assertEqual(r.status_code, 201)
        r = self.mv(client=st, kind="ADJUST", counted=40)               # 55 kg = 110 €: over 100 €
        self.assertEqual((r.status_code, r.get_json()["pending"]), (202, True))
        self.assertEqual(self.c.get("/api/stock").get_json()[0]["total"], 95)
        pend = self.c.get("/api/stocktake/pending").get_json()
        self.assertEqual((len(pend), pend[0]["delta"], pend[0]["value"]), (1, -55, 110))
        self.assertEqual(st.post(f"/api/stocktake/pending/{pend[0]['id']}/approve", json={}).status_code, 403)
        self.assertEqual(self.c.post(f"/api/stocktake/pending/{pend[0]['id']}/approve", json={}).status_code, 200)
        self.assertEqual(self.c.get("/api/stock").get_json()[0]["total"], 40)
        self.assertEqual(self.c.post(f"/api/stocktake/pending/{pend[0]['id']}/reject", json={}).status_code, 400)
        r = self.mv(kind="ADJUST", counted=1)                            # an admin's own count is booked directly
        self.assertEqual(r.status_code, 201)
        self.c.put("/api/admin/settings", json={"approval_value": 0, "approval_pct": 0})
        self.mv(kind="IN", qty=100)
        self.assertEqual(self.mv(client=st, kind="ADJUST", counted=0).status_code, 201)   # limits off

    def test_count_plan(self):
        self.mv(kind="IN", qty=10)
        plan = self.c.get("/api/stocktake/plan").get_json()
        self.assertEqual(plan["items"][0]["last_count"], None)
        self.assertGreaterEqual(plan["due"], 1)
        self.mv(kind="ADJUST", counted=10)
        item = self.c.get("/api/stocktake/plan").get_json()["items"][0]
        self.assertLess(item["overdue_days"], 0)

    def test_trace_and_certificates(self):
        import base64
        sid = self.c.post("/api/suppliers", json={"name": "Mill"}).get_json()["id"]
        po = self.c.post("/api/purchase-orders", json={"supplier_id": sid, "send": True, "lines": [{"product_id": self.pid, "qty": 50, "unit_cost": 1}]}).get_json()["id"]
        line = self.c.get(f"/api/purchase-orders/{po}").get_json()["lines"][0]["id"]
        self.c.post(f"/api/purchase-orders/{po}/receive", json={"location_id": self.main, "lines": [{"line_id": line, "qty": 50, "lot": "H-77"}]})
        self.mv(kind="OUT", qty=20, lot="H-77", customer="Klienti A")
        st = self.staff()
        pdf = base64.b64encode(b"%PDF-1.4 test certificate").decode()
        r = st.post("/api/lots/files", json={"lot": "H-77", "product_id": self.pid, "filename": "3.1.pdf", "mime": "application/pdf", "data": pdf})
        self.assertEqual(r.status_code, 201)
        fid = r.get_json()["id"]
        bad = st.post("/api/lots/files", json={"lot": "H-77", "filename": "x.pdf", "mime": "application/pdf", "data": base64.b64encode(b"<html>").decode()})
        self.assertEqual(bad.status_code, 400)
        exe = st.post("/api/lots/files", json={"lot": "H-77", "filename": "x.html", "mime": "text/html", "data": pdf})
        self.assertEqual(exe.status_code, 400)
        t = self.c.get("/api/trace?lot=h-77").get_json()
        p = t["products"][0]
        self.assertEqual((p["received"], p["issued"]), (50, 20))
        self.assertEqual(p["customers"], [{"name": "Klienti A", "qty": 20}])
        self.assertTrue(p["suppliers"][0].startswith("Mill (PO-"))
        self.assertEqual(p["on_hand"], {"Main": 30})
        self.assertEqual([f["filename"] for f in t["files"]], ["3.1.pdf"])
        dl = self.c.get(f"/api/lots/files/{fid}")
        self.assertTrue(dl.get_data().startswith(b"%PDF"))
        self.assertEqual(dl.headers["Content-Security-Policy"], "sandbox")
        self.assertEqual(st.delete(f"/api/lots/files/{fid}", json={}).status_code, 403)
        self.assertEqual(self.c.delete(f"/api/lots/files/{fid}", json={}).status_code, 200)

    def test_label_codes(self):
        r = self.c.get("/api/lookup?code=" + "VX1|L|E1|H-9").get_json()
        self.assertEqual((r["id"], r["lot"]), (self.pid, "H-9"))
        r = self.c.get("/api/lookup?code=" + "VX1|P|Rack B").get_json()
        self.assertEqual(r["location_id"], self.rack)
        self.assertEqual(self.c.get("/api/lookup?code=VX1|P|Nowhere").status_code, 404)
        # short codes used on 1D barcode labels
        r = self.c.get(f"/api/lookup?code=VXL{self.pid}-H-9/2").get_json()
        self.assertEqual((r["id"], r["lot"]), (self.pid, "H-9/2"))
        self.assertEqual(self.c.get(f"/api/lookup?code=vxp{self.rack}").get_json()["location_id"], self.rack)
        self.assertEqual(self.c.get("/api/lookup?code=VXP99999").status_code, 404)

    def test_oldest_lot_information(self):
        db = stock.connect()
        db.execute("INSERT INTO movements(product_id, location_id, kind, qty, lot, created_at) VALUES (?,?, 'IN', 5, 'NEW', datetime('now','localtime'))", (self.pid, self.main))
        db.execute("INSERT INTO movements(product_id, location_id, kind, qty, lot, created_at) VALUES (?,?, 'IN', 5, 'OLD', datetime('now','localtime','-20 days'))", (self.pid, self.main))
        db.close()
        rows = self.c.get(f"/api/stock/detail?product_id={self.pid}").get_json()
        self.assertEqual([r["lot"] for r in rows], ["OLD", "NEW"])
        self.assertTrue(rows[0]["first_in"] < rows[1]["first_in"])

    def test_deactivating_with_stock_needs_confirmation(self):
        self.mv(kind="IN", qty=3)
        body = {"sku": "E1", "name": "Bolt", "active": False}
        r = self.c.put(f"/api/products/{self.pid}", json=body)
        self.assertEqual((r.status_code, r.get_json()["stock"]), (409, 3))
        self.assertEqual(self.c.put(f"/api/products/{self.pid}", json={**body, "confirm_with_stock": True}).status_code, 200)
        self.assertFalse(self.product()["active"])

    def test_change_log_and_settings(self):
        self.c.put(f"/api/products/{self.pid}", json={"sku": "E1", "name": "Bolt XL", "unit_cost": 3})
        self.c.put("/api/admin/settings", json={"blind_counts": True, "approval_value": "250"})
        self.assertEqual(self.c.put("/api/admin/settings", json={"nope": 1}).status_code, 400)
        self.assertTrue(self.c.get("/api/settings").get_json()["blind_counts"])
        log = self.c.get("/api/admin/audit").get_json()
        self.assertEqual(log[0]["entity"], "settings")
        self.assertEqual(log[0]["details"]["approval_value"], ["100", "250"])
        prod = next(e for e in log if e["entity"] == "product" and e["action"] == "update")
        self.assertEqual(prod["details"], {"name": ["Bolt", "Bolt XL"], "unit_cost": [2, 3]})
        self.assertEqual(prod["username"], "admin")
        st = self.staff()
        self.assertEqual(st.get("/api/admin/audit").status_code, 403)
        self.assertEqual(st.get("/api/admin/settings").status_code, 403)

    def test_user_changes_are_logged(self):
        self.staff()
        uid = next(u["id"] for u in self.c.get("/api/users").get_json() if u["username"] == "st1")
        self.c.put(f"/api/users/{uid}", json={"role": "viewer", "active": True, "password": "another-pass-1"})
        e = next(e for e in self.c.get("/api/admin/audit?entity=user").get_json() if e["action"] == "update")
        self.assertEqual(e["details"], {"role": ["staff", "viewer"], "password": "changed"})

    def test_prodata_bridge(self):
        self.mv(kind="IN", qty=4)
        self.mv(kind="OUT", qty=1)
        body = self.c.get("/api/prodata/pending.csv").get_data(as_text=True)
        self.assertEqual(len(body.strip().splitlines()), 3)
        last = max(m["id"] for m in self.c.get("/api/movements").get_json())
        self.assertEqual(self.c.post("/api/prodata/mark-synced", json={"up_to_id": last}).get_json()["marked"], 2)
        self.assertEqual(len(self.c.get("/api/prodata/pending.csv").get_data(as_text=True).strip().splitlines()), 1)

    def test_reports_build_and_notify_needs_a_channel(self):
        self.mv(kind="IN", qty=1)
        db = stock.connect()
        with stock.app.test_request_context():
            subject, text_, html = stock.weekly_report(db)
            self.assertIn("Vlera e stokut", text_)
            self.assertIn("<table>", html)
            stock.daily_alerts(db)
        db.close()
        self.assertEqual(self.c.post("/api/admin/notify/test", json={}).status_code, 400)
        self.assertIn("Vlera e stokut", self.c.get("/api/admin/notify/preview").get_json()["text"])


class OffsiteBackupTests(unittest.TestCase):
    def test_upload_to_s3_compatible_bucket(self):
        import http.server, threading
        got = {}

        class H(http.server.BaseHTTPRequestHandler):
            def do_PUT(self):
                got["path"], got["auth"] = self.path, self.headers["Authorization"]
                got["body"] = self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200); self.end_headers()

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        env = {"VINEX_BACKUP_S3_URL": f"http://127.0.0.1:{srv.server_port}/bucket", "VINEX_BACKUP_S3_KEY": "k", "VINEX_BACKUP_S3_SECRET": "s"}
        os.environ.update(env)
        try:
            b = stock.backup.make(stock.DB_PATH)
        finally:
            for k in env:
                del os.environ[k]
            srv.shutdown()
        self.assertTrue(b["offsite"]["ok"])
        self.assertEqual(got["path"], "/bucket/" + b["name"])
        self.assertTrue(got["auth"].startswith("AWS4-HMAC-SHA256 Credential=k/"))
        self.assertTrue(got["body"].startswith(b"\x1f\x8b"))                 # gzip
        self.assertTrue(stock.backup.offsite_status(stock.DB_PATH)["ok"])

    def test_signature_matches_aws_example(self):
        from datetime import datetime, timezone
        h = stock.backup.sigv4_headers("GET", "https://examplebucket.s3.amazonaws.com/test.txt", {"range": "bytes=0-9"},
                                       "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", "AKIAIOSFODNN7EXAMPLE",
                                       "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "us-east-1", datetime(2013, 5, 24, tzinfo=timezone.utc))
        self.assertTrue(h["authorization"].endswith("f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"))


class CostingTests(unittest.TestCase):
    """Standard cost from engineering norms, selling prices, the engineer role."""

    def setUp(self):
        db = stock.connect()
        for t in ("requests", "routing_steps", "routings", "work_centers", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history",
                  "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "production_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers", "operations", "audit"):
            db.execute(f"DELETE FROM {t}")
        db.execute("DELETE FROM users WHERE username != 'admin'")
        db.close()
        self.c = client_as("admin", ADMIN_PW)
        self.rod = self.c.post("/api/products", json={"sku": "WR-10B21", "name": "Wire rod", "unit": "kg", "unit_cost": 0.80}).get_json()["id"]
        self.bolt = self.c.post("/api/products", json={"sku": "HB-M8", "name": "Hex bolt M8x40", "unit": "pcs", "kg_per_1000": 20,
                                                       "unit_cost": 0.04, "category": "Bolts"}).get_json()["id"]
        mk = lambda name, charge, rate: self.c.post("/api/costing/operations", json={"name": name, "charge": charge, "rate": rate}).get_json()["id"]
        self.heading, self.zinc, self.pack = mk("Heading", "hour", 30), mk("Zinc plating", "kg", 0.5), mk("Packing", "per1000", 2)
        self.c.post("/api/users", json={"username": "eng1", "password": "engineer-pass-1", "role": "engineer"})
        self.eng = client_as("eng1", "engineer-pass-1")

    def norm(self, **kw):
        return {"product_id": self.bolt, "material_sku": "WR-10B21", "material_per_1000": 21, "scrap_pct": 5, "overhead_pct": 10,
                "operations": [{"operation_id": self.heading, "qty": 0.5}, {"operation_id": self.zinc}, {"operation_id": self.pack}], **kw}

    def test_calculation(self):
        r = self.eng.post("/api/costing/preview", json=self.norm()).get_json()
        # per 1,000: material 21 kg x 1.05 x 0.80 = 17.64; heading 0.5 h x 30 = 15; zinc 20 kg x 0.5 = 10; packing 2 -> 44.64; +10% = 49.104
        self.assertAlmostEqual(r["material"] * 1000, 17.64, places=6)
        self.assertAlmostEqual(r["operations"] * 1000, 27, places=6)
        self.assertAlmostEqual(r["total"] * 1000, 49.104, places=6)
        self.assertEqual(r["problems"], [])
        self.assertEqual(stock.costing.price_from_margin(0.049104, 25, "pcs"), 0.0655)
        self.assertEqual(stock.costing.margin_pct(0.0655, 0.049104), 25.0)

    def test_missing_weight_is_reported(self):
        p = self.c.post("/api/products", json={"sku": "X-NUT", "name": "Nut", "unit": "pcs"}).get_json()["id"]
        r = self.eng.post("/api/costing/preview", json=self.norm(product_id=p)).get_json()
        self.assertTrue(any("peshë" in x for x in r["problems"]))
        r = self.eng.post("/api/costing/preview", json=self.norm(product_id=p, kg_per_1000=8)).get_json()
        self.assertEqual(r["problems"], [])

    def test_engineer_proposes_admin_approves(self):
        r = self.eng.post("/api/costing/norms", json=self.norm(note="first norm"))
        self.assertEqual(r.status_code, 201)
        nid = r.get_json()["id"]
        self.assertEqual(self.eng.post(f"/api/costing/norms/{nid}/approve", json={}).status_code, 403)
        self.assertEqual(self.eng.post("/api/costing/norms", json=self.norm(approve=True)).status_code, 403)
        self.assertEqual(self.eng.post("/api/movements", json={"kind": "IN", "product_id": self.bolt, "location_id": 1, "qty": 1}).status_code, 403)
        self.assertEqual(self.eng.post("/api/costing/operations", json={"name": "x", "charge": "hour", "rate": 1}).status_code, 403)
        # a newer proposal replaces the waiting one
        nid2 = self.eng.post("/api/costing/norms", json=self.norm(scrap_pct=8)).get_json()["id"]
        pend = self.c.get("/api/costing/pending").get_json()["norms"]
        self.assertEqual([n["id"] for n in pend], [nid2])
        self.assertEqual(self.c.post(f"/api/costing/norms/{nid}/approve", json={}).status_code, 400)
        self.assertEqual(self.c.post(f"/api/costing/norms/{nid2}/approve", json={"note": "ok"}).status_code, 200)
        row = next(r for r in self.c.get("/api/costing").get_json()["products"] if r["id"] == self.bolt)
        self.assertAlmostEqual(row["standard_cost"] * 1000, (21 * 1.08 * 0.8 + 27) * 1.1, places=6)
        self.assertEqual(row["norm_id"], nid2)
        p = next(p for p in self.c.get("/api/products").get_json() if p["id"] == self.bolt)
        self.assertEqual((p["material_id"], p["material_per_1000"]), (self.rod, 21))      # feeds the raw-material forecast
        # steel gets dearer: today's cost drifts from the frozen standard
        self.c.put(f"/api/products/{self.rod}", json={"sku": "WR-10B21", "name": "Wire rod", "unit": "kg", "unit_cost": 1.2})
        row = next(r for r in self.c.get("/api/costing").get_json()["products"] if r["id"] == self.bolt)
        self.assertGreater(row["today_cost"], row["standard_cost"])
        self.assertTrue(row["drifted"])
        log = self.c.get("/api/admin/audit?entity=norm").get_json()
        self.assertEqual(log[0]["action"], "approve")
        self.assertEqual(log[0]["details"]["proposed_by"], "eng1")

    def test_reject_and_validation(self):
        nid = self.eng.post("/api/costing/norms", json=self.norm()).get_json()["id"]
        self.assertEqual(self.c.post(f"/api/costing/norms/{nid}/reject", json={"note": "check scrap"}).status_code, 200)
        d = self.c.get(f"/api/costing/product/{self.bolt}").get_json()
        self.assertIsNone(d["pending"])
        self.assertEqual(d["history"][0]["decision_note"], "check scrap")
        for bad in ({"material_sku": "NOPE"}, {"material_sku": "HB-M8"}, {"material_sku": "", "operations": []},
                    {"operations": [{"operation_id": 99999}]}, {"scrap_pct": 150}, {"material_per_1000": ""}):
            self.assertEqual(self.eng.post("/api/costing/norms", json=self.norm(**bad)).status_code, 400, bad)

    def test_prices(self):
        self.c.post("/api/costing/norms", json=self.norm(approve=True))
        r = self.eng.post("/api/costing/prices", json={"items": [{"product_id": self.bolt, "price": 0.0655, "note": "list 2027"}]})
        self.assertEqual(r.status_code, 201)
        pend = self.c.get("/api/costing/pending").get_json()["prices"]
        self.assertEqual((pend[0]["price"], pend[0]["margin_pct"]), (0.0655, 25.0))
        self.assertEqual(self.eng.post("/api/costing/prices/decide", json={"ids": [pend[0]["id"]], "action": "approve"}).status_code, 403)
        self.assertEqual(self.c.post("/api/costing/prices/decide", json={"ids": [pend[0]["id"]], "action": "approve"}).get_json()["done"], 1)
        row = next(r for r in self.c.get("/api/costing").get_json()["products"] if r["id"] == self.bolt)
        self.assertEqual((row["sell_price"], row["margin_pct"]), (0.0655, 25.0))
        csv_ = self.c.get("/api/export/pricelist.csv").get_data(as_text=True)
        self.assertIn("HB-M8", csv_)
        self.assertIn("65.5", csv_)                                             # per 1,000 pieces
        self.assertEqual(self.eng.post("/api/costing/prices", json={"items": [{"product_id": self.bolt, "price": 0}]}).status_code, 400)
        self.assertEqual(self.c.post("/api/costing/prices", json={"approve": True, "items": [{"product_id": self.bolt, "price": "0,07"}]}).status_code, 201)
        self.assertEqual(next(p for p in self.c.get("/api/products").get_json() if p["id"] == self.bolt)["sell_price"], 0.07)

    def test_old_users_table_gets_the_engineer_role(self):
        import sqlite3
        path = os.path.join(tempfile.mkdtemp(), "old.db")
        db = sqlite3.connect(path)
        db.executescript("""CREATE TABLE users(id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','staff','viewer')), active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')));
            INSERT INTO users(username, password_hash, role) VALUES ('boss', 'h', 'admin');""")
        db.commit(); db.close()
        old_path = stock.DB_PATH
        stock.DB_PATH = path
        try:
            stock.init_db()
            db = stock.connect()
            self.assertEqual(db.execute("SELECT username, role FROM users").fetchone()["username"], "boss")
            db.execute("INSERT INTO users(username, password_hash, role) VALUES ('eng', 'h', 'engineer')")
            db.close()
        finally:
            stock.DB_PATH = old_path


class ProductExportTests(unittest.TestCase):
    def setUp(self):
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history",
                  "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        db.execute("INSERT INTO locations(name) VALUES ('Main')")
        db.close()
        self.c = client_as("admin", ADMIN_PW)
        self.c.post("/api/suppliers", json={"name": "Çeliku"})
        self.c.post("/api/products", json={"sku": "RM-1", "name": "Wire rod", "unit": "kg", "unit_cost": 0.8, "category": "Raw"})
        self.c.post("/api/products", json={"sku": "HB-1", "name": "Bolt, M8 \"zinc\"", "unit": "pcs", "kg_per_1000": 19.6, "min_stock": 500,
                                           "unit_cost": 0.045, "category": "Bolts", "spec": "DIN 933", "barcode": "3830001", "prodata_code": "P-1",
                                           "material_sku": "RM-1", "material_per_1000": 21})
        sid = self.c.get("/api/suppliers").get_json()[0]["id"]
        hb = next(p for p in self.c.get("/api/products").get_json() if p["sku"] == "HB-1")
        self.c.put(f"/api/products/{hb['id']}", json={**hb, "supplier_id": sid})
        self.c.post("/api/products", json={"sku": "=OLD", "name": "Old item", "category": "Bolts"})
        old = next(p for p in self.c.get("/api/products").get_json() if p["sku"] == "=OLD")
        self.c.put(f"/api/products/{old['id']}", json={**old, "active": False})
        self.c.post("/api/movements", json={"kind": "IN", "product_id": hb["id"], "location_id": self.c.get("/api/locations").get_json()[0]["id"], "qty": 1200})

    def test_csv_round_trip(self):
        body = self.c.get("/api/export/products.csv").get_data(as_text=True)
        lines = body.lstrip("﻿").splitlines()
        self.assertEqual(lines[0], ",".join(stock.CATALOG_CSV))
        self.assertEqual(len(lines), 3)                                   # inactive left out by default
        self.assertIn("1200", body)
        before = {p["sku"]: p for p in self.c.get("/api/products").get_json()}
        db = stock.connect()
        db.execute("UPDATE products SET name='changed', unit_cost=9, material_id=NULL, supplier_id=NULL")
        db.close()
        r = self.c.post("/api/import/products", json={"csv": body})
        self.assertEqual(r.get_json(), {"created": 0, "updated": 2})
        after = {p["sku"]: p for p in self.c.get("/api/products").get_json()}
        for sku in before:
            for f in ("name", "category", "spec", "unit", "kg_per_1000", "min_stock", "unit_cost", "barcode", "prodata_code",
                      "material_id", "material_per_1000", "supplier_id"):
                self.assertEqual(after[sku][f], before[sku][f], (sku, f))

    def test_filters_and_formula_safety(self):
        all_ = self.c.get("/api/export/products.csv?all=1").get_data(as_text=True)
        self.assertIn("'=OLD", all_)                                      # inactive included, formula neutralised
        bolts = self.c.get("/api/export/products.csv?category=Bolts").get_data(as_text=True).strip().splitlines()
        self.assertEqual(len(bolts), 2)
        q = self.c.get("/api/export/products.csv?q=3830001").get_data(as_text=True).strip().splitlines()
        self.assertEqual(len(q), 2)

    def test_xlsx(self):
        import io, zipfile, xml.dom.minidom
        r = self.c.get("/api/export/products.xlsx?all=1")
        self.assertEqual(r.status_code, 200)
        self.assertIn("spreadsheetml", r.mimetype)
        z = zipfile.ZipFile(io.BytesIO(r.get_data()))
        for name in z.namelist():
            xml.dom.minidom.parseString(z.read(name))                     # every part is well-formed XML
        sheet = z.read("xl/worksheets/sheet1.xml").decode()
        self.assertIn("Bolt, M8 &quot;zinc&quot;", sheet.replace('"zinc"', "&quot;zinc&quot;"))
        self.assertIn("<v>1200.0</v>", sheet)                             # numbers stay numbers
        self.assertIn('<t xml:space="preserve">=OLD</t>', sheet)          # text, never a formula
        self.assertIn('<autoFilter ref="A1:Q4"/>', sheet)


class PerformanceTests(unittest.TestCase):
    """Running stock totals (stock_balances) and the analytics cache."""

    def setUp(self):
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history",
                  "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        db.execute("DELETE FROM stock_balances")
        db.execute("INSERT INTO locations(name) VALUES ('Main'),('Rack B')")
        db.close()
        self.c = client_as("admin", ADMIN_PW)
        self.pid = self.c.post("/api/products", json={"sku": "PF-1", "name": "Bolt", "unit_cost": 1}).get_json()["id"]
        self.a, self.b = [l["id"] for l in self.c.get("/api/locations").get_json()]

    def mv(self, **kw):
        return self.c.post("/api/movements", json={"product_id": self.pid, "location_id": self.a, **kw})

    def assert_totals_match_ledger(self):
        db = stock.connect()
        self.assertEqual(stock.check_balances(db), [])
        db.close()

    def test_totals_follow_every_kind_of_change(self):
        self.mv(kind="IN", qty=100, lot="L1"); self.mv(kind="IN", qty=50, lot="L2"); self.mv(kind="IN", qty=7)
        self.mv(kind="OUT", qty=30, lot="L1", customer="X")
        self.mv(kind="TRANSFER", qty=20, lot="L2", to_location_id=self.b)
        self.mv(kind="ADJUST", counted=40, lot="L1")
        self.assert_totals_match_ledger()
        mid = max(m["id"] for m in self.c.get("/api/movements").get_json() if m["kind"] == "TRANSFER_IN")
        self.c.post(f"/api/movements/{mid}/reverse", json={})                           # both legs reversed
        self.assert_totals_match_ledger()
        self.c.post("/api/import/opening-stock", json={"csv": "sku,location,qty,lot,date\nPF-1,Rack B,5,L9,2025-12-31\n"})
        self.assert_totals_match_ledger()
        self.assertEqual(self.c.get(f"/api/availability?product_id={self.pid}&location_id={self.a}&lot=L1").get_json()["qty"], 40)
        self.assertEqual(self.c.get("/api/stock").get_json()[0]["total"], 40 + 50 + 7 + 5)
        db = stock.connect()                                                               # a direct UPDATE of the ledger is followed too
        db.execute("UPDATE movements SET qty = qty + 1, lot = 'L7' WHERE id = (SELECT MIN(id) FROM movements)")
        db.close()
        self.assert_totals_match_ledger()
        self.assertEqual(self.c.delete(f"/api/products/{self.pid}", json={"with_history": True}).status_code, 200)
        db = stock.connect()
        self.assertEqual(db.execute("SELECT COUNT(*) FROM stock_balances").fetchone()[0], 0)
        db.close()

    def test_check_finds_and_repairs_a_difference(self):
        self.mv(kind="IN", qty=10)
        db = stock.connect()
        db.execute("UPDATE stock_balances SET qty = 999")                                  # simulate drift
        db.close()
        r = self.c.post("/api/admin/balances/check", json={}).get_json()
        self.assertEqual((r["ok"], r["differences"], r["rebuilt"]), (False, 1, True))
        self.assert_totals_match_ledger()
        self.assertTrue(self.c.post("/api/admin/balances/check", json={}).get_json()["ok"])
        self.assertTrue(self.c.post("/api/admin/balances/rebuild", json={}).get_json()["ok"])
        self.assertFalse(self.c.get("/api/admin/balances").get_json()["last"]["rebuilt"])
        db = stock.connect()
        db.execute("UPDATE settings SET value = replace(value, '\"ok\": true', '\"ok\": false') WHERE key = 'balances_check'")
        with stock.app.test_request_context():
            msg = stock.daily_alerts(db)
        db.close()
        self.assertIn("diferenca mes totaleve", msg[1])                                    # the daily alert reports it once

    def test_stale_analytics_served_then_refreshed(self):
        self.mv(kind="IN", qty=10)
        first = self.c.get("/api/insights").get_json()
        self.mv(kind="OUT", qty=4)
        old = (stock.REFRESH_IN_BACKGROUND, stock.STALE_SECONDS)
        stock.REFRESH_IN_BACKGROUND, stock.STALE_SECONDS = True, 120
        try:
            stock._worker.append(None)                    # keep the real worker from starting: refresh by hand below
            r = self.c.get("/api/insights")
            self.assertEqual(r.headers.get("X-Vinex-Stale"), "1")
            self.assertEqual(r.get_json()["items"][0]["on_hand"], first["items"][0]["on_hand"])
            for key in list(stock._queued):
                stock._compute(key)
            r = self.c.get("/api/insights")
            self.assertIsNone(r.headers.get("X-Vinex-Stale"))
            self.assertEqual(r.get_json()["items"][0]["on_hand"], 6)
            self.assertIsNone(self.c.get("/api/stock").headers.get("X-Vinex-Stale"))   # stock quantities are never stale
        finally:
            stock.REFRESH_IN_BACKGROUND, stock.STALE_SECONDS = old
            stock._worker.clear()
            stock._queued.clear()
            while not stock._refresh_q.empty():
                stock._refresh_q.get()

    def test_server_timing_and_streamed_exports(self):
        r = self.c.get("/api/stock")
        self.assertTrue(r.headers["Server-Timing"].startswith("app;dur="))
        self.mv(kind="IN", qty=3, lot="Ë-1")
        r = self.c.get("/api/export/movements.csv", headers={"Accept-Encoding": "gzip"})
        self.assertIsNone(r.headers.get("Content-Encoding"))                              # streamed, not compressed in one go
        body = r.get_data(as_text=True)
        self.assertTrue(body.startswith("﻿Data,"))
        self.assertIn("Ë-1", body)


class MovementPagingTests(unittest.TestCase):
    def test_before_id_returns_the_next_older_page(self):
        db = stock.connect()
        for x in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history",
                  "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {x}")
        db.execute("INSERT INTO locations(name) VALUES ('Main')")
        db.close()
        c = client_as("admin", ADMIN_PW)
        pid = c.post("/api/products", json={"sku": "PG-1", "name": "x"}).get_json()["id"]
        loc = c.get("/api/locations").get_json()[0]["id"]
        for i in range(7):
            c.post("/api/movements", json={"kind": "IN", "product_id": pid, "location_id": loc, "qty": i + 1})
        first = c.get("/api/movements?limit=3").get_json()
        second = c.get(f"/api/movements?limit=3&before_id={first[-1]['id']}").get_json()
        third = c.get(f"/api/movements?limit=3&before_id={second[-1]['id']}").get_json()
        ids = [m["id"] for m in first + second + third]
        self.assertEqual(ids, sorted(ids, reverse=True))
        self.assertEqual(len(set(ids)), 7)


OLD_SCHEMA = """
CREATE TABLE products(id INTEGER PRIMARY KEY AUTOINCREMENT, sku TEXT NOT NULL UNIQUE, name TEXT NOT NULL, category TEXT NOT NULL DEFAULT '',
    spec TEXT NOT NULL DEFAULT '', unit TEXT NOT NULL DEFAULT 'pcs', min_stock REAL NOT NULL DEFAULT 0, unit_cost REAL, prodata_code TEXT,
    active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE locations(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE movements(id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER NOT NULL REFERENCES products(id),
    location_id INTEGER NOT NULL REFERENCES locations(id), kind TEXT NOT NULL CHECK(kind IN ('IN','OUT','ADJUST','TRANSFER_IN','TRANSFER_OUT')),
    qty REAL NOT NULL, lot TEXT NOT NULL DEFAULT '', reference TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
    operator TEXT NOT NULL DEFAULT '', transfer_id TEXT, prodata_synced INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')));
CREATE INDEX ix_mov_product ON movements(product_id, location_id);
CREATE INDEX ix_mov_created ON movements(created_at);
CREATE TABLE users(id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE COLLATE NOCASE, password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin','staff','viewer')), active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')));
CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO products(sku, name, unit_cost) VALUES ('OLD-1', 'Old bolt', 0.05), ('OLD-2', 'Old nut', NULL);
INSERT INTO locations(name) VALUES ('Main warehouse'), ('Rack 1');
INSERT INTO movements(product_id, location_id, kind, qty, lot) VALUES (1, 1, 'IN', 100, 'A'), (1, 2, 'IN', 40, ''), (2, 1, 'IN', 9, '');
INSERT INTO movements(product_id, location_id, kind, qty, lot, note) VALUES (1, 1, 'ADJUST', -3, 'A', 'Stocktake: counted 97, system had 100');
INSERT INTO users(username, password_hash, role) VALUES ('boss', 'x', 'admin'), ('worker', 'y', 'staff');
"""


class MigrationTests(unittest.TestCase):
    def setUp(self):
        import sqlite3
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "old.db")
        db = sqlite3.connect(self.path)
        db.executescript(OLD_SCHEMA)
        db.close()
        self.saved_path, self.saved_dir = stock.DB_PATH, os.environ["VINEX_BACKUP_DIR"]
        stock.DB_PATH = self.path
        os.environ["VINEX_BACKUP_DIR"] = os.path.join(self.dir, "backups")      # this test's own backups only
        self.backups = lambda: len(stock.backup.listing(stock.DB_PATH))

    def tearDown(self):
        stock.DB_PATH = self.saved_path
        os.environ["VINEX_BACKUP_DIR"] = self.saved_dir

    def test_fresh_database_is_at_the_latest_version(self):
        stock.DB_PATH = os.path.join(self.dir, "new.db")
        stock.init_db()
        db = stock.connect()
        self.assertEqual(stock.migrations.version(db), len(stock.MIGRATIONS))
        self.assertTrue(stock.migrations.has_column(db, "products", "sell_price"))
        db.close()
        self.assertEqual(self.backups(), 0)                                   # nothing to back up on a new database

    def test_oldest_database_upgrades_with_data_kept(self):
        before = self.backups()
        stock.init_db()
        db = stock.connect()
        self.assertEqual(stock.migrations.version(db), len(stock.MIGRATIONS))
        self.assertEqual(self.backups(), before + 1)                          # backed up before upgrading
        self.assertEqual([r["sku"] for r in db.execute("SELECT sku FROM products ORDER BY id")], ["OLD-1", "OLD-2"])
        self.assertEqual(db.execute("SELECT COUNT(*) FROM movements").fetchone()[0], 4)
        for t, c in (("products", "barcode"), ("products", "supplier_id"), ("movements", "customer_id"), ("movements", "unit_cost")):
            self.assertTrue(stock.migrations.has_column(db, t, c), (t, c))
        self.assertEqual(stock.check_balances(db), [])                        # running totals built from the ledger
        self.assertEqual(db.execute("SELECT qty FROM stock_balances WHERE product_id=1 AND location_id=1 AND lot='A'").fetchone()[0], 97)
        self.assertEqual(db.execute("SELECT system_qty, counted FROM counts").fetchone()[:], (100, 97))   # old stocktake recovered
        self.assertEqual(db.execute("SELECT COUNT(*) FROM cost_history").fetchone()[0], 1)
        self.assertEqual([r["username"] for r in db.execute("SELECT username FROM users ORDER BY id")], ["boss", "worker"])
        db.execute("INSERT INTO users(username, password_hash, role) VALUES ('eng', 'h', 'engineer')")
        db.execute("INSERT INTO movements(product_id, location_id, kind, qty) VALUES (2, 2, 'IN', 5)")   # triggers work
        self.assertEqual(stock.check_balances(db), [])
        db.close()
        stock.init_db()                                                        # second start: nothing to do, no new backup
        self.assertEqual(self.backups(), before + 1)

    def test_failed_migration_rolls_back_and_stops_start_up(self):
        stock.init_db()
        latest = len(stock.MIGRATIONS)

        def boom(db):
            db.execute("CREATE TABLE half_done(x)")
            raise RuntimeError("disk on fire")
        stock.MIGRATIONS.append((latest + 1, "broken", boom, True))
        try:
            with self.assertRaises(stock.migrations.MigrationFailed) as e:
                stock.init_db()
            self.assertIn(f"migration {latest + 1} (broken) failed", str(e.exception))
        finally:
            stock.MIGRATIONS.pop()
        db = stock.connect()
        self.assertEqual(stock.migrations.version(db), latest)
        self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='half_done'").fetchone())
        db.close()

    def test_numbering_and_statement_splitting(self):
        with self.assertRaises(ValueError):
            stock.migrations.apply(stock.connect(), [(1, "a", lambda db: None, True), (3, "c", lambda db: None, True)])
        parts = stock.migrations.statements("CREATE TABLE a(x); CREATE TRIGGER t AFTER INSERT ON a BEGIN SELECT 1; SELECT 2; END; SELECT 3;")
        self.assertEqual(len(parts), 3)
        self.assertTrue(parts[1].startswith("CREATE TRIGGER") and parts[1].endswith("END;"))


class MLTests(unittest.TestCase):
    """Learned forecasts: method selection by backtesting, demand patterns, usual quantities, customer rhythm."""

    def test_each_kind_of_demand_gets_a_fitting_method(self):
        import math, random
        rnd = random.Random(3)
        smooth = [100 + rnd.gauss(0, 8) for _ in range(80)]
        interm = [rnd.choice([0, 0, 0, 300 + rnd.gauss(0, 10)]) for _ in range(80)]
        trend = [50 + 3 * i + rnd.gauss(0, 5) for i in range(80)]
        season = [100 + 80 * math.sin(2 * math.pi * i / 52) + rnd.gauss(0, 4) for i in range(104)]
        r = stock.ml.select(smooth)
        self.assertEqual((r["pattern"], r["model"]), ("smooth", "ma8"))
        self.assertGreater(r["accuracy"], 90)
        r = stock.ml.select(interm)
        self.assertEqual(r["pattern"], "intermittent")
        self.assertNotEqual(r["model"], "snaive")                          # no lucky copy of last year without a yearly pattern
        self.assertGreater(sum(r["forecast"]), 150)                        # and never "nothing will be needed"
        r = stock.ml.select(trend)
        self.assertEqual(r["model"], "holt")
        self.assertLess(r["mae"], r["baseline_mae"])
        r = stock.ml.select(season)
        self.assertEqual(r["model"], "snaive")
        self.assertLessEqual(r["range"][0], sum(r["forecast"]))
        self.assertGreaterEqual(r["range"][1], sum(r["forecast"]))
        self.assertTrue(stock.ml.select([5.0] * 10)["limited"])           # short history: plain average, flagged

    def test_patterns(self):
        self.assertEqual(stock.ml.pattern([10, 11, 9, 10, 12, 10])[0], "smooth")
        self.assertEqual(stock.ml.pattern([1, 40, 2, 60, 1, 90])[0], "erratic")
        self.assertEqual(stock.ml.pattern([0, 0, 50, 0, 0, 52, 0, 0, 49])[0], "intermittent")
        self.assertEqual(stock.ml.pattern([0, 0, 5, 0, 0, 90, 0, 0, 30])[0], "lumpy")
        self.assertEqual(stock.ml.pattern([0, 0])[0], "none")

    def _db_with_history(self):
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history",
                  "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        db.execute("DELETE FROM stock_balances")
        db.execute("INSERT INTO locations(name) VALUES ('Main')")
        db.close()
        c = client_as("admin", ADMIN_PW)
        pid = c.post("/api/products", json={"sku": "ML-1", "name": "Bolt"}).get_json()["id"]
        loc = c.get("/api/locations").get_json()[0]["id"]
        cust = None
        db = stock.connect()
        db.execute("INSERT INTO customers(name) VALUES ('Weekly Ltd')")
        cust = db.execute("SELECT id FROM customers").fetchone()[0]
        db.execute("INSERT INTO movements(product_id, location_id, kind, qty, created_at) VALUES (?,?, 'IN', 100000, datetime('now','localtime','-400 days'))", (pid, loc))
        for d in range(392, 20, -7):                                      # every week, 100 to the same customer; the last one 22 days ago
            db.execute("INSERT INTO movements(product_id, location_id, kind, qty, customer_id, created_at) VALUES (?,?, 'OUT', -100, ?, datetime('now','localtime', ?))",
                       (pid, loc, cust, f"-{d} days"))
        db.close()
        stock._cache.clear(); stock._ml_memo.clear()
        return c, pid, loc

    def test_endpoints_and_reorder_advice(self):
        c, pid, loc = self._db_with_history()
        d = c.get("/api/ml/forecasts").get_json()
        row = d["products"][0]
        self.assertFalse(row["limited"])
        self.assertTrue(200 <= row["next4"] <= 400, row)                 # 100 a week until three weeks ago, nothing since
        item = c.get("/api/insights").get_json()["items"][0]
        self.assertNotEqual(item["method"], "average")                    # advice uses the learned forecast
        c.put("/api/admin/settings", json={"ml_forecast": False})
        item = c.get("/api/insights").get_json()["items"][0]
        self.assertEqual(item["method"], "average")
        c.put("/api/admin/settings", json={"ml_forecast": True})
        detail = c.get(f"/api/ml/product/{pid}").get_json()
        self.assertEqual(len(detail["result"]["history"]), 52)

    def test_unusual_quantity_and_customer_rhythm(self):
        c, pid, loc = self._db_with_history()
        t = c.get(f"/api/ml/typical?product_id={pid}").get_json()
        self.assertEqual(t["OUT"]["median"], 100)
        self.assertGreater(t["OUT"]["warn_above"], 100)
        self.assertLess(t["OUT"]["warn_above"], 1000)                     # 1000 instead of 100 would be flagged
        self.assertIsNone(t["IN"]["warn_above"])                          # one receipt: too few to judge
        cust = c.get("/api/ml/customers").get_json()[0]
        self.assertEqual((cust["name"], cust["usual_gap"], cust["status"]), ("Weekly Ltd", 7, "late"))
        self.assertGreater(cust["days_late"], 10)

    def test_supplier_lead_time_spread_raises_safety_stock(self):
        lead = {"days": 10, "source": "actual", "sd": 4}
        stock_rows = [{"id": 1, "sku": "A", "name": "A", "category": "", "unit": "pcs", "total": 0, "on_order": 0, "min_stock": 0,
                       "unit_cost": 1, "supplier_id": 7, "material_id": None, "material_per_1000": None}]
        learned = {1: {"limited": False, "daily": 10.0, "sd_daily": 2.0, "model": "ma8"}}
        db = stock.connect()
        with_sd = stock.insights.compute(db, stock_rows, supplier_lead={7: lead}, learned=learned)["items"][0]
        without = stock.insights.compute(db, stock_rows, supplier_lead={7: {**lead, "sd": None}}, learned=learned)["items"][0]
        db.close()
        self.assertEqual(without["safety_stock"], round(1.645 * (10 * 2.0 ** 2) ** 0.5))
        self.assertEqual(with_sd["safety_stock"], round(1.645 * (10 * 2.0 ** 2 + (10 * 4) ** 2) ** 0.5))


class ProductionTests(unittest.TestCase):
    """Production orders: plan, take raw material lot by lot, book finished goods, trace finished lot <-> heats."""

    def setUp(self):
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history",
                  "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "production_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        db.execute("DELETE FROM stock_balances")
        db.execute("DELETE FROM users WHERE username != 'admin'")
        db.execute("INSERT INTO locations(name) VALUES ('Raw store'),('Finished')")
        db.close()
        self.c = client_as("admin", ADMIN_PW)
        self.raw, self.fin = [l["id"] for l in self.c.get("/api/locations").get_json()]
        self.rod = self.c.post("/api/products", json={"sku": "ROD-8", "name": "Wire rod 8 mm", "unit": "kg", "unit_cost": 0.8}).get_json()["id"]
        self.bolt = self.c.post("/api/products", json={"sku": "BOLT-8", "name": "Bolt M8x40", "unit": "pcs", "kg_per_1000": 20,
                                                       "material_sku": "ROD-8", "material_per_1000": 21}).get_json()["id"]
        for lot, qty in (("HEAT-1", 30), ("HEAT-2", 100)):
            self.c.post("/api/movements", json={"kind": "IN", "product_id": self.rod, "location_id": self.raw, "qty": qty, "lot": lot})
        self.c.post("/api/users", json={"username": "op1", "password": "operator-pw-1", "role": "staff"})
        self.op = client_as("op1", "operator-pw-1")

    def test_full_run_and_traceability(self):
        o = self.c.post("/api/production", json={"product_id": self.bolt, "qty": 5000, "note": "Order 77"}).get_json()
        detail = self.c.get(f"/api/production/{o['id']}").get_json()
        self.assertEqual((detail["status"], detail["material_planned"]), ("planned", 105))            # 5,000 / 1,000 x 21 kg
        self.assertEqual([l["lot"] for l in detail["material_lots"]], ["HEAT-1", "HEAT-2"])         # oldest heat first
        self.assertEqual(self.op.post("/api/production", json={"product_id": self.bolt, "qty": 1}).status_code, 403)   # staff do not plan
        lots = [{"location_id": self.raw, "lot": "HEAT-1", "qty": 30}, {"location_id": self.raw, "lot": "HEAT-2", "qty": 80}]
        r = self.op.post(f"/api/production/{o['id']}/start", json={"lots": lots, "client_id": "start-000001"})
        self.assertEqual(r.status_code, 201, r.get_json())
        self.op.post(f"/api/production/{o['id']}/start", json={"lots": lots, "client_id": "start-000001"})   # double tap: once
        self.assertEqual(self.c.get(f"/api/availability?product_id={self.rod}&location_id={self.raw}").get_json()["qty"], 20)
        self.assertEqual(self.op.post(f"/api/production/{o['id']}/start", json={"lots": lots}).status_code, 400)  # already started
        r = self.op.post(f"/api/production/{o['id']}/finish", json={"qty": 5000, "location_id": self.fin,
                                                                   "extra_lots": [{"location_id": self.raw, "lot": "HEAT-2", "qty": 2}]})
        self.assertEqual((r.status_code, r.get_json()["lot"]), (201, o["number"]))
        d = self.c.get(f"/api/production/{o['id']}").get_json()
        self.assertEqual((d["status"], d["produced_qty"], d["material_used"]), ("done", 5000, 112))
        self.assertEqual(d["yield_pct"], round(105 / 112 * 100, 1))                                   # 21 kg/1,000 in theory vs 112 kg used
        self.assertEqual(self.c.get("/api/stock").get_json()[0]["total"], 5000)
        t = self.c.get(f"/api/trace?lot={o['number']}").get_json()                                    # finished lot -> heats
        self.assertEqual({(x["lot"], x["qty"]) for x in t["made_from"]}, {("HEAT-1", 30), ("HEAT-2", 82)})
        t = self.c.get("/api/trace?lot=HEAT-2").get_json()                                            # heat -> finished lots
        self.assertEqual([(x["number"], x["lot"]) for x in t["used_in"]], [(o["number"], o["number"])])
        db = stock.connect()
        self.assertEqual(stock.check_balances(db), [])
        db.close()

    def test_rules(self):
        o = self.c.post("/api/production", json={"product_id": self.bolt, "qty": 1000}).get_json()
        self.assertEqual(self.op.post(f"/api/production/{o['id']}/finish", json={"qty": 1, "location_id": self.fin}).status_code, 400)
        r = self.op.post(f"/api/production/{o['id']}/start", json={"lots": [{"location_id": self.raw, "lot": "HEAT-1", "qty": 999}]})
        self.assertEqual(r.status_code, 400)                                                          # more than the heat has
        self.assertEqual(self.op.post(f"/api/production/{o['id']}/start", json={"lots": []}).status_code, 400)
        self.assertEqual(self.op.post(f"/api/production/{o['id']}/cancel", json={}).status_code, 403)
        self.assertEqual(self.c.post(f"/api/production/{o['id']}/cancel", json={}).status_code, 200)
        self.assertEqual(self.c.get("/api/production?status=open").get_json(), [])

    def test_undo_own_booking_within_two_minutes(self):
        r = self.op.post("/api/movements", json={"kind": "OUT", "product_id": self.rod, "location_id": self.raw, "qty": 10, "lot": "HEAT-2"}).get_json()
        mid = r["ids"][0]
        self.assertEqual(self.c.post(f"/api/movements/{mid}/undo", json={}).status_code, 403)       # someone else's booking
        self.assertEqual(self.op.post(f"/api/movements/{mid}/undo", json={}).status_code, 201)
        self.assertEqual(self.op.post(f"/api/movements/{mid}/undo", json={}).status_code, 400)      # already undone
        self.assertEqual(self.c.get(f"/api/availability?product_id={self.rod}&location_id={self.raw}").get_json()["qty"], 130)
        r = self.op.post("/api/movements", json={"kind": "IN", "product_id": self.rod, "location_id": self.raw, "qty": 1}).get_json()
        db = stock.connect()
        db.execute("UPDATE movements SET created_at = datetime('now','localtime','-5 minutes') WHERE id=?", (r["ids"][0],))
        db.close()
        self.assertEqual(self.op.post(f"/api/movements/{r['ids'][0]}/undo", json={}).status_code, 400)   # too late: admin Storno

    def test_today_list_per_role(self):
        self.c.post("/api/production", json={"product_id": self.bolt, "qty": 1000})
        self.c.put(f"/api/products/{self.rod}", json={"sku": "ROD-8", "name": "Wire rod 8 mm", "unit": "kg", "min_stock": 500})
        stock._cache.clear()
        admin = {i["key"]: i for i in self.c.get("/api/today").get_json()["items"]}
        self.assertEqual(admin["prod_start"]["count"], 1)
        self.assertEqual(admin["low"]["count"], 1)
        staff = {i["key"] for i in self.op.get("/api/today").get_json()["items"]}
        self.assertIn("prod_start", staff)
        self.assertNotIn("low", staff)                                                                # admin matters stay with admins
        self.c.post("/api/users", json={"username": "look9", "password": "look-pass-9", "role": "viewer"})
        self.assertEqual(client_as("look9", "look-pass-9").get("/api/today").get_json()["items"], [])


class SalesTests(unittest.TestCase):
    """Sales orders -> delivery notes (lot by lot) -> export for the accounting software -> marked invoiced."""

    def setUp(self):
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history",
                  "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "production_orders", "customers", "po_lines", "purchase_orders",
                  "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        db.execute("DELETE FROM stock_balances")
        db.execute("DELETE FROM users WHERE username != 'admin'")
        db.execute("INSERT INTO locations(name) VALUES ('Finished')")
        db.execute("DELETE FROM settings WHERE key IN ('default_vat', 'company_name', 'company_nui')")
        db.close()
        self.c = client_as("admin", ADMIN_PW)
        self.loc = self.c.get("/api/locations").get_json()[0]["id"]
        self.bolt = self.c.post("/api/products", json={"sku": "BOLT-8", "name": "Bolt M8x40", "unit": "pcs", "kg_per_1000": 20,
                                                       "prodata_code": "PD-88"}).get_json()["id"]
        self.nut = self.c.post("/api/products", json={"sku": "NUT-8", "name": "Nut M8", "unit": "pcs"}).get_json()["id"]
        for lot, qty in (("L-1", 3000), ("L-2", 5000)):
            self.c.post("/api/movements", json={"kind": "IN", "product_id": self.bolt, "location_id": self.loc, "qty": qty, "lot": lot})
        self.c.post("/api/movements", json={"kind": "IN", "product_id": self.nut, "location_id": self.loc, "qty": 10000})
        self.c.post("/api/users", json={"username": "op2", "password": "operator-pw-2", "role": "staff"})
        self.op = client_as("op2", "operator-pw-2")

    def order(self, **kw):
        body = {"customer": "Ndërtimi SH.P.K.", "customer_ref": "PO-4411", "confirm": True, "client_id": "so-create-001",
                "lines": [{"product_id": self.bolt, "qty": 6000, "unit_price": 0.05, "vat_rate": 18, "customer_part": "C-881"},
                          {"product_id": self.nut, "qty": 2000, "unit_price": 0.01}]}
        body.update(kw)
        return self.c.post("/api/sales-orders", json=body)

    def test_order_delivery_note_and_invoice_export(self):
        r = self.order()
        self.assertEqual(r.status_code, 201, r.get_json())
        so = r.get_json()
        self.assertTrue(so["number"].startswith("SO-"))
        self.assertEqual(self.order().get_json()["id"], so["id"])                                    # double tap: one order
        self.assertEqual(self.op.post("/api/sales-orders", json={"customer": "X", "lines": []}).status_code, 403)   # staff do not sell
        d = self.c.get(f"/api/sales-orders/{so['id']}").get_json()
        self.assertEqual((d["status"], d["net"], d["vat"], d["total"]), ("confirmed", 320, 57.6, 377.6))   # 300 + 20; 18% default for the nut
        bolt = d["lines"][0]
        self.assertEqual([l["lot"] for l in bolt["lots"]], ["L-1", "L-2"])                             # oldest lot first
        self.assertEqual((bolt["on_hand"], bolt["free"]), (8000, 8000))
        # a second order for the same bolt sees the first one as reserved
        other = self.order(client_id="so-create-002", lines=[{"product_id": self.bolt, "qty": 1000}]).get_json()
        self.assertEqual(self.c.get(f"/api/sales-orders/{other['id']}").get_json()["lines"][0]["free"], 2000)
        # the warehouse delivers part of it: bolts from two lots, no nuts yet
        picks = [{"line_id": bolt["id"], "location_id": self.loc, "lot": "L-1", "qty": 3000},
                 {"line_id": bolt["id"], "location_id": self.loc, "lot": "L-2", "qty": 1000}]
        r = self.op.post(f"/api/sales-orders/{so['id']}/deliver", json={"picks": picks, "vehicle": "01-123-AB", "client_id": "dlv-000001"})
        self.assertEqual(r.status_code, 201, r.get_json())
        dn = r.get_json()
        self.assertEqual((dn["status"], dn["number"][:3]), ("partial", "DN-"))
        self.op.post(f"/api/sales-orders/{so['id']}/deliver", json={"picks": picks, "client_id": "dlv-000001"})   # double tap: once
        self.assertEqual(self.c.get("/api/stock").get_json()[0]["total"], 4000)
        note = self.c.get(f"/api/deliveries/{dn['id']}").get_json()
        self.assertEqual(len(note["lines"]), 1)
        line = note["lines"][0]
        self.assertEqual((line["qty"], line["customer_part"], [(x["lot"], x["qty"]) for x in line["lots"]]), (4000, "C-881", [("L-1", 3000), ("L-2", 1000)]))
        self.assertEqual((note["net"], note["vat"], note["weight_kg"], note["customer"]), (200, 36, 80, "Ndërtimi SH.P.K."))
        # more than the lot holds is refused, and nothing is booked
        r = self.op.post(f"/api/sales-orders/{so['id']}/deliver", json={"picks": [{"line_id": bolt["id"], "location_id": self.loc, "lot": "L-1", "qty": 1}]})
        self.assertEqual(r.status_code, 400)
        # the rest
        nut = d["lines"][1]
        r = self.op.post(f"/api/sales-orders/{so['id']}/deliver", json={"picks": [
            {"line_id": bolt["id"], "location_id": self.loc, "lot": "L-2", "qty": 2000},
            {"line_id": nut["id"], "location_id": self.loc, "lot": "", "qty": 2000}]})
        self.assertEqual(r.get_json()["status"], "delivered")
        # export for the accounting software, then mark as invoiced
        pending = self.c.get("/api/deliveries?pending=1").get_json()
        self.assertEqual(len(pending), 2)
        csv_text = self.c.get("/api/export/deliveries.csv?pending=1").get_data(as_text=True)
        self.assertIn("PD-88", csv_text)
        self.assertIn("PO-4411", csv_text)
        self.assertEqual(len(csv_text.strip().splitlines()), 1 + 3)                                  # header + bolt + bolt + nut
        self.assertEqual(self.op.post("/api/deliveries/invoiced", json={"ids": [x["id"] for x in pending]}).status_code, 403)
        r = self.c.post("/api/deliveries/invoiced", json={"ids": [x["id"] for x in pending], "invoice_ref": "F-2026-100"})
        self.assertEqual(r.get_json()["marked"], 2)
        self.assertEqual(self.c.get("/api/deliveries?pending=1").get_json(), [])
        # traceability: the lot shows the customer
        t = self.c.get("/api/trace?lot=L-1").get_json()
        self.assertIn("Ndërtimi SH.P.K.", json.dumps(t, ensure_ascii=False))
        db = stock.connect()
        self.assertEqual(stock.check_balances(db), [])
        db.close()

    def test_rules_and_reversal(self):
        so = self.order(confirm=False).get_json()
        d = self.c.get(f"/api/sales-orders/{so['id']}").get_json()
        pick = [{"line_id": d["lines"][0]["id"], "location_id": self.loc, "lot": "L-1", "qty": 100}]
        self.assertEqual(self.op.post(f"/api/sales-orders/{so['id']}/deliver", json={"picks": pick}).status_code, 400)   # draft
        self.assertEqual(self.c.post(f"/api/sales-orders/{so['id']}/status", json={"status": "confirmed"}).status_code, 200)
        bad = self.c.post("/api/sales-orders", json={"customer": "A", "lines": [{"product_id": self.bolt, "qty": 1, "vat_rate": 20}]})
        self.assertEqual(bad.status_code, 400)                                                         # Kosovo: 0, 8 or 18 %
        self.assertEqual(self.c.post("/api/sales-orders", json={"customer": "", "lines": [{"product_id": self.bolt, "qty": 1}]}).status_code, 400)
        r = self.op.post(f"/api/sales-orders/{so['id']}/deliver", json={"picks": pick})
        self.assertEqual(r.get_json()["status"], "partial")
        self.assertEqual(self.c.put(f"/api/sales-orders/{so['id']}", json={"lines": [{"product_id": self.nut, "qty": 1}]}).status_code, 400)
        self.assertEqual(self.c.post(f"/api/sales-orders/{so['id']}/status", json={"status": "cancelled"}).status_code, 400)
        mid = self.c.get(f"/api/deliveries/{r.get_json()['id']}").get_json()
        out = [m for m in self.c.get("/api/movements?limit=50").get_json() if m["delivery_id"] == r.get_json()["id"]][0]
        self.assertEqual(self.c.post(f"/api/movements/{out['id']}/reverse", json={"reason": "wrong lot"}).status_code, 201)
        self.assertEqual(self.c.get(f"/api/sales-orders/{so['id']}").get_json()["status"], "confirmed")   # open again
        self.assertEqual(self.c.get("/api/deliveries?pending=1").get_json(), [])                   # a fully reversed note is not invoiced
        self.assertEqual(mid["net"], 5)
        self.assertEqual(self.c.post(f"/api/sales-orders/{so['id']}/status", json={"status": "closed"}).status_code, 400)

    def test_customer_details_and_company_settings(self):
        so = self.order().get_json()
        cid = self.c.get(f"/api/sales-orders/{so['id']}").get_json()["customer_id"]
        r = self.c.put(f"/api/customers/{cid}", json={"name": "Ndërtimi SH.P.K.", "nui": "810000001", "address": "Prishtinë"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.c.get(f"/api/sales-orders/{so['id']}").get_json()["nui"], "810000001")
        self.assertEqual(self.c.put("/api/admin/settings", json={"company_name": "Vinex Fasteners SH.P.K.", "company_nui": "811111111",
                                                                 "default_vat": 8}).status_code, 200)
        self.assertEqual(self.c.put("/api/admin/settings", json={"default_vat": 20}).status_code, 400)
        prices = self.c.get("/api/sales-prices").get_json()
        self.assertEqual(prices["default_vat"], 8)
        d = self.c.get(f"/api/sales-orders/{so['id']}").get_json()
        r = self.op.post(f"/api/sales-orders/{so['id']}/deliver", json={"picks": [{"line_id": d["lines"][1]["id"], "location_id": self.loc, "qty": 10}]})
        note = self.c.get(f"/api/deliveries/{r.get_json()['id']}").get_json()
        self.assertEqual((note["company"]["company_name"], note["nui"]), ("Vinex Fasteners SH.P.K.", "810000001"))

    def test_today_list_shows_orders_to_deliver_and_notes_to_invoice(self):
        so = self.order(due_date="2020-01-01").get_json()
        keys = {i["key"]: i["count"] for i in self.op.get("/api/today").get_json()["items"]}
        self.assertEqual(keys.get("so_late"), 1)
        d = self.c.get(f"/api/sales-orders/{so['id']}").get_json()
        self.op.post(f"/api/sales-orders/{so['id']}/deliver", json={"picks": [{"line_id": d["lines"][0]["id"], "location_id": self.loc, "lot": "L-1", "qty": 5}]})
        keys = {i["key"]: i["count"] for i in self.c.get("/api/today").get_json()["items"]}
        self.assertEqual(keys.get("to_invoice"), 1)


class QualityTests(unittest.TestCase):
    """Lot quality: inspection plans, inspections, hold / release / reject, and the inspection certificate per delivery."""

    def setUp(self):
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files",
                  "cost_history", "norm_versions", "price_proposals", "price_history", "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders",
                  "production_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        db.execute("DELETE FROM stock_balances")
        db.execute("DELETE FROM users WHERE username != 'admin'")
        db.execute("DELETE FROM settings WHERE key = 'qc_hold_new_lots'")
        db.execute("INSERT INTO locations(name) VALUES ('Raw store'),('Finished'),('Quarantine')")
        db.close()
        self.c = client_as("admin", ADMIN_PW)
        self.raw, self.fin, self.qua = [l["id"] for l in self.c.get("/api/locations").get_json()]
        self.rod = self.c.post("/api/products", json={"sku": "ROD-8", "name": "Wire rod 8 mm", "unit": "kg"}).get_json()["id"]
        self.bolt = self.c.post("/api/products", json={"sku": "BOLT-8", "name": "Bolt M8x40", "unit": "pcs", "kg_per_1000": 20,
                                                       "material_sku": "ROD-8", "material_per_1000": 21}).get_json()["id"]
        self.c.post("/api/movements", json={"kind": "IN", "product_id": self.rod, "location_id": self.raw, "qty": 500, "lot": "HEAT-1"})
        self.c.post("/api/movements", json={"kind": "IN", "product_id": self.bolt, "location_id": self.fin, "qty": 5000, "lot": "F-1"})
        self.c.post("/api/users", json={"username": "op3", "password": "operator-pw-3", "role": "staff"})
        self.c.post("/api/users", json={"username": "eng3", "password": "engineer-pw-3", "role": "engineer"})
        self.op, self.eng = client_as("op3", "operator-pw-3"), client_as("eng3", "engineer-pw-3")
        self.plan = [{"characteristic": "Diametri", "spec_min": 7.8, "spec_max": 8.0, "unit": "mm", "method": "Kaliper"},
                     {"characteristic": "Fortësia", "spec_min": 22, "spec_max": 32, "unit": "HRC"}]

    def tearDown(self):
        db = stock.connect()
        db.execute("DELETE FROM settings WHERE key = 'qc_hold_new_lots'")
        db.close()

    def out(self, client, lot, qty=10, customer=""):
        return client.post("/api/movements", json={"kind": "OUT", "product_id": self.bolt, "location_id": self.fin, "qty": qty,
                                                   "lot": lot, "customer": customer})

    def test_failed_inspection_holds_the_lot_until_released(self):
        self.assertEqual(self.op.post(f"/api/inspection-plans/{self.bolt}", json={"items": self.plan}).status_code, 403)
        r = self.eng.post(f"/api/inspection-plans/{self.bolt}", json={"items": self.plan + [{"characteristic": ""}]})
        self.assertEqual([x["characteristic"] for x in r.get_json()], ["Diametri", "Fortësia"])
        bad = self.eng.post(f"/api/inspection-plans/{self.bolt}", json={"items": [{"characteristic": "X", "spec_min": 5, "spec_max": 1}]})
        self.assertEqual(bad.status_code, 400)
        # the inspector measures: diameter too big
        body = {"product_id": self.bolt, "lot": "F-1", "stage": "final", "sample_size": 5, "client_id": "qc-0000001",
                "results": [{**self.plan[0], "value": "8,2"}, {**self.plan[1], "value": 28}]}
        r = self.op.post("/api/inspections", json=body)
        self.assertEqual(r.status_code, 201, r.get_json())
        self.assertEqual((r.get_json()["result"], r.get_json()["lot_status"]), ("fail", "hold"))
        self.assertEqual(self.op.post("/api/inspections", json=body).get_json()["id"], r.get_json()["id"])   # double tap: once
        ins = self.c.get(f"/api/inspections/{r.get_json()['id']}").get_json()
        self.assertEqual([(x["characteristic"], x["value"], x["ok"]) for x in ins["results"]], [("Diametri", 8.2, False), ("Fortësia", 28, True)])
        # a held lot does not leave: not to a customer, not even without one; moving it to quarantine is fine
        self.assertEqual(self.out(self.op, "F-1", customer="Ndërtimi").status_code, 400)
        self.assertIn("bllokuar", self.out(self.op, "F-1").get_json()["error"])
        self.assertEqual(self.c.post("/api/movements", json={"kind": "TRANSFER", "product_id": self.bolt, "location_id": self.fin, "qty": 100,
                                                             "lot": "F-1", "to_location_id": self.qua}).status_code, 201)
        keys = {i["key"]: i for i in self.op.get("/api/today").get_json()["items"]}
        self.assertEqual(keys["lots_held"]["count"], 1)
        q = self.c.get("/api/quality").get_json()
        self.assertEqual([(l["lot"], l["status"], l["on_hand"]) for l in q["lots"]], [("F-1", "hold", 5000)])
        self.assertIn("Diametri", q["lots"][0]["reason"])
        self.assertEqual(self.c.get("/api/trace?lot=F-1").get_json()["products"][0]["qc"]["status"], "hold")
        # only an engineer or admin decides
        self.assertEqual(self.op.post("/api/lots/status", json={"product_id": self.bolt, "lot": "F-1", "status": "released"}).status_code, 403)
        self.assertEqual(self.eng.post("/api/lots/status", json={"product_id": self.bolt, "lot": "F-1", "status": "rejected"}).status_code, 400)
        self.assertEqual(self.eng.post("/api/lots/status", json={"product_id": self.bolt, "lot": "F-1", "status": "released",
                                                                 "reason": "Lejim me devijim, klienti pranoi"}).status_code, 200)
        self.assertEqual(self.out(self.op, "F-1", customer="Ndërtimi").status_code, 201)
        # rejected: can be scrapped, cannot be shipped
        self.assertEqual(self.op.post("/api/lots/status", json={"product_id": self.bolt, "lot": "F-1", "status": "hold", "reason": "Ankesë"}).status_code, 200)
        self.assertEqual(self.c.post("/api/lots/status", json={"product_id": self.bolt, "lot": "F-1", "status": "rejected", "reason": "Skrap"}).status_code, 200)
        self.assertIn("refuzuar", self.out(self.op, "F-1", customer="Ndërtimi").get_json()["error"])
        self.assertEqual(self.out(self.op, "F-1", qty=4000).status_code, 201)
        self.assertEqual([l["status"] for l in self.c.get("/api/quality").get_json()["lots"]], ["rejected"])
        db = stock.connect()
        self.assertEqual(stock.check_balances(db), [])
        db.close()

    def test_new_lots_wait_for_inspection_when_the_setting_is_on(self):
        self.c.post(f"/api/inspection-plans/{self.rod}", json={"items": [{"characteristic": "Rezistenca", "spec_min": 400, "unit": "MPa"}]})
        self.assertEqual(self.c.put("/api/admin/settings", json={"qc_hold_new_lots": True}).status_code, 200)
        self.c.post("/api/movements", json={"kind": "IN", "product_id": self.rod, "location_id": self.raw, "qty": 300, "lot": "HEAT-2"})
        self.c.post("/api/movements", json={"kind": "IN", "product_id": self.bolt, "location_id": self.fin, "qty": 10, "lot": "F-2"})  # no plan
        self.assertEqual([(l["lot"], l["source"]) for l in self.c.get("/api/quality").get_json()["lots"]], [("HEAT-2", "receipt")])
        o = self.c.post("/api/production", json={"product_id": self.bolt, "qty": 1000}).get_json()
        lots = self.c.get(f"/api/production/{o['id']}").get_json()["material_lots"]
        self.assertEqual({l["lot"]: l["qc"] for l in lots}, {"HEAT-1": None, "HEAT-2": "hold"})
        r = self.op.post(f"/api/production/{o['id']}/start", json={"lots": [{"location_id": self.raw, "lot": "HEAT-2", "qty": 21}]})
        self.assertEqual(r.status_code, 400)
        # measured without a value: not counted; a visual check can be given as ok
        r = self.op.post("/api/inspections", json={"product_id": self.rod, "lot": "HEAT-2", "stage": "incoming",
                                                   "results": [{"characteristic": "Rezistenca", "spec_min": 400, "value": 455},
                                                               {"characteristic": "Pamja", "ok": True}, {"characteristic": "Gjatësia"}]})
        self.assertEqual((r.get_json()["result"], r.get_json()["lot_status"]), ("pass", "released"))
        self.assertEqual(len(self.c.get(f"/api/inspections/{r.get_json()['id']}").get_json()["results"]), 2)
        r = self.op.post(f"/api/production/{o['id']}/start", json={"lots": [{"location_id": self.raw, "lot": "HEAT-2", "qty": 21}]})
        self.assertEqual(r.status_code, 201, r.get_json())
        # nothing measured and no verdict: refused
        self.assertEqual(self.op.post("/api/inspections", json={"product_id": self.rod, "lot": "HEAT-2"}).status_code, 400)
        # a pass does not undo a hold someone decided on
        self.c.post("/api/lots/status", json={"product_id": self.rod, "lot": "HEAT-1", "status": "hold", "reason": "Certifikata mungon"})
        self.op.post("/api/inspections", json={"product_id": self.rod, "lot": "HEAT-1", "result": "pass"})
        self.assertEqual({l["lot"] for l in self.c.get("/api/quality").get_json()["lots"]}, {"HEAT-1"})

    def test_certificate_for_a_delivery(self):
        o = self.c.post("/api/production", json={"product_id": self.bolt, "qty": 1000}).get_json()
        self.op.post(f"/api/production/{o['id']}/start", json={"lots": [{"location_id": self.raw, "lot": "HEAT-1", "qty": 21}]})
        self.op.post(f"/api/production/{o['id']}/finish", json={"qty": 1000, "location_id": self.fin})
        self.c.post(f"/api/inspection-plans/{self.bolt}", json={"items": self.plan})
        self.op.post("/api/inspections", json={"product_id": self.bolt, "lot": o["number"], "stage": "final",
                                               "results": [{**self.plan[0], "value": 7.9}, {**self.plan[1], "value": 25}]})
        so = self.c.post("/api/sales-orders", json={"customer": "Ndërtimi", "confirm": True,
                                                    "lines": [{"product_id": self.bolt, "qty": 1500, "unit_price": 0.05}]}).get_json()
        line = self.c.get(f"/api/sales-orders/{so['id']}").get_json()["lines"][0]
        pick = lambda lot, q: {"line_id": line["id"], "location_id": self.fin, "lot": lot, "qty": q}
        dn = self.op.post(f"/api/sales-orders/{so['id']}/deliver", json={"picks": [pick(o["number"], 1000)]}).get_json()
        cert = self.c.get(f"/api/deliveries/{dn['id']}/certificate").get_json()
        lot = cert["lines"][0]["lots"][0]
        self.assertEqual(cert["suggested_type"], "3.1")
        self.assertEqual([(r["characteristic"], r["value"]) for r in lot["inspection"]["results"]], [("Diametri", 7.9), ("Fortësia", 25)])
        self.assertEqual([h["lot"] for h in lot["heats"]], ["HEAT-1"])
        dn2 = self.op.post(f"/api/sales-orders/{so['id']}/deliver", json={"picks": [pick("F-1", 500)]}).get_json()
        self.assertEqual(self.c.get(f"/api/deliveries/{dn2['id']}/certificate").get_json()["suggested_type"], "2.2")   # nothing measured


class SubcontractTests(unittest.TestCase):
    """Lots sent to the plater / heat treater and back: stock stays ours, weight check, product change, cost, trace, certificate."""

    def setUp(self):
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files",
                  "cost_history", "norm_versions", "price_proposals", "price_history", "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints",
                  "deliveries", "so_lines", "sales_orders", "production_orders", "customers", "po_lines", "purchase_orders", "products",
                  "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        db.execute("DELETE FROM stock_balances")
        db.execute("DELETE FROM users WHERE username != 'admin'")
        db.execute("DELETE FROM settings WHERE key = 'sc_weight_tol_pct'")
        db.execute("INSERT INTO locations(name) VALUES ('Raw store'),('Finished')")
        db.close()
        self.c = client_as("admin", ADMIN_PW)
        self.raw, self.fin = [l["id"] for l in self.c.get("/api/locations").get_json()]
        self.plater = self.c.post("/api/suppliers", json={"name": "Galvanika Ferizaj"}).get_json()["id"]
        self.rod = self.c.post("/api/products", json={"sku": "ROD-8", "name": "Wire rod 8 mm", "unit": "kg", "unit_cost": 0.8}).get_json()["id"]
        self.black = self.c.post("/api/products", json={"sku": "BOLT-8-BK", "name": "Bolt M8x40 black", "unit": "pcs", "kg_per_1000": 20,
                                                        "unit_cost": 0.03, "material_sku": "ROD-8", "material_per_1000": 21}).get_json()["id"]
        self.zinc = self.c.post("/api/products", json={"sku": "BOLT-8-ZN", "name": "Bolt M8x40 zinc", "unit": "pcs", "kg_per_1000": 20.2}).get_json()["id"]
        self.c.post("/api/movements", json={"kind": "IN", "product_id": self.rod, "location_id": self.raw, "qty": 500, "lot": "HEAT-7"})
        o = self.c.post("/api/production", json={"product_id": self.black, "qty": 10000}).get_json()
        self.c.post(f"/api/production/{o['id']}/start", json={"lots": [{"location_id": self.raw, "lot": "HEAT-7", "qty": 210}]})
        self.c.post(f"/api/production/{o['id']}/finish", json={"qty": 10000, "location_id": self.fin, "lot": "F-500"})
        self.c.post("/api/users", json={"username": "op4", "password": "operator-pw-4", "role": "staff"})
        self.op = client_as("op4", "operator-pw-4")

    def send(self, **kw):
        body = {"supplier_id": self.plater, "process": "Zinkim i bardhë", "price_per_kg": 0.5, "expected_date": "2020-01-01",
                "client_id": "sc-send-0001",
                "lines": [{"product_id": self.black, "out_product_id": self.zinc, "location_id": self.fin, "lot": "F-500", "qty": 10000}]}
        body.update(kw)
        return self.op.post("/api/subcontracts", json=body)

    def test_send_and_receive_as_the_plated_product(self):
        r = self.send()
        self.assertEqual(r.status_code, 201, r.get_json())
        sc = r.get_json()
        self.assertEqual(self.send().get_json()["id"], sc["id"])                                  # double tap: once
        d = self.c.get(f"/api/subcontracts/{sc['id']}").get_json()
        self.assertEqual((d["status"], d["kg_sent"], d["late"], d["lines"][0]["remaining"]), ("sent", 200, True, 10000))   # weight from kg/1000
        # still ours, now at the plater
        stock_rows = {s["sku"]: s for s in self.c.get("/api/stock").get_json()}
        self.assertEqual(stock_rows["BOLT-8-BK"]["total"], 10000)
        self.assertIn("Galvanika", d["location"])
        keys = {i["key"]: i["count"] for i in self.op.get("/api/today").get_json()["items"]}
        self.assertEqual(keys.get("sc_late"), 1)
        line = d["lines"][0]
        black_cost = [p for p in self.c.get("/api/products?all=1").get_json() if p["id"] == self.black][0]["unit_cost"]   # from production
        # part comes back: weight 7 % heavier than expected -> warning; booked as the zinc product, same lot
        r = self.op.post(f"/api/subcontracts/{sc['id']}/receive", json={"returns": [{"line_id": line["id"], "qty": 6000, "kg": 128.4,
                                                                                    "location_id": self.fin}], "client_id": "sc-recv-0001"})
        self.assertEqual(r.status_code, 201, r.get_json())
        self.assertEqual(r.get_json()["status"], "partial")
        self.assertEqual(len(r.get_json()["warnings"]), 1)
        self.assertIn("+7", r.get_json()["warnings"][0])
        stock_rows = {s["sku"]: s for s in self.c.get("/api/stock").get_json()}
        self.assertEqual((stock_rows["BOLT-8-BK"]["total"], stock_rows["BOLT-8-ZN"]["total"]), (4000, 6000))
        zinc = [p for p in self.c.get("/api/products?all=1").get_json() if p["id"] == self.zinc][0]
        self.assertAlmostEqual(zinc["unit_cost"], black_cost + 0.5 * 128.4 / 6000, places=5)               # sent cost + processing per piece
        self.assertEqual(self.op.post(f"/api/subcontracts/{sc['id']}/receive", json={"returns": [{"line_id": line["id"], "qty": 5000,
                                                                                                  "location_id": self.fin}]}).status_code, 400)  # only 4,000 left
        # the movements of a subcontract are not reversed one by one
        mid = [m for m in self.c.get("/api/movements?limit=50").get_json() if m["kind"] == "IN" and m["product_id"] == self.zinc][0]["id"]
        self.assertEqual(self.c.post(f"/api/movements/{mid}/reverse", json={"reason": "x"}).status_code, 400)
        # 50 pieces lost at the plater
        self.op.post(f"/api/subcontracts/{sc['id']}/receive", json={"returns": [{"line_id": line["id"], "qty": 3950, "kg": 80, "location_id": self.fin}]})
        self.assertEqual(self.op.post(f"/api/subcontracts/{sc['id']}/close", json={"action": "close", "reason": "x"}).status_code, 403)
        self.assertEqual(self.c.post(f"/api/subcontracts/{sc['id']}/close", json={"action": "cancel"}).status_code, 400)
        self.assertEqual(self.c.post(f"/api/subcontracts/{sc['id']}/close", json={"action": "close", "reason": "Skrap te kooperanti"}).get_json()["status"], "closed")
        stock_rows = {s["sku"]: s for s in self.c.get("/api/stock").get_json()}
        self.assertEqual((stock_rows.get("BOLT-8-BK", {}).get("total", 0), stock_rows["BOLT-8-ZN"]["total"]), (0, 9950))
        # trace: the zinc lot shows the plater, and its certificate reaches the steel heat
        t = self.c.get("/api/trace?lot=F-500").get_json()
        self.assertEqual([(x["number"], x["supplier"], x["out_sku"]) for x in t["processes"]], [(sc["number"], "Galvanika Ferizaj", "BOLT-8-ZN")])
        so = self.c.post("/api/sales-orders", json={"customer": "Ndërtimi", "confirm": True, "lines": [{"product_id": self.zinc, "qty": 1000}]}).get_json()
        sl = self.c.get(f"/api/sales-orders/{so['id']}").get_json()["lines"][0]
        dn = self.op.post(f"/api/sales-orders/{so['id']}/deliver", json={"picks": [{"line_id": sl["id"], "location_id": self.fin, "lot": "F-500", "qty": 1000}]}).get_json()
        cert = self.c.get(f"/api/deliveries/{dn['id']}/certificate").get_json()
        lot = cert["lines"][0]["lots"][0]
        self.assertEqual(([h["lot"] for h in lot["heats"]], [p["process"] for p in lot["processes"]]), (["HEAT-7"], ["Zinkim i bardhë"]))
        db = stock.connect()
        self.assertEqual(stock.check_balances(db), [])
        db.close()

    def test_rules_same_product_and_cancel(self):
        self.assertEqual(self.send(process="").status_code, 400)
        self.assertEqual(self.send(lines=[{"product_id": self.black, "location_id": self.fin, "lot": "F-500", "qty": 20000}]).status_code, 400)
        self.assertEqual(self.send(lines=[{"product_id": self.zinc, "location_id": self.fin, "qty": 1}]).status_code, 400)   # nothing on hand
        self.c.post("/api/lots/status", json={"product_id": self.black, "lot": "F-500", "status": "hold", "reason": "Kontroll"})
        self.assertIn("bllokuar", self.send(client_id="sc-send-0002").get_json()["error"])
        self.c.post("/api/lots/status", json={"product_id": self.black, "lot": "F-500", "status": "released"})
        # heat treatment of the raw rod: same product comes back, by weight; cost goes up by the processing
        sc = self.send(client_id="sc-send-0003", process="Kalitje", price_per_kg=0.2,
                       lines=[{"product_id": self.rod, "location_id": self.raw, "lot": "HEAT-7", "qty": 100}]).get_json()
        line = self.c.get(f"/api/subcontracts/{sc['id']}").get_json()["lines"][0]
        self.assertEqual(line["kg"], 100)
        before = [p for p in self.c.get("/api/products?all=1").get_json() if p["id"] == self.rod][0]["unit_cost"]
        r = self.op.post(f"/api/subcontracts/{sc['id']}/receive", json={"returns": [{"line_id": line["id"], "qty": 100, "kg": 100, "location_id": self.raw}]})
        self.assertEqual((r.get_json()["status"], r.get_json()["warnings"]), ("received", []))
        after = [p for p in self.c.get("/api/products?all=1").get_json() if p["id"] == self.rod][0]["unit_cost"]
        self.assertAlmostEqual(after, before + 0.2 * 100 / 290, places=5)                             # 290 kg on hand carry the 20 €
        self.assertEqual(self.c.get(f"/api/availability?product_id={self.rod}&location_id={self.raw}").get_json()["qty"], 290)
        # sent by mistake: cancel moves it back
        sc2 = self.send(client_id="sc-send-0004").get_json()
        self.assertEqual(self.c.post(f"/api/subcontracts/{sc2['id']}/close", json={"action": "cancel"}).get_json()["status"], "cancelled")
        self.assertEqual(self.c.get(f"/api/availability?product_id={self.black}&location_id={self.fin}").get_json()["qty"], 10000)
        self.assertEqual([x["status"] for x in self.c.get("/api/subcontracts?status=open").get_json()], [])
        db = stock.connect()
        self.assertEqual(stock.check_balances(db), [])
        db.close()


class ComplaintTests(unittest.TestCase):
    """Customer complaints (8D) linked to lots: scope through heats, hold, returned goods, closing rules, supplier ratings."""

    def setUp(self):
        db = stock.connect()
        for t in ("requests", "lot_status", "inspection_results", "inspections", "inspection_plans", "counts", "pending_counts", "lot_files",
                  "cost_history", "norm_versions", "price_proposals", "price_history", "movements", "sc_returns", "sc_lines", "subcontract_orders",
                  "complaints", "deliveries", "so_lines", "sales_orders", "production_orders", "customers", "po_lines", "purchase_orders",
                  "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        db.execute("DELETE FROM stock_balances")
        db.execute("DELETE FROM users WHERE username != 'admin'")
        db.execute("INSERT INTO locations(name) VALUES ('Raw store'),('Finished'),('Quarantine')")
        db.close()
        self.c = client_as("admin", ADMIN_PW)
        self.raw, self.fin, self.qua = [l["id"] for l in self.c.get("/api/locations").get_json()]
        self.mill = self.c.post("/api/suppliers", json={"name": "Steel Mill"}).get_json()["id"]
        self.rod = self.c.post("/api/products", json={"sku": "ROD-8", "name": "Wire rod 8 mm", "unit": "kg"}).get_json()["id"]
        self.bolt = self.c.post("/api/products", json={"sku": "BOLT-8", "name": "Bolt M8x40", "unit": "pcs", "kg_per_1000": 20,
                                                       "material_sku": "ROD-8", "material_per_1000": 21}).get_json()["id"]
        po = self.c.post("/api/purchase-orders", json={"supplier_id": self.mill, "send": True, "expected_date": "2099-01-01",
                                                       "lines": [{"product_id": self.rod, "qty": 500, "unit_cost": 0.8}]}).get_json()["id"]
        line = self.c.get(f"/api/purchase-orders/{po}").get_json()["lines"][0]["id"]
        self.c.post(f"/api/purchase-orders/{po}/receive", json={"location_id": self.raw, "lines": [{"line_id": line, "qty": 500, "lot": "HEAT-9"}]})
        self.lots = []
        for _ in range(2):                     # two finished lots from the same heat
            o = self.c.post("/api/production", json={"product_id": self.bolt, "qty": 5000}).get_json()
            self.c.post(f"/api/production/{o['id']}/start", json={"lots": [{"location_id": self.raw, "lot": "HEAT-9", "qty": 105}]})
            self.c.post(f"/api/production/{o['id']}/finish", json={"qty": 5000, "location_id": self.fin})
            self.lots.append(o["number"])
        for cust, lot in (("Ndërtimi", self.lots[0]), ("Auto Pjesë", self.lots[0]), ("Ndërtimi", self.lots[1])):
            self.c.post("/api/movements", json={"kind": "OUT", "product_id": self.bolt, "location_id": self.fin, "qty": 1000, "lot": lot, "customer": cust})
        self.c.post("/api/users", json={"username": "eng5", "password": "engineer-pw-5", "role": "engineer"})
        self.c.post("/api/users", json={"username": "op5", "password": "operator-pw-5", "role": "staff"})
        self.eng, self.op = client_as("eng5", "engineer-pw-5"), client_as("op5", "operator-pw-5")

    def test_complaint_scope_hold_return_and_8d(self):
        body = {"customer": "Ndërtimi", "product_id": self.bolt, "lot": self.lots[0], "qty": 200, "defect": "Filetë e dëmtuar",
                "severity": "critical", "hold_lot": True, "customer_ref": "NCR-55", "client_id": "cmp-create-01"}
        self.assertEqual(self.op.post("/api/complaints", json=body).status_code, 403)
        r = self.eng.post("/api/complaints", json=body)
        self.assertEqual(r.status_code, 201, r.get_json())
        k = r.get_json()
        self.assertTrue(k["lot_held"])
        self.assertEqual(self.eng.post("/api/complaints", json=body).get_json()["id"], k["id"])   # double tap: once
        d = self.c.get(f"/api/complaints/{k['id']}").get_json()
        sc = d["scope"]
        self.assertEqual({c["name"]: c["qty"] for c in sc["customers"]}, {"Ndërtimi": 1000, "Auto Pjesë": 1000})
        self.assertEqual([h["lot"] for h in sc["heats"]], ["HEAT-9"])
        self.assertEqual([s_["name"] for s_ in sc["suppliers"]], ["Steel Mill"])
        self.assertEqual([x["lot"] for x in sc["sibling_lots"]], [self.lots[1]])               # the other lot from the same heat
        self.assertEqual((d["lot_status"], d["late"], d["due_date"] > d["created_at"][:10]), ("hold", False, True))
        # the held lot cannot ship
        self.assertEqual(self.op.post("/api/movements", json={"kind": "OUT", "product_id": self.bolt, "location_id": self.fin, "qty": 1,
                                                              "lot": self.lots[0], "customer": "X"}).status_code, 400)
        # goods come back from the customer
        r = self.op.post(f"/api/complaints/{k['id']}/return", json={"qty": 200, "location_id": self.qua, "client_id": "cmp-ret-0001"})
        self.assertEqual(r.get_json()["returned"], 200)
        self.op.post(f"/api/complaints/{k['id']}/return", json={"qty": 200, "location_id": self.qua, "client_id": "cmp-ret-0001"})
        self.assertEqual(self.c.get(f"/api/complaints/{k['id']}").get_json()["returned"], 200)
        # 8D: cannot close without root cause and action
        self.assertEqual(self.eng.post(f"/api/complaints/{k['id']}/status", json={"status": "closed"}).status_code, 400)
        r = self.eng.post(f"/api/complaints/{k['id']}/update", json={"d3_containment": "Loti u bllokua, 200 copë u kthyen",
                                                                       "d4_root_cause": "Rrota e filetimit e konsumuar", "d5_action": "Rrota u ndërrua"})
        self.assertEqual(r.get_json()["steps_done"], 3)
        self.assertEqual(self.eng.post(f"/api/complaints/{k['id']}/status", json={"status": "closed"}).get_json()["status"], "closed")
        self.assertEqual(self.eng.post(f"/api/complaints/{k['id']}/update", json={"d6_verification": "x"}).status_code, 400)   # closed
        self.assertEqual(self.c.get("/api/complaints?status=open").get_json(), [])
        # trace shows it, ratings count it against the mill
        self.assertEqual([x["number"] for x in self.c.get(f"/api/trace?lot={self.lots[0]}").get_json()["complaints"]], [k["number"]])
        rating = self.c.get("/api/supplier-ratings").get_json()["suppliers"][0]
        self.assertEqual((rating["name"], rating["orders"], rating["on_time_pct"], rating["complaints"]), ("Steel Mill", 1, 100, [k["number"]]))
        self.assertEqual((rating["score"], rating["grade"]), (90, "A"))
        db = stock.connect()
        self.assertEqual(stock.check_balances(db), [])
        db.close()

    def test_rules_reject_today_and_incoming_inspections(self):
        self.assertEqual(self.eng.post("/api/complaints", json={"customer": "", "product_id": self.bolt, "defect": "x"}).status_code, 400)
        self.assertEqual(self.eng.post("/api/complaints", json={"customer": "A", "product_id": self.bolt, "defect": ""}).status_code, 400)
        k = self.eng.post("/api/complaints", json={"customer": "Auto Pjesë", "product_id": self.bolt, "lot": self.lots[1], "defect": "Ngjyrë",
                                                   "due_date": "2020-01-01", "severity": "minor"}).get_json()
        self.assertFalse(k["lot_held"])
        keys = {i["key"]: i["count"] for i in self.eng.get("/api/today").get_json()["items"]}
        self.assertEqual(keys.get("cmp_late"), 1)
        self.assertEqual(self.eng.post(f"/api/complaints/{k['id']}/status", json={"status": "rejected"}).status_code, 400)   # needs D8
        self.eng.post(f"/api/complaints/{k['id']}/update", json={"d8_closure": "Brenda specifikimit të porosisë"})
        self.assertEqual(self.eng.post(f"/api/complaints/{k['id']}/status", json={"status": "rejected"}).get_json()["status"], "rejected")
        self.assertEqual(self.eng.post(f"/api/complaints/{k['id']}/status", json={"status": "open"}).get_json()["status"], "open")
        # incoming inspections and late deliveries drive the rating; rejected complaints do not count
        self.c.post(f"/api/complaints/{k['id']}/update", json={})
        self.eng.post(f"/api/complaints/{k['id']}/status", json={"status": "rejected"})
        self.op.post("/api/inspections", json={"product_id": self.rod, "lot": "HEAT-9", "stage": "incoming", "result": "fail"})
        self.op.post("/api/inspections", json={"product_id": self.rod, "lot": "HEAT-9", "stage": "incoming", "result": "pass"})
        r = self.c.get("/api/supplier-ratings").get_json()["suppliers"][0]
        self.assertEqual((r["inspections"], r["pass_pct"], r["complaints"], r["score"], r["grade"]), (2, 50, [], 75, "B"))


class ScriptTests(unittest.TestCase):
    def test_movements_can_be_booked_outside_a_request(self):
        """seed_demo and other scripts book movements without a web request (regression: undo ids needed one)."""
        db = stock.connect()
        pid = db.execute("INSERT INTO products(sku, name) VALUES ('SCRIPT-1', 'x')").lastrowid
        loc = db.execute("SELECT id FROM locations LIMIT 1").fetchone()[0] or db.execute("INSERT INTO locations(name) VALUES ('S')").lastrowid
        self.assertTrue(stock.insert_movement(db, pid, loc, "IN", 1, "", "", "", "script"))
        db.execute("DELETE FROM movements WHERE product_id=?", (pid,)); db.execute("DELETE FROM stock_balances WHERE product_id=?", (pid,))
        db.execute("DELETE FROM products WHERE id=?", (pid,))
        db.close()


class RoutingTests(unittest.TestCase):
    """Routings: steps with machine times, cost per operation, norm operations from the routing, machine load by week."""

    def setUp(self):
        db = stock.connect()
        for t in ("requests", "routing_steps", "routings", "work_centers", "lot_status", "inspection_results", "inspections", "inspection_plans",
                  "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history", "movements",
                  "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders", "production_orders",
                  "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers", "operations"):
            db.execute(f"DELETE FROM {t}")
        db.execute("DELETE FROM stock_balances")
        db.execute("DELETE FROM users WHERE username != 'admin'")
        db.close()
        self.c = client_as("admin", ADMIN_PW)
        self.bolt = self.c.post("/api/products", json={"sku": "HB-M8", "name": "Hex bolt M8x40", "unit": "pcs", "kg_per_1000": 20}).get_json()["id"]
        self.nut = self.c.post("/api/products", json={"sku": "NUT-M8", "name": "Nut M8", "unit": "pcs"}).get_json()["id"]
        op = lambda name, charge, rate: self.c.post("/api/costing/operations", json={"name": name, "charge": charge, "rate": rate}).get_json()["id"]
        self.heading, self.rolling, self.zinc = op("Heading", "hour", 30), op("Thread rolling", "hour", 25), op("Zinc plating", "kg", 0.5)
        wc = lambda name, h: self.c.post("/api/work-centers", json={"name": name, "hours_per_week": h}).get_json()["id"]
        self.press, self.roller = wc("Press 1", 40), wc("Roller 2", 20)
        self.c.post("/api/users", json={"username": "eng7", "password": "engineer-pw-7", "role": "engineer"})
        self.c.post("/api/users", json={"username": "op7", "password": "operator-pw-7", "role": "staff"})
        self.eng, self.op = client_as("eng7", "engineer-pw-7"), client_as("op7", "operator-pw-7")

    def tearDown(self):
        db = stock.connect()
        for t in ("routing_steps", "routings", "work_centers"):
            db.execute(f"DELETE FROM {t}")
        db.close()

    def routing(self):
        return {"batch_qty": 10000, "steps": [
            {"operation_id": self.heading, "work_center_id": self.press, "setup_min": 60, "per_hour": 2000},
            {"operation_id": self.rolling, "work_center_id": self.roller, "setup_min": 30, "per_hour": 4000},
            {"operation_id": self.zinc, "note": "Kooperant"}]}

    def test_routing_cost_per_operation_and_norm(self):
        self.assertEqual(self.op.post(f"/api/routings/{self.bolt}", json=self.routing()).status_code, 403)
        bad = self.routing()
        bad["steps"][0]["per_hour"] = ""
        r = self.eng.post(f"/api/routings/{self.bolt}", json=bad)
        self.assertEqual(r.status_code, 400)
        self.assertIn("në orë", r.get_json()["error"])
        r = self.eng.post(f"/api/routings/{self.bolt}", json=self.routing())
        self.assertEqual(r.status_code, 200, r.get_json())
        d = r.get_json()
        # hours per 1,000 with setup spread over 10,000: heading 0.5 + 0.1, rolling 0.25 + 0.05
        self.assertEqual([s["norm_qty"] for s in d["steps"]], [0.6, 0.3, 1.0])
        self.assertEqual([round(s["cost"] * 1000, 4) for s in d["steps"]], [18.0, 7.5, 10.0])
        self.assertAlmostEqual(d["operations_cost"] * 1000, 35.5, places=6)
        self.assertEqual(d["hours_per_1000"], 0.75)
        self.assertIsNone(d["norm_operations_cost"])
        # the routing's operations go into a norm and give the same operations cost
        n = self.eng.post("/api/costing/norms", json={"product_id": self.bolt, "operations": d["norm_operations"]}).get_json()
        self.c.post(f"/api/costing/norms/{n['id']}/approve", json={})
        d = self.c.get(f"/api/routings/{self.bolt}").get_json()
        self.assertAlmostEqual(d["norm_operations_cost"], d["operations_cost"], places=8)
        lst = self.c.get("/api/routings").get_json()
        self.assertEqual([(x["sku"], x["steps"], x["work_centers"]) for x in lst], [("HB-M8", 3, ["Press 1", "Roller 2"])])
        self.assertEqual(self.c.get("/api/work-centers").get_json()[0]["products"], 1)
        # no steps removes the routing
        self.eng.post(f"/api/routings/{self.bolt}", json={"steps": []})
        self.assertEqual(self.c.get("/api/routings").get_json(), [])

    def test_capacity_by_week_and_due_dates(self):
        self.eng.post(f"/api/routings/{self.bolt}", json=self.routing())
        today = date.today()
        mk = lambda pid, qty, due=None: self.c.post("/api/production", json={"product_id": pid, "qty": qty, "due_date": due}).get_json()["id"]
        a = mk(self.bolt, 60000)                                            # no date: this week
        b = mk(self.bolt, 20000, today.isoformat())                         # this week
        mk(self.bolt, 10000, (today + timedelta(days=21)).isoformat())      # in three weeks
        mk(self.nut, 5000)                                                  # no routing
        self.assertEqual(self.c.post("/api/production", json={"product_id": self.bolt, "qty": 1, "due_date": "31.12"}).status_code, 400)
        cap = self.c.get("/api/capacity?weeks=4").get_json()
        press = next(w for w in cap["work_centers"] if w["name"] == "Press 1")
        roller = next(w for w in cap["work_centers"] if w["name"] == "Roller 2")
        self.assertEqual([c["hours"] for c in press["weeks"]], [42.0, 0, 0, 6.0])     # (1 + 30) + (1 + 10); 1 + 5
        self.assertEqual([c["over"] for c in press["weeks"]], [True, False, False, False])
        self.assertEqual(roller["weeks"][0]["hours"], 21.0)                            # (0.5 + 15) + (0.5 + 5)
        self.assertEqual(press["weeks"][0]["pct"], 105)
        self.assertEqual([u["sku"] for u in cap["unrouted"]], ["NUT-M8"])
        today_items = {i["key"]: i["count"] for i in self.c.get("/api/today").get_json()["items"]}
        self.assertEqual(today_items.get("cap_over"), 2)
        self.assertEqual(today_items.get("no_routing"), 1)
        # moving an order to next week levels the load; engineers cannot move orders
        self.assertEqual(self.eng.post(f"/api/production/{b}/due", json={"due_date": (today + timedelta(days=7)).isoformat()}).status_code, 403)
        self.c.post(f"/api/production/{b}/due", json={"due_date": (today + timedelta(days=7)).isoformat()})
        press = next(w for w in self.c.get("/api/capacity?weeks=4").get_json()["work_centers"] if w["name"] == "Press 1")
        self.assertEqual([c["hours"] for c in press["weeks"]][:2], [31.0, 11.0])
        self.assertNotIn("cap_over", {i["key"] for i in self.c.get("/api/today").get_json()["items"]})
        o = self.c.get(f"/api/production/{a}").get_json()
        self.assertEqual([(s["operation"], s["hours"]) for s in o["routing"]], [("Heading", 31.0), ("Thread rolling", 15.5), ("Zinc plating", 0)])


class PackTests(unittest.TestCase):
    """Pack sizes with their own barcodes: saved with the product, found by the scanner, kept ids, conflicts refused."""

    def setUp(self):
        db = stock.connect()
        for t in ("requests", "pack_sizes", "routing_steps", "routings", "work_centers", "lot_status", "inspection_results", "inspections",
                  "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history",
                  "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders",
                  "production_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        db.execute("DELETE FROM stock_balances")
        db.close()
        self.c = client_as("admin", ADMIN_PW)
        self.bolt = self.c.post("/api/products", json={"sku": "HB-M8", "name": "Hex bolt M8", "unit": "pcs", "barcode": "3800001000017",
                                                       "packs": [{"name": "Kuti", "qty": 500, "barcode": "13800001000014"},
                                                                 {"name": "Paletë", "qty": 40000, "barcode": "23800001000011"}]}).get_json()["id"]

    def tearDown(self):
        db = stock.connect()
        db.execute("DELETE FROM pack_sizes")
        db.close()

    def product(self):
        return next(p for p in self.c.get("/api/products?all=1").get_json() if p["id"] == self.bolt)

    def test_scan_pack_and_edit(self):
        packs = self.product()["packs"]
        self.assertEqual([(k["name"], k["qty"]) for k in packs], [("Kuti", 500), ("Paletë", 40000)])
        r = self.c.get("/api/lookup?code=13800001000014").get_json()
        self.assertEqual((r["sku"], r["pack"]["name"], r["pack"]["qty"]), ("HB-M8", "Kuti", 500))
        self.assertNotIn("pack", self.c.get("/api/lookup?code=3800001000017").get_json())       # the piece barcode
        box = packs[0]["id"]
        r = self.c.get(f"/api/lookup?code=VXK{box}-H123").get_json()                            # a printed box label with its lot
        self.assertEqual((r["pack"]["qty"], r["lot"]), (500, "H123"))
        # edit: the box keeps its id (labels keep working), the pallet goes, a bag comes; barcodes swap in one save
        body = {"sku": "HB-M8", "name": "Hex bolt M8", "unit": "pcs", "barcode": "3800001000017",
                "packs": [{"id": box, "name": "Kuti", "qty": 250, "barcode": "33800001000018"}, {"name": "Qese", "qty": 100, "barcode": "13800001000014"}]}
        self.assertEqual(self.c.put(f"/api/products/{self.bolt}", json=body).status_code, 200)
        packs = self.product()["packs"]
        self.assertEqual([(k["name"], k["qty"], k["barcode"]) for k in packs], [("Kuti", 250, "33800001000018"), ("Qese", 100, "13800001000014")])
        self.assertEqual(packs[0]["id"], box)
        self.assertEqual(self.c.get("/api/lookup?code=13800001000014").get_json()["pack"]["name"], "Qese")
        self.assertEqual(self.c.get("/api/lookup?code=23800001000011").status_code, 404)
        # saving the product without the field leaves the packs alone
        self.c.put(f"/api/products/{self.bolt}", json={"sku": "HB-M8", "name": "Hex bolt M8", "unit": "pcs", "barcode": "3800001000017"})
        self.assertEqual(len(self.product()["packs"]), 2)

    def test_conflicts_and_whole_pieces(self):
        base = {"sku": "HB-M8", "name": "Hex bolt M8", "unit": "pcs", "barcode": "3800001000017"}
        for packs, msg in (([{"name": "Kuti", "qty": 12.5}], "numra të plotë"),
                           ([{"name": "Kuti", "qty": 0}], "së paku"),
                           ([{"name": "Kuti", "qty": 500, "barcode": "3800001000017"}], "barkodi i një artikulli"),
                           ([{"name": "A", "qty": 1, "barcode": "X1"}, {"name": "B", "qty": 2, "barcode": "X1"}], "dy herë")):
            r = self.c.put(f"/api/products/{self.bolt}", json={**base, "packs": packs})
            self.assertIn(r.status_code, (400, 409))
            self.assertIn(msg, r.get_json()["error"])
        self.assertEqual(len(self.product()["packs"]), 2)                          # nothing half-saved
        r = self.c.post("/api/products", json={"sku": "NUT-M8", "name": "Nut", "unit": "pcs", "packs": [{"name": "Kuti", "qty": 1000, "barcode": "13800001000014"}]})
        self.assertEqual(r.status_code, 409)
        self.assertIn("HB-M8", r.get_json()["error"])
        r = self.c.post("/api/products", json={"sku": "NUT-M8", "name": "Nut", "unit": "pcs", "barcode": "23800001000011"})
        self.assertEqual(r.status_code, 409)
        # deleting the product removes its packs
        self.assertEqual(self.c.delete(f"/api/products/{self.bolt}", json={}).status_code, 200)
        self.assertEqual(self.c.get("/api/lookup?code=13800001000014").status_code, 404)


class CountReasonTests(unittest.TestCase):
    """Why a count differed (damage, wrong item, not booked...), and stock reserved by open customer orders."""

    def setUp(self):
        db = stock.connect()
        for t in ("requests", "pack_sizes", "routing_steps", "routings", "work_centers", "lot_status", "inspection_results", "inspections",
                  "inspection_plans", "counts", "pending_counts", "lot_files", "cost_history", "norm_versions", "price_proposals", "price_history",
                  "movements", "sc_returns", "sc_lines", "subcontract_orders", "complaints", "deliveries", "so_lines", "sales_orders",
                  "production_orders", "customers", "po_lines", "purchase_orders", "products", "locations", "suppliers"):
            db.execute(f"DELETE FROM {t}")
        db.execute("DELETE FROM stock_balances")
        db.execute("DELETE FROM users WHERE username != 'admin'")
        db.execute("DELETE FROM settings WHERE key IN ('approval_value', 'approval_pct', 'blind_counts')")
        db.execute("INSERT INTO locations(name) VALUES ('Finished')")
        db.close()
        self.c = client_as("admin", ADMIN_PW)
        self.loc = self.c.get("/api/locations").get_json()[0]["id"]
        self.pid = self.c.post("/api/products", json={"sku": "BOLT-8", "name": "Bolt M8", "unit": "pcs", "unit_cost": 0.5}).get_json()["id"]
        self.mv(kind="IN", qty=1000)
        for u in ("st1", "st2"):
            self.c.post("/api/users", json={"username": u, "password": u + "-pass-123", "role": "staff"})
        self.st1, self.st2 = client_as("st1", "st1-pass-123"), client_as("st2", "st2-pass-123")

    def tearDown(self):
        db = stock.connect()
        db.execute("DELETE FROM settings WHERE key IN ('approval_value', 'approval_pct')")
        db.close()

    def mv(self, client=None, **kw):
        return (client or self.c).post("/api/movements", json={"product_id": self.pid, "location_id": self.loc, **kw})

    def count_row(self, cid):
        db = stock.connect()
        r = db.execute("SELECT * FROM counts WHERE id=?", (cid,)).fetchone()
        db.close()
        return r

    def test_reasons_on_counts_approvals_and_analytics(self):
        self.assertIn("damage", [r["code"] for r in self.c.get("/api/stocktake/reasons").get_json()])
        self.assertEqual(self.mv(kind="ADJUST", counted=990, reason="nope").status_code, 400)
        r = self.mv(kind="ADJUST", counted=990, reason="damage").get_json()
        self.assertEqual((r["delta"], r["reason"]), (-10, "damage"))
        note = self.c.get(f"/api/movements?product_id={self.pid}").get_json()
        note = note["items"][0]["note"] if isinstance(note, dict) else note[0]["note"]
        self.assertIn("Arsyeja: Dëmtim", note)
        self.assertIn("Stocktake: counted 990", note)                     # older reports still read the count from the note
        r = self.mv(kind="ADJUST", counted=990, reason="loss").get_json()   # matches: nothing to explain
        self.assertEqual((r["delta"], r["reason"]), (0, ""))
        self.assertEqual(self.c.post(f"/api/counts/{r['count_id']}/reason", json={"reason": "loss"}).status_code, 400)
        # a blind count by staff: explained afterwards by the person who counted, not by a colleague
        r = self.mv(self.st1, kind="ADJUST", counted=985).get_json()
        self.assertEqual((r["delta"], r["reason"]), (-5, ""))
        self.assertEqual(self.st2.post(f"/api/counts/{r['count_id']}/reason", json={"reason": "loss"}).status_code, 403)
        self.assertEqual(self.st1.post(f"/api/counts/{r['count_id']}/reason", json={"reason": "not_booked"}).status_code, 200)
        self.assertEqual(self.count_row(r["count_id"])["reason"], "not_booked")
        # a big loss waits for the admin, who confirms the reason when approving
        self.c.put("/api/admin/settings", json={"approval_value": "10"})
        r = self.mv(self.st1, kind="ADJUST", counted=900, reason="wrong_item")
        self.assertEqual(r.status_code, 202)
        pend = self.c.get("/api/stocktake/pending").get_json()[0]
        self.assertEqual(pend["reason"], "wrong_item")
        self.assertEqual(self.c.post(f"/api/stocktake/pending/{pend['id']}/approve", json={"reason": "loss"}).status_code, 200)
        db = stock.connect()
        self.assertEqual(db.execute("SELECT reason FROM counts ORDER BY id DESC LIMIT 1").fetchone()[0], "loss")
        self.assertEqual(db.execute("SELECT reason FROM pending_counts WHERE id=?", (pend["id"],)).fetchone()[0], "loss")
        db.close()
        a = self.c.get("/api/analytics/stocktake").get_json()
        why = {g["reason"]: g for g in a["by_reason"]}
        self.assertEqual(set(why), {"damage", "not_booked", "loss"})
        self.assertEqual((why["loss"]["counts"], why["loss"]["loss"]), (1, 42.5))      # 85 pieces x 0.50
        self.assertEqual(a["unexplained"], 0)
        self.assertTrue(all("reason" in d for d in a["differences"]))

    def test_stock_reserved_by_open_customer_orders(self):
        so = {"customer": "Ndërtimi", "confirm": True, "lines": [{"product_id": self.pid, "qty": 600, "unit_price": 0.05}]}
        self.assertEqual(self.c.post("/api/sales-orders", json={**so, "confirm": False, "client_id": "so-draft-0001"}).status_code, 201)   # a draft reserves nothing
        s = next(x for x in self.c.get("/api/stock").get_json() if x["id"] == self.pid)
        self.assertEqual((s["reserved"], s["free"]), (0, 1000))
        self.assertEqual(self.c.post("/api/sales-orders", json={**so, "client_id": "so-conf-00001"}).status_code, 201)
        s = next(x for x in self.c.get("/api/stock").get_json() if x["id"] == self.pid)
        self.assertEqual((s["reserved"], s["free"]), (600, 400))
        a = self.c.get(f"/api/availability?product_id={self.pid}&location_id={self.loc}").get_json()
        self.assertEqual((a["qty"], a["reserved"], a["free"]), (1000, 600, 400))
        self.assertEqual(self.mv(kind="OUT", qty=400).status_code, 201)                  # the free part goes without asking
        r = self.mv(self.st1, kind="OUT", qty=100)
        self.assertEqual(r.status_code, 409)
        self.assertEqual((r.get_json()["reserved"], r.get_json()["free"]), (600, 0))
        self.assertIn("rezervuara", r.get_json()["error"])
        self.assertEqual(self.mv(self.st1, kind="OUT", qty=100, confirm_reserved=True).status_code, 201)
        today = {i["key"]: i for i in self.c.get("/api/today").get_json()["items"]}
        self.assertEqual(today["so_short"]["count"], 1)                                  # 500 left, 600 promised
        self.assertEqual(self.mv(kind="TRANSFER", qty=10, to_location_id=self.loc).status_code, 400)   # unrelated rules still apply
