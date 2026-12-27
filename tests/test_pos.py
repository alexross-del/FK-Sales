"""
POS ingest tests. Run against SQLite (default) or Postgres:

    py -m unittest tests/test_pos.py
    DATABASE_URL=postgresql://postgres@127.0.0.1:55432/postgres FK_SCHEMA=fk_test \
        py -m unittest tests/test_pos.py
"""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "pipeline"))
if not os.environ.get("DATABASE_URL"):
    os.environ["FK_SQLITE"] = os.path.join(tempfile.mkdtemp(), "t.db")
import db  # noqa: E402
import pos  # noqa: E402

STORE, TERM = "FK-CMB-01", "T1"


def _reset():
    con = db.connect()
    cur = con.cursor()
    if db.IS_PG:
        cur.execute(f"DROP SCHEMA IF EXISTS {db.SCHEMA} CASCADE")
    else:
        for t in db.TABLES:
            cur.execute(f"DROP TABLE IF EXISTS {t}")
    con.commit(); con.close()
    db.init_schema()


def item(sku, qty, price, disc=0.0, name=None):
    return {"sku": sku, "name": name or sku, "qty": qty, "unit_price": price,
            "discount": disc, "line_total": round(qty * price - disc, 2)}


def sale(sid, items, status="Sale", disc=0.0, promo=0.0, pays=None, day="2026-11-29",
         orig=None):
    sub = sum(i["line_total"] for i in items)
    total = round(sub - disc - promo, 2)
    s = {"sale_id": sid, "receipt_no": f"POS {sid}", "status": status,
         "business_date": day, "sale_time": f"{day}T14:05:09+05:30",
         "employee": "Staff 1", "discount_total": disc, "promotion_total": promo,
         "tax_total": round(total * 0.18 / 1.18, 2), "total": total, "items": items,
         "payments": pays if pays is not None else [{"method": "Cash", "amount": total}]}
    if orig:
        s["original_sale_id"] = orig
    return s


def body(sales):
    return {"store_id": STORE, "terminal_id": TERM, "sent_at": "2026-11-29T14:15:00+05:30",
            "sales": sales}


def lines(order=None):
    rows = db.fetch_sales(channel="retail")
    return [r for r in rows if order is None or r["order_id"].endswith(":" + order)]


class PosTest(unittest.TestCase):
    def setUp(self):
        _reset()
        pos.upsert_store(STORE, "ForestKind Colombo")
        self.auth = "Bearer " + pos.create_key(STORE, TERM)

    def send(self, sales):
        return pos.ingest_sales(self.auth, body(sales))

    def test_sale_and_canonical_lines(self):
        r = self.send([sale("101", [item("FK-SHP-LR-03", 2, 2950), item("FK-HM-WB-10", 1, 1500)],
                            disc=500)])
        self.assertEqual(r["accepted"], ["101"])
        self.assertEqual(r["rejected"], [])
        ls = lines("101")
        self.assertEqual(len(ls), 2)
        net = sum(l["net_amount"] for l in ls)
        tax = sum(l["tax"] for l in ls)
        self.assertAlmostEqual(net + tax, 2 * 2950 + 1500 - 500, delta=0.02)
        self.assertAlmostEqual(net, 7400 - 500, delta=0.02)          # VAT kept in
        self.assertEqual(tax, 0)

    def test_resend_replaces_not_duplicates(self):
        self.send([sale("102", [item("A", 1, 1000)])])
        self.send([sale("102", [item("A", 3, 1000)])])
        ls = lines("102")
        self.assertEqual(len(ls), 1)
        self.assertEqual(ls[0]["quantity"], 3)

    def test_return_negative(self):
        self.send([sale("103", [item("A", 2, 1000)])])
        self.send([sale("104", [item("A", 1, 1000)], status="Return", orig="103",
                        pays=[{"method": "Cash", "amount": 1000}])])
        self.assertLess(lines("104")[0]["net_amount"], 0)
        self.assertEqual(lines("104")[0]["quantity"], -1)
        self.assertAlmostEqual(sum(l["net_amount"] for l in lines()), 1000, delta=0.02)

    def test_return_needs_original(self):
        r = self.send([sale("105", [item("A", 1, 1000)], status="Return")])
        self.assertEqual(r["accepted"], [])
        self.assertIn("original_sale_id is required", r["rejected"][0]["errors"])

    def test_void_before_and_after_original(self):
        self.send([sale("106", [item("A", 1, 1000)])])
        self.send([{"sale_id": "107", "status": "Void", "original_sale_id": "106",
                    "business_date": "2026-11-29", "sale_time": "2026-11-29T15:00:00+05:30",
                    "tax_total": 0, "total": 0}])
        self.assertEqual(lines("106"), [])
        # void arrives first, then the original
        self.send([{"sale_id": "109", "status": "Void", "original_sale_id": "108",
                    "business_date": "2026-11-29", "sale_time": "2026-11-29T15:00:00+05:30",
                    "tax_total": 0, "total": 0}])
        self.send([sale("108", [item("A", 1, 1000)])])
        self.assertEqual(lines("108"), [])

    def test_training_and_bad_fields_rejected(self):
        bad = sale("110", [item("A", 1, 1000)]); bad["training"] = True
        r = self.send([bad, {"sale_id": "111", "status": "Sold"}])
        self.assertEqual(r["accepted"], [])
        self.assertEqual(len(r["rejected"]), 2)
        self.assertEqual(lines(), [])

    def test_partial_accept_and_warnings(self):
        good = sale("112", [item("A", 1, 1000)], pays=[{"method": "Bitcoin", "amount": 900}])
        r = self.send([good, {"sale_id": "113"}])
        self.assertEqual(r["accepted"], ["112"])
        self.assertEqual(len(r["rejected"]), 1)
        w = r["warnings"][0]["warnings"]
        self.assertTrue(any("Bitcoin" in x for x in w))
        self.assertTrue(any("payments sum" in x for x in w))

    def test_auth(self):
        with self.assertRaises(pos.ApiError) as e:
            pos.ingest_sales("Bearer fkpos_000000000000.wrongwrongwrongwrongwrong", body([]))
        self.assertEqual(e.exception.status, 401)
        other = "Bearer " + pos.create_key("FK-KDY-01", "T1")
        with self.assertRaises(pos.ApiError) as e:
            pos.ingest_sales(other, body([]))
        self.assertEqual(e.exception.status, 403)
        kid = self.auth.split("_")[1].split(".")[0]
        pos.revoke_key(kid)
        with self.assertRaises(pos.ApiError) as e:
            self.send([])
        self.assertEqual(e.exception.status, 401)

    def test_reconcile(self):
        self.send([sale(str(n), [item("A", 1, 1000)]) for n in range(200, 206)])
        till = [{"sale_id": str(n), "status": "Sale", "total": 1000} for n in range(200, 205)]
        till[0]["total"] = 900
        till.append({"sale_id": "299", "status": "Sale", "total": 500})
        r = pos.reconcile(self.auth, {"store_id": STORE, "terminal_id": TERM,
                                      "business_date": "2026-11-29",
                                      "sale_count": len(till), "sales": till})
        self.assertEqual(r["missing"], ["299"])
        self.assertEqual([m["sale_id"] for m in r["mismatched"]], ["200"])
        self.assertEqual(r["voided"], ["205"])
        self.assertEqual(lines("205"), [])
        self.assertFalse(r["in_sync"])
        # sale comes back on the till -> restored
        till2 = [{"sale_id": str(n), "status": "Sale", "total": 1000} for n in range(200, 206)]
        r2 = pos.reconcile(self.auth, {"store_id": STORE, "terminal_id": TERM,
                                       "business_date": "2026-11-29",
                                       "sale_count": 6, "sales": till2})
        self.assertEqual(r2["restored"], ["205"])
        self.assertTrue(r2["in_sync"])

    def test_reconcile_nets_off_deleted_sale(self):
        # 2026-12-18 case: a deleted sale arrives as the Sale plus "<n>-void" (total 0)
        void = {"sale_id": "67-void", "status": "Void", "original_sale_id": "67",
                "business_date": "2026-11-29", "sale_time": "2026-11-29T15:00:00+05:30",
                "tax_total": 0, "total": 0}
        self.send([sale("66", [item("A", 1, 21702.80)]), sale("67", [item("B", 1, 15725)]),
                   void])
        till = [{"sale_id": "66", "status": "Sale", "total": 21702.80},
                {"sale_id": "67", "status": "Sale", "total": 15725},
                {"sale_id": "67-void", "status": "Void", "total": 0}]   # no original given
        r = pos.reconcile(self.auth, {"store_id": STORE, "terminal_id": TERM,
                                      "business_date": "2026-11-29",
                                      "sale_count": 3, "sales": till})
        self.assertEqual((r["till_net_total"], r["portal_net_total"]), (21702.80, 21702.80))
        self.assertEqual((r["missing"], r["mismatched"], r["voided"]), ([], [], []))
        self.assertTrue(r["in_sync"])

    def test_reconcile_void_without_suffix_uses_original(self):
        void = {"sale_id": "70", "status": "Void", "original_sale_id": "69",
                "business_date": "2026-11-29", "sale_time": "2026-11-29T15:00:00+05:30",
                "tax_total": 0, "total": 0}
        self.send([sale("68", [item("A", 1, 1000)]), sale("69", [item("B", 1, 500)]), void])
        base = [{"sale_id": "68", "status": "Sale", "total": 1000},
                {"sale_id": "69", "status": "Sale", "total": 500}]
        for v in ({"sale_id": "70", "status": "Void", "total": 0, "original_sale_id": "69"},
                  {"sale_id": "70", "status": "Void", "total": 0}):     # from the stored Void
            till = base + [v]
            r = pos.reconcile(self.auth, {"store_id": STORE, "terminal_id": TERM,
                                          "business_date": "2026-11-29",
                                          "sale_count": 3, "sales": till})
            self.assertEqual(r["till_net_total"], 1000.0, v)
            self.assertTrue(r["in_sync"], v)

    def test_old_figures_rebuilt_once_with_vat_kept_in(self):
        self.send([sale("80", [item("A", 1, 1180)], disc=0)])
        # make the stored rows look like the old (VAT taken off) calculation
        con = db.connect(); cur = con.cursor()
        cur.execute(f"UPDATE {db.T('sales_lines')} SET net_amount = 1000, gross_amount = 1000, "
                    f"tax = 180 WHERE channel = 'retail'")
        con.commit(); con.close()
        import salesdb
        salesdb.set_setting(pos.LINES_VERSION_KEY, 1)
        pos._LINES_OK = False
        pos.ensure_lines_version()
        [l] = lines("80")
        self.assertEqual((l["net_amount"], l["gross_amount"], l["tax"]), (1180.0, 1180.0, 0.0))
        self.assertEqual(salesdb.get_setting(pos.LINES_VERSION_KEY), pos.LINES_VERSION)
        pos._LINES_OK = False
        pos.ensure_lines_version()                     # second run changes nothing
        self.assertEqual(lines("80")[0]["net_amount"], 1180.0)

    def test_reconcile_bulk_void_guard(self):
        self.send([sale(str(n), [item("A", 1, 1000)]) for n in range(300, 304)])
        r = pos.reconcile(self.auth, {"store_id": STORE, "terminal_id": TERM,
                                      "business_date": "2026-11-29", "sale_count": 0,
                                      "sales": []})
        self.assertEqual(r["voided"], [])
        self.assertEqual(len(r["voids_held"]), 4)
        self.assertEqual(len(lines()), 4)

    def test_health_and_offline(self):
        pos.record_health(self.auth, {"store_id": STORE, "terminal_id": TERM,
                                      "sent_at": "2026-11-29T14:15:00+05:30",
                                      "disk_free_gb": 12.5, "printer_ok": True})
        st = pos.terminal_status()[0]
        self.assertFalse(st["offline"])
        self.assertEqual(st["latest_health"]["disk_free_gb"], 12.5)
        later = datetime(2030, 1, 1, 8, 0, tzinfo=timezone.utc)   # 13:30 Colombo
        self.assertTrue(pos.terminal_status(later)[0]["offline"])
        night = datetime(2030, 1, 1, 20, 0, tzinfo=timezone.utc)  # 01:30 Colombo
        self.assertFalse(pos.terminal_status(night)[0]["offline"])

    def test_http_roundtrip(self):
        import pos_devserver
        srv = pos_devserver.serve(0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_port}/api/pos"

        def call(path, data=None, auth=self.auth):
            req = urllib.request.Request(base + path, method="POST" if data else "GET",
                                         data=json.dumps(data).encode() if data else None,
                                         headers={"Authorization": auth,
                                                  "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
        try:
            self.assertEqual(call("/health")[1]["store_id"], STORE)
            st, r = call("/sales", body([sale("400", [item("A", 1, 1000)])]))
            self.assertEqual((st, r["accepted"]), (200, ["400"]))
            self.assertEqual(call("/sales", body([]), auth="Bearer nope")[0], 401)
            os.environ["FK_ADMIN_TOKEN"] = "admintoken123"
            st, r = call("/status", auth="Bearer admintoken123")
            self.assertEqual(st, 200)
            self.assertEqual(call("/status")[0], 401)
            self.assertEqual(call("/nope")[0], 404)
            self.assertEqual(call("/sales")[0], 405)
        finally:
            srv.shutdown(); srv.server_close()


class PortalTest(unittest.TestCase):
    """Login, session cookie and the live pages, through the real WSGI app."""

    def setUp(self):
        _reset()
        pos.upsert_store(STORE, "ForestKind Colombo")
        self.auth = "Bearer " + pos.create_key(STORE, TERM)
        os.environ["FK_ADMIN_TOKEN"] = "admintoken123"
        os.environ["FK_PORTAL_PASSWORD"] = "correct-horse-battery"
        import portal
        portal.FAIL_DELAY_S = 0
        import pos_devserver
        self.srv = pos_devserver.serve(0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close()

    def req(self, path, data=None, cookie="", form=False):
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(NoRedirect)
        h = {"Cookie": cookie} if cookie else {}
        body = None
        if data is not None:
            body = urllib.parse.urlencode(data).encode() if form else json.dumps(data).encode()
            h["Content-Type"] = ("application/x-www-form-urlencoded" if form
                                 else "application/json")
        r = urllib.request.Request(self.base + path, data=body, headers=h,
                                   method="POST" if data is not None else "GET")
        try:
            resp = opener.open(r)
        except urllib.error.HTTPError as e:
            resp = e
        return resp.status if hasattr(resp, "status") else resp.code, dict(resp.headers), \
            resp.read().decode()

    def login(self, pw="correct-horse-battery"):
        st, h, _ = self.req("/login", {"password": pw, "next": "/tills"}, form=True)
        return st, h

    def test_pages_need_login(self):
        st, h, _ = self.req("/")
        self.assertEqual((st, h["Location"]), (303, "/login"))
        st, h, _ = self.req("/tills")
        self.assertEqual(h["Location"], "/login?next=/tills")
        self.assertEqual(self.req("/", cookie="fk_session=123.abc")[0], 303)

    def test_wrong_password(self):
        st, _h = self.login("nope")
        self.assertEqual(st, 401)

    def test_login_dashboard_tills_logout(self):
        pos.ingest_sales(self.auth, body([sale("900", [item("FK-SHP-LR-03", 1, 1000,
                                                             name="</script><b>x")])]))
        pos.record_health(self.auth, {"store_id": STORE, "terminal_id": TERM,
                                      "disk_free_gb": 9, "printer_ok": True})
        st, h = self.login()
        self.assertEqual((st, h["Location"]), (303, "/tills"))
        self.assertIn("HttpOnly", h["Set-Cookie"]); self.assertIn("Secure", h["Set-Cookie"])
        cookie = h["Set-Cookie"].split(";")[0]
        st, h, page = self.req("/", cookie=cookie)
        self.assertEqual(st, 200)
        self.assertIn("FK store (POS)", page)
        self.assertNotIn("</script><b>x", page)          # name cannot break out of <script>
        self.assertEqual(h["X-Frame-Options"], "DENY")
        st, _h, page = self.req("/tills", cookie=cookie)
        self.assertEqual(st, 200)
        self.assertIn("Online", page) if pos.terminal_status()[0]["trading_now"] else None
        self.assertIn("900", page); self.assertIn("Disk free: 9", page)
        self.assertIn("http-equiv='refresh' content='300'", page)
        self.assertIn("Bricolage", page)
        st, _h, js = self.req("/api/pos/status", cookie=cookie)
        self.assertEqual(st, 200)
        st, h, _ = self.req("/logout", {}, cookie=cookie, form=True)
        self.assertIn("Max-Age=0", h["Set-Cookie"])

    def test_password_change_ends_sessions(self):
        _st, h = self.login()
        cookie = h["Set-Cookie"].split(";")[0]
        os.environ["FK_PORTAL_PASSWORD"] = "a-different-long-password"
        self.assertEqual(self.req("/", cookie=cookie)[0], 303)

    def test_locked_without_config(self):
        os.environ["FK_PORTAL_PASSWORD"] = "short"
        st, _h, page = self.req("/login")
        self.assertIn("locked", page)
        self.assertIn("shorter than 12 characters", page)
        self.assertNotIn("short<", page)
        self.assertEqual(self.login("short")[0], 401)

    def test_open_redirect_blocked(self):
        st, h, _ = self.req("/login", {"password": "correct-horse-battery",
                                       "next": "//evil.example"}, form=True)
        self.assertEqual(h["Location"], "/")


if __name__ == "__main__":
    unittest.main()
