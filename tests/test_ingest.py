"""
Database store tests: dedup import, SKU mapping, payment fees, invoicing and
the portal's Imports / Invoices pages. SQLite by default, or Postgres:

    py -m unittest tests/test_ingest.py
    DATABASE_URL=postgresql://postgres@127.0.0.1:55432/postgres FK_SCHEMA=fk_test \
        py -m unittest tests/test_ingest.py
"""

import datetime
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "pipeline"))
sys.path.insert(0, os.path.join(ROOT, "pipeline", "adapters"))
if not os.environ.get("DATABASE_URL"):
    os.environ.setdefault("FK_SQLITE", os.path.join(tempfile.mkdtemp(), "t.db"))
os.environ["FK_STORE"] = "db"
os.environ["FK_NO_CSV_EXPORT"] = "1"      # never touch output/ from tests
import db  # noqa: E402
import salesdb  # noqa: E402
from common import SalesLine  # noqa: E402


def _reset(seed=True):
    con = db.connect()
    cur = con.cursor()
    if db.IS_PG:
        cur.execute(f"DROP SCHEMA IF EXISTS {db.SCHEMA} CASCADE")
    else:
        for t in db.TABLES:
            cur.execute(f"DROP TABLE IF EXISTS {t}")
    con.commit(); con.close()
    db.init_schema()
    if seed:
        salesdb.set_setting(salesdb.SEEDED_KEY, "test")


def line(channel, oid, sku, net, fees=0.0, day="2026-10-05", qty=1.0, loc="Online"):
    return SalesLine(channel=channel, order_id=oid, order_date=day, location=loc, sku=sku,
                     product_name=sku, quantity=qty, currency="LKR",
                     gross_amount=net + fees, tax=0.0, discount=0.0, fees=fees,
                     net_amount=net, order_status="ok", payment_method="",
                     source_file="t", ingested_at="t")


def total(channel=None):
    return round(sum(r["net_amount"] for r in db.fetch_sales(channel=channel)), 2)


class IngestTest(unittest.TestCase):
    def setUp(self):
        _reset()

    def test_new_orders_added_and_reimport_skipped(self):
        rows = [line("ubereats", "A1", "FK-X-1", 100), line("ubereats", "A1", "FK-X-2", 50),
                line("ubereats", "A2", "FK-X-1", 70)]
        r = salesdb.ingest(rows)
        self.assertEqual((r["added"], r["replaced"], r["skipped"]), (3, 0, 0))
        r = salesdb.ingest(rows)
        self.assertEqual((r["added"], r["skipped"]), (0, 3))
        self.assertEqual(total(), 220)

    def test_richer_order_replaces_thinner(self):
        salesdb.ingest([line("ubereats", "A1", "LUMP", 150)])
        richer = [line("ubereats", "A1", "FK-X-1", 90, fees=10),
                  line("ubereats", "A1", "FK-X-2", 45, fees=5)]
        prev = salesdb.ingest(richer, dry_run=True)
        self.assertEqual((prev["replaced"], prev["removed"]), (2, 1))
        self.assertEqual(prev["net_delta"], -15)
        self.assertEqual(total(), 150)                     # dry run wrote nothing
        salesdb.ingest(richer)
        self.assertEqual(total(), 135)
        self.assertEqual(len(db.fetch_sales()), 2)
        # the thinner version arriving again is ignored
        r = salesdb.ingest([line("ubereats", "A1", "LUMP", 150)])
        self.assertEqual(r["skipped"], 1)
        self.assertEqual(total(), 135)

    def test_odel_rows_dedup_on_full_row(self):
        a = line("odel", "ITM1", "FK-A-1", 500, loc="ODEL Alexandra", qty=2)
        b = line("odel", "ITM1", "FK-A-1", 500, loc="ODEL Dharmapala", qty=2)
        r = salesdb.ingest([a, b])
        self.assertEqual(r["added"], 2)
        r = salesdb.ingest([a, b, line("odel", "ITM1", "FK-A-1", 250, loc="ODEL Alexandra")])
        self.assertEqual((r["added"], r["skipped"]), (1, 2))

    def test_identical_lines_in_one_order_both_kept(self):
        rows = [line("woocommerce", "W1", "FK-A-1", 100), line("woocommerce", "W1", "FK-A-1", 100)]
        salesdb.ingest(rows)
        self.assertEqual(len(db.fetch_sales()), 2)

    def test_pos_rows_untouched(self):
        salesdb.ingest([line("retail", "", "FK-A-1", 10)])
        salesdb.ingest([line("odel", "I", "FK-A-1", 20)])
        self.assertEqual(total("retail"), 10)

    def test_refuses_until_seeded(self):
        _reset(seed=False)
        with self.assertRaises(salesdb.NotSeeded):
            salesdb.ingest([line("odel", "I", "FK-A-1", 20)])
        salesdb.ingest([line("odel", "I", "FK-A-1", 20)], require_seeded=False)

    def test_map_product_relabels_rows(self):
        salesdb.ingest([line("woocommerce", "W1", "HaMa250Or", 100)])
        salesdb.record_unmapped("woocommerce", ["HaMa250Or"])
        self.assertEqual(len(salesdb.list_unmapped()), 1)
        n = salesdb.map_product("woocommerce", "HaMa250Or", "fk-hm-or-11")
        self.assertEqual(n, 1)
        self.assertEqual(db.fetch_sales()[0]["sku"], "FK-HM-OR-11")
        self.assertEqual(salesdb.list_unmapped(), [])
        self.assertIn(("woocommerce", "hama250or"), salesdb.load_sku_map())

    def test_payment_fees_recalculate_net(self):
        r = line("woocommerce", "W1", "FK-A-1", 1000)
        r.payment_method = "Koko: Buy Now Pay Later"
        salesdb.ingest([r])
        salesdb.apply_payment_fees({"Koko": 5})
        row = db.fetch_sales()[0]
        self.assertEqual((row["fees"], row["net_amount"]), (50, 950))
        self.assertEqual(salesdb.get_payment_fees(), {"Koko": 5.0})


class DarazExportTest(unittest.TestCase):
    def setUp(self):
        _reset()

    def test_csv_export_without_pandas(self):
        import daraz
        p = os.path.join(tempfile.mkdtemp(), "d.csv")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write("orderNumber,status,itemName,sellerSku,unitPrice,paidPrice,createTime\n"
                     "123,delivered,Mask,FK-HM-WB-10,2500,2300,01 Oct 2026 10:00\n"
                     "124,canceled,Mask,FK-HM-WB-10,2500,2500,02 Oct 2026 10:00\n")
        lines, unmapped, skipped = daraz.parse_export(p)
        self.assertEqual(len(lines), 1)
        self.assertEqual((lines[0].order_id, lines[0].order_date, lines[0].net_amount,
                          lines[0].discount), ("123", "2026-10-01", 2300.0, 200.0))
        self.assertEqual(len(skipped), 1)


class UberVatColumnsTest(unittest.TestCase):
    """Uber renamed '(excl. tax)' to '(excl. VAT)' in late 2026."""
    def setUp(self):
        _reset()

    def test_new_column_names_give_real_totals(self):
        import ubereats
        p = os.path.join(tempfile.mkdtemp(), "u.csv")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write("Store Name,Order ID,Workflow ID,Order Date,Item Name,Final Quantity,"
                     "Order Status,Currency Code,Sales (excl. VAT),VAT on Sales,"
                     "Offers on items (excl. VAT),Marketplace Fee (excl. tax)\n"
                     "Forestkind,#6C466,w1,10/10/26,,,Completed,LKR,2449,440.82,0,-489.69\n"
                     ",,w1,10/10/26,Moss Fresh Body Wash 150mL,1,Completed,LKR,2449,440.82,,\n")
        lines, _ = ubereats.parse(p)
        self.assertEqual(len(lines), 1)
        l = lines[0]
        self.assertEqual((l.order_id, l.order_date, l.gross_amount, l.fees, l.net_amount),
                         ("6C466", "2026-10-10", 2449.0, 489.69, 1959.31))


class WooWebhookTest(unittest.TestCase):
    """Signed deliveries from WooCommerce to /api/woo/webhook."""

    def setUp(self):
        _reset()
        os.environ["WOO_WEBHOOK_SECRET"] = "test-webhook-secret"
        import pos_devserver
        self.srv = pos_devserver.serve(0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}/api/woo/webhook"

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close()

    def post(self, body: bytes, sign=True, secret="test-webhook-secret", ctype="application/json"):
        import base64, hashlib, hmac
        h = {"Content-Type": ctype, "X-WC-Webhook-Topic": "order.updated"}
        if sign:
            h["X-WC-Webhook-Signature"] = base64.b64encode(
                hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()
        r = urllib.request.Request(self.url, data=body, headers=h, method="POST")
        try:
            resp = urllib.request.urlopen(r)
        except urllib.error.HTTPError as e:
            resp = e
        code = resp.status if hasattr(resp, "status") else resp.code
        return code, json.loads(resp.read())

    def order(self, status="processing", oid=601, paid=True, method="Koko"):
        return json.dumps({"id": oid, "status": status, "currency": "LKR",
                           "date_paid": "2026-12-04T10:00:00" if paid else None,
                           "date_created": "2026-12-04T09:58:00", "payment_method_title": method,
                           "line_items": [{"name": "Shampoo", "sku": "FK-SHP-LR-03", "quantity": 2,
                                           "subtotal": "4000", "total": "4000",
                                           "total_tax": "0"}]}).encode()

    def test_ping_accepted_without_signature(self):
        self.assertEqual(self.post(b"webhook_id=12", sign=False,
                                   ctype="application/x-www-form-urlencoded")[0], 200)

    def test_unsigned_or_wrong_signature_refused(self):
        self.assertEqual(self.post(self.order(), sign=False)[0], 401)
        self.assertEqual(self.post(self.order(), secret="wrong")[0], 401)
        self.assertEqual(db.fetch_sales(), [])

    def test_paid_order_imported_once_with_fee(self):
        salesdb.set_setting("payment_fees", {"Koko": 9})
        st, d = self.post(self.order())
        self.assertEqual((st, d["added"]), (200, 1))
        st, d = self.post(self.order(status="completed"))     # later status change
        self.assertEqual(d["skipped"], 1)
        rows = db.fetch_sales()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["fees"], rows[0]["net_amount"]), (360, 3640))

    def test_unmarked_orders_count_and_cancelled_removed(self):
        st, d = self.post(self.order(status="processing", paid=False, method="Cash on delivery"))
        self.assertEqual(d["added"], 1)                       # never marked paid: still a sale
        self.assertEqual(db.fetch_sales()[0]["order_date"], "2026-12-04")
        st, d = self.post(self.order(status="on-hold", oid=602, paid=False))
        self.assertEqual(d["added"], 1)
        st, d = self.post(self.order(status="checkout-draft", oid=603, paid=False))
        self.assertEqual(d.get("ignored"), "not a sale")
        st, d = self.post(self.order(status="pending", oid=602, paid=False))   # marked unpaid
        self.assertEqual(d["removed"], 1)
        st, d = self.post(self.order(status="refunded"))
        self.assertEqual(d["removed"], 1)
        self.assertEqual(db.fetch_sales(), [])


class WooOriginIpTest(unittest.TestCase):
    """WOO_ORIGIN_IP: connect to a given IP but verify TLS for the real hostname."""

    @classmethod
    def setUpClass(cls):
        import shutil, ssl, subprocess, http.server
        if not shutil.which("openssl"):
            raise unittest.SkipTest("openssl not available")
        d = tempfile.mkdtemp()
        cls.ca = os.path.join(d, "ca.pem")
        run = lambda *a: subprocess.run(a, check=True, capture_output=True, cwd=d)
        run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
            "-keyout", "ca.key", "-out", "ca.pem", "-subj", "/CN=FK test CA",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        run("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", "srv.key",
            "-out", "srv.csr", "-subj", "/CN=shop.fk.test")
        with open(os.path.join(d, "ext.cnf"), "w") as fh:
            fh.write("subjectAltName=DNS:shop.fk.test\n")
        run("openssl", "x509", "-req", "-in", "srv.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
            "-CAcreateserial", "-out", "srv.pem", "-days", "2", "-extfile", "ext.cnf")

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                body = json.dumps([{"host": self.headers.get("Host"),
                                    "auth": self.headers.get("Authorization", "")[:6]}]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(os.path.join(d, "srv.pem"), os.path.join(d, "srv.key"))
        cls.srv.socket = ctx.wrap_socket(cls.srv.socket, server_side=True)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.port = cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown(); cls.srv.server_close()

    def setUp(self):
        import ssl
        import woocommerce
        self.wc = woocommerce
        self._orig = woocommerce._ssl_context
        woocommerce._ssl_context = lambda: ssl.create_default_context(cafile=self.ca)

    def tearDown(self):
        self.wc._ssl_context = self._orig

    def test_connects_to_ip_with_real_hostname(self):
        data, _ = self.wc._get(f"https://shop.fk.test:{self.port}/wp-json/wc/v3/orders",
                               "ck", "cs", attempts=1, origin_ip="127.0.0.1")
        self.assertEqual(data[0]["host"], f"shop.fk.test:{self.port}")
        self.assertEqual(data[0]["auth"], "Basic ")

    def test_wrong_hostname_certificate_refused(self):
        with self.assertRaises(Exception):
            self.wc._get(f"https://other.fk.test:{self.port}/x", "ck", "cs", attempts=1,
                         origin_ip="127.0.0.1")


class InvoiceTest(unittest.TestCase):
    def setUp(self):
        _reset()
        import invoicing
        self.inv = invoicing
        db.set_counter(6, 2346)
        salesdb.ingest([line("odel", "I1", "FK-SHP-LR-03", 1000, qty=4, loc="ODEL Alexandra",
                             day="2026-10-10")])

    def test_issue_advances_counter_and_stores_payload(self):
        inv = self.inv.build_invoice("2026-10-01", "2026-10-31")
        self.assertEqual(inv["numbers"]["fkb"], "FKB00006")
        out = self.inv.issue_invoice(inv)
        self.assertEqual((out["numbers"]["fkb"], out["numbers"]["isi"]), ("FKB00006", "ISI02346"))
        self.assertEqual(db.get_counter_row(), {"fkb_next": 7, "isi_next": 2347})
        self.assertEqual(self.inv.ledger_payload("FKB00006")["total"], out["total"])
        out2 = self.inv.issue_invoice(inv)
        self.assertEqual(out2["numbers"]["fkb"], "FKB00007")

    def test_cannot_set_counter_back_onto_issued_numbers(self):
        self.inv.issue_invoice(self.inv.build_invoice("2026-10-01", "2026-10-31"))
        with self.assertRaises(ValueError):
            self.inv.set_next_numbers(6, 2400)
        with self.assertRaises(ValueError):
            self.inv.set_next_numbers(10, 2346)
        self.assertEqual(self.inv.set_next_numbers(10, 2400)["fkb"], "FKB00010")

    def test_missing_counter_never_restarts_at_one(self):
        con = db.connect()
        con.cursor().execute(f"DELETE FROM {db.T('invoice_counter')}")
        con.commit(); con.close()
        with self.assertRaises(self.inv.CounterMissing):
            self.inv.issue_invoice(self.inv.build_from_lines(
                [{"sku": "X", "qty": 1, "unit_price": 1}], "2026-10-01", "2026-10-31"))


class PortalOpsTest(unittest.TestCase):
    """Imports / Invoices pages and their JSON actions through the WSGI app."""

    def setUp(self):
        _reset()
        db.set_counter(6, 2346)
        os.environ["FK_ADMIN_TOKEN"] = "admintoken123"
        os.environ["FK_PORTAL_PASSWORD"] = "correct-horse-battery"
        import portal
        portal.FAIL_DELAY_S = 0
        self.cookie = "fk_session=" + portal.make_cookie()
        import pos_devserver
        self.srv = pos_devserver.serve(0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close()

    def req(self, path, body=None, ctype="application/json", cookie=True, header=True):
        h = {}
        if cookie:
            h["Cookie"] = self.cookie
        if header:
            h["X-FK-Portal"] = "1"
        if body is not None:
            h["Content-Type"] = ctype
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
        r = urllib.request.Request(self.base + path, data=body, headers=h,
                                   method="POST" if body is not None else "GET")
        try:
            resp = urllib.request.urlopen(r)
        except urllib.error.HTTPError as e:
            resp = e
        return resp.status if hasattr(resp, "status") else resp.code, resp.read()

    def woo_file(self):
        orders = [{"id": 501, "status": "completed", "date_paid": "2026-10-03T10:00:00",
                   "currency": "LKR", "payment_method_title": "Cash on delivery",
                   "line_items": [{"name": "Shampoo", "sku": "FK-SHP-LR-03", "quantity": 1,
                                   "subtotal": "2000", "total": "1800", "total_tax": "0"}]},
                  {"id": 502, "status": "pending", "line_items": []}]
        return json.dumps(orders).encode()

    def test_pages_need_login(self):
        for p in ("/imports", "/invoices"):
            r = urllib.request.Request(self.base + p)

            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *a, **k):
                    return None
            try:
                urllib.request.build_opener(NoRedirect).open(r)
                st = 200
            except urllib.error.HTTPError as e:
                st = e.code
            self.assertEqual(st, 303)
        st, _ = self.req("/portal/api/fees", {"fees": {}}, cookie=False)
        self.assertEqual(st, 401)

    def test_post_needs_custom_header(self):
        st, _ = self.req("/portal/api/fees", {"fees": {}}, header=False)
        self.assertEqual(st, 403)

    def test_pages_render(self):
        for p in ("/imports", "/invoices", "/tills"):
            st, body = self.req(p)
            self.assertEqual(st, 200, p)
            self.assertIn(b"forestkind", body)
            self.assertIn(b"Invoices", body)

    def test_upload_preview_then_commit(self):
        st, body = self.req("/portal/api/imports/preview?name=orders.json", self.woo_file(),
                            "application/octet-stream")
        d = json.loads(body)
        self.assertEqual(st, 200, d)
        self.assertEqual((d["channel"], d["added"], d["excluded"]), ("woocommerce", 1, 1))
        self.assertEqual(db.fetch_sales(), [])             # preview wrote nothing
        st, body = self.req("/portal/api/imports/commit?name=orders.json", self.woo_file(),
                            "application/octet-stream")
        self.assertEqual(json.loads(body)["added"], 1)
        st, body = self.req("/portal/api/imports/preview?name=orders.json", self.woo_file(),
                            "application/octet-stream")
        self.assertEqual(json.loads(body)["skipped"], 1)
        self.assertEqual(len(salesdb.last_imports()), 1)
        self.assertFalse([f for f in os.listdir(tempfile.gettempdir()) if f.startswith("fk_upload_")])

    def test_bad_upload_explained(self):
        st, body = self.req("/portal/api/imports/preview?name=x.xls", b"abc",
                            "application/octet-stream")
        self.assertEqual(st, 400)
        self.assertIn("xlsx", json.loads(body)["error"])
        st, body = self.req("/portal/api/imports/preview?name=x.csv", b"a,b\n1,2\n",
                            "application/octet-stream")
        self.assertIn("not recognised", json.loads(body)["error"])

    def test_sync_not_configured(self):
        for k in ("WOO_BASE_URL", "WOO_CONSUMER_KEY", "WOO_CONSUMER_SECRET"):
            os.environ.pop(k, None)
        st, body = self.req("/portal/api/sync/woocommerce", {})
        self.assertEqual(st, 400)
        self.assertIn("WOO_BASE_URL", json.loads(body)["error"])

    def test_issue_invoice_and_pdf(self):
        salesdb.ingest([line("odel", "I1", "FK-SHP-LR-03", 1000, qty=4, day="2026-10-10")])
        st, body = self.req("/portal/api/invoices/preview?month=2026-10")
        inv = json.loads(body)
        self.assertEqual(inv["numbers"]["fkb"], "FKB00006")
        st, body = self.req("/portal/api/invoices/issue", {
            "month": "2026-10", "invoice_date": "2026-11-07", "delivery_date": "Oct 2026",
            "discount": 0, "lines": inv["lines"]})
        d = json.loads(body)
        self.assertEqual((st, d["fkb"], d["isi"]), (200, "FKB00006", "ISI02346"))
        st, pdf = self.req(d["pdf_url"])
        self.assertEqual(st, 200)
        self.assertTrue(pdf.startswith(b"%PDF"))
        st, body = self.req("/portal/api/invoices/counter", {"fkb_next": 6, "isi_next": 2350})
        self.assertEqual(st, 400)


if __name__ == "__main__":
    unittest.main()


class DarazAuthTest(unittest.TestCase):
    """Hosted Daraz authorisation: callback page, token gateway fallback."""

    def setUp(self):
        _reset()
        os.environ.update(DARAZ_APP_KEY="k123", DARAZ_APP_SECRET="s456",
                          VERCEL_PROJECT_PRODUCTION_URL="fk.example.app",
                          FK_PORTAL_PASSWORD="correct-horse-battery",
                          FK_ADMIN_TOKEN="admintoken123")
        os.environ.pop("DARAZ_REDIRECT_URI", None)
        import daraz
        self.daraz = daraz
        self._orig = daraz._call

    def tearDown(self):
        self.daraz._call = self._orig
        for k in ("DARAZ_APP_KEY", "DARAZ_APP_SECRET", "VERCEL_PROJECT_PRODUCTION_URL"):
            os.environ.pop(k, None)

    def test_config_and_auth_url(self):
        import imports
        st = imports.daraz_status()
        self.assertEqual(st["redirect_uri"], "https://fk.example.app/daraz/callback")
        self.assertTrue(st["auth_url"].startswith("https://api.daraz.lk/oauth/authorize?"))
        self.assertIn("client_id=k123", st["auth_url"])
        self.assertFalse(st["authorised"])

    def test_created_after_is_iso_with_colon(self):
        s = self.daraz._created_after({"days_back": 30, "tz_offset": "+05:30"})
        self.assertRegex(s, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+05:30$")

    def test_exchange_uses_country_gateway_with_post(self):
        seen = []

        def fake(cfg, path, params=None, protected=True, base_url=None, post=False):
            seen.append((base_url, path, post, params))
            return {"code": "0", "access_token": "AT", "refresh_token": "RT",
                    "expires_in": 3600}
        self.daraz._call = fake
        import imports
        self.assertEqual(imports.daraz_exchange_code("https://x/cb?code=abc_123"), {"ok": True})
        self.assertEqual(seen, [("https://api.daraz.lk/rest", "/auth/token/create", True,
                                 {"code": "abc_123"})])
        self.assertTrue(imports.daraz_status()["authorised"])
        self.assertEqual(salesdb.get_setting("daraz_tokens")["refresh_token"], "RT")

    def test_callback_route(self):
        import pos_http
        import portal

        def call(path, query, cookie):
            h = {"Cookie": "fk_session=" + portal.make_cookie()} if cookie else {}
            return pos_http._portal("GET", path, query, h, lambda n: b"")
        st, hdrs, _ = call("/daraz/callback", {"code": "0_123abc"}, False)
        self.assertEqual(st, 303)
        self.assertEqual(dict(hdrs)["Location"],
                         "/login?next=%2Fdaraz%2Fcallback%3Fcode%3D0_123abc")
        self.daraz._call = lambda *a, **k: {"code": "0", "access_token": "AT",
                                            "refresh_token": "RT", "expires_in": 3600}
        st, _, page = call("/daraz/callback", {"code": "0_123abc"}, True)
        self.assertEqual(st, 200, page)
        self.assertIn("Daraz connected", page, page)
        st, _, page = call("/daraz/callback", {"code": "<bad>"}, True)
        self.assertEqual(st, 400)


class TabIconTest(unittest.TestCase):
    def test_icons_served_without_login_and_title_constant(self):
        import pos_http
        import portal
        for path, ctype in (("/favicon.ico", "image/x-icon"), ("/favicon.svg", "image/svg+xml"),
                            ("/apple-touch-icon.png", "image/png")):
            st, _, raw = pos_http._portal("GET", path, {}, {}, lambda n: b"")
            self.assertEqual((st, raw.ctype), (200, ctype))
            self.assertGreater(len(raw.data), 100)
            self.assertIn("max-age", raw.cache)
        page = portal._page("Anything", "<p>x</p>")
        self.assertIn("<title>FK Sales</title>", page)
        self.assertIn("/favicon.svg", page)


class PosSalePageTest(unittest.TestCase):
    def setUp(self):
        _reset()
        os.environ.update(FK_PORTAL_PASSWORD="correct-horse-battery", FK_ADMIN_TOKEN="admintoken123")
        import pos
        self.pos = pos
        self.key = "Bearer " + pos.create_key("FK-CMB-01", "T1")
        sale = {"sale_id": "1201", "receipt_no": "POS 1201", "status": "Sale",
                "business_date": "2026-12-05", "sale_time": "2026-12-05T14:05:09+05:30",
                "employee": "Staff 1", "tax_total": 1128.81, "total": 7400.0,
                "items": [{"sku": "FK-SHP-LR-03", "name": "Shampoo <LR>", "qty": 2,
                           "unit_price": 2950.0, "line_total": 5900.0},
                          {"sku": "FK-HM-WB-10", "name": "Wash Bar", "qty": 1,
                           "unit_price": 1500.0, "line_total": 1500.0}],
                "payments": [{"method": "Card", "amount": 5000.0},
                             {"method": "Cash", "amount": 2400.0}]}
        ret = {"sale_id": "1202", "status": "Return", "original_sale_id": "1201",
               "business_date": "2026-12-05", "sale_time": "2026-12-05T15:00:00+05:30",
               "tax_total": 228.81, "total": 1500.0,
               "items": [{"sku": "FK-HM-WB-10", "name": "Wash Bar", "qty": 1,
                          "unit_price": 1500.0, "line_total": 1500.0}],
               "payments": [{"method": "Cash", "amount": 1500.0}]}
        r = pos.ingest_sales(self.key, {"store_id": "FK-CMB-01", "terminal_id": "T1",
                                        "sent_at": "2026-12-05T15:01:00+05:30",
                                        "sales": [sale, ret]})
        self.assertEqual(len(r["accepted"]), 2, r)

    def test_tills_links_and_sale_page(self):
        import portal
        page = portal.tills_page()
        uid = self.pos.sale_uid("FK-CMB-01", "T1", "1201")
        self.assertIn("/tills/sale?uid=" + urllib.parse.quote(uid), page)
        self.assertIn("Card + Cash", page)
        sp = portal.sale_page(uid)
        self.assertIn("Shampoo &lt;LR&gt;", sp)          # escaped
        self.assertIn("5,000.00", sp)
        self.assertIn("1202", sp)                         # linked return
        rp = portal.sale_page(self.pos.sale_uid("FK-CMB-01", "T1", "1202"))
        self.assertIn("Original invoice", rp)
        self.assertIsNone(portal.sale_page("nope"))

    def test_route_needs_login(self):
        import pos_http
        st, hdrs, _ = pos_http._portal("GET", "/tills/sale", {"uid": "x"}, {}, lambda n: b"")
        self.assertEqual(st, 303)

    def test_dashboard_has_header_nav(self):
        import portal
        page = portal.dashboard_page()
        self.assertIn("class='topnav'", page)
        self.assertIn("<a class='btn primary' href='/'>Dashboard</a>", page)
        self.assertNotIn("fk-nav", page)


class WooSyncReportTest(unittest.TestCase):
    def setUp(self):
        _reset()
        os.environ.update(WOO_BASE_URL="https://shop.example", WOO_CONSUMER_KEY="ck_x",
                          WOO_CONSUMER_SECRET="cs_x")
        import woocommerce
        self.w = woocommerce
        self._orig = woocommerce.fetch_orders

    def tearDown(self):
        self.w.fetch_orders = self._orig
        for k in ("WOO_BASE_URL", "WOO_CONSUMER_KEY", "WOO_CONSUMER_SECRET"):
            os.environ.pop(k, None)

    def test_unpaid_orders_are_listed(self):
        seen = {}

        def fake(cfg):
            seen["statuses"] = cfg["statuses"]
            return [{"id": 900, "status": "completed", "date_paid": "2026-12-07T09:00:00",
                     "currency": "LKR", "payment_method_title": "Card",
                     "line_items": [{"name": "Shampoo", "sku": "FK-SHP-LR-03", "quantity": 1,
                                     "subtotal": "2000", "total": "2000", "total_tax": "0"}]},
                    {"id": 901, "status": "processing", "date_paid": None,
                     "date_created": "2026-12-07T08:00:00",
                     "payment_method_title": "Cash on delivery",
                     "line_items": [{"name": "Wash Bar", "sku": "FK-HM-WB-10", "quantity": 1,
                                     "subtotal": "1500", "total": "1500", "total_tax": "0"}]},
                    {"id": 902, "status": "on-hold", "date_created": "2026-12-07T08:30:00",
                     "line_items": [{"name": "Wash Bar", "sku": "FK-HM-WB-10", "quantity": 1,
                                     "subtotal": "1500", "total": "1500", "total_tax": "0"}]}]
        self.w.fetch_orders = fake
        import imports
        r = imports.sync_woocommerce(days=14)
        self.assertIn("on-hold", seen["statuses"])
        self.assertEqual(r["added"], 3)                       # paid, unmarked COD, on-hold
        self.assertEqual(r["not_paid"], [])


class DailyCronTest(unittest.TestCase):
    def setUp(self):
        _reset()
        os.environ["CRON_SECRET"] = "cronsecret123"
        import imports
        self.imp = imports
        self.orig = (imports.sync_woocommerce, imports.sync_daraz, imports.daraz_status)

    def tearDown(self):
        (self.imp.sync_woocommerce, self.imp.sync_daraz, self.imp.daraz_status) = self.orig
        os.environ.pop("CRON_SECRET", None)

    def call(self, auth="Bearer cronsecret123"):
        import pos_http
        return pos_http.handle("GET", "/api/cron/daily-sync", {"Authorization": auth},
                               lambda n: b"")

    def test_runs_both_and_isolates_failures(self):
        ok = {"ok": True, "orders": 2, "added": 1, "replaced": 0, "skipped": 1}
        seen = []
        self.imp.sync_woocommerce = lambda **k: (seen.append(("woo", k)), ok)[1]

        def dz(**k):
            seen.append(("daraz", k))
            raise self.imp.ImportError_("Daraz sync failed: boom")
        self.imp.sync_daraz = dz
        self.imp.daraz_status = lambda: {"authorised": True}
        st, d = self.call()
        self.assertEqual(st, 200)
        self.assertEqual(d["woocommerce"]["added"], 1)
        self.assertEqual(d["daraz"], {"ok": False, "error": "Daraz sync failed: boom"})
        self.assertFalse(d["ok"])
        self.assertEqual([s[0] for s in seen], ["woo", "daraz"])

    def test_daraz_skipped_when_not_authorised_and_secret_required(self):
        self.imp.sync_woocommerce = lambda **k: {"ok": True, "orders": 0, "added": 0,
                                                 "replaced": 0, "skipped": 0}
        self.imp.daraz_status = lambda: {"authorised": False}
        st, d = self.call()
        self.assertNotIn("daraz", d)
        self.assertTrue(d["ok"])
        self.assertEqual(self.call("Bearer wrong")[0], 401)


def _woo_order(oid, meta=None, status="processing", net="2000", day="2026-12-01"):
    return {"id": oid, "status": status, "currency": "LKR", "date_paid": None,
            "date_created": f"{day}T10:00:00", "payment_method_title": "Cash on delivery",
            "meta_data": [{"id": i, "key": "_wc_order_attribution_" + k, "value": v}
                          for i, (k, v) in enumerate((meta or {}).items())] +
                         [{"id": 99, "key": "_billing_phone_hint", "value": "x"}],
            "line_items": [{"name": "Shampoo", "sku": "FK-SHP-LR-03", "quantity": 1,
                            "subtotal": net, "total": net, "total_tax": "0"}]}


IG = {"source_type": "referral", "utm_source": "l.instagram.com", "utm_medium": "referral",
      "referrer": "https://l.instagram.com/", "device_type": "Mobile",
      "session_entry": "https://forestkindbody.com/product/shampoo/?fbclid=abc",
      "session_pages": "4", "session_count": "1",
      "user_agent": "Mozilla/5.0 (iPhone)"}


class AttributionTest(unittest.TestCase):
    def setUp(self):
        _reset()
        import woocommerce
        self.w = woocommerce

    def test_classify(self):
        c = self.w.classify_source
        self.assertEqual(c("referral", "l.instagram.com", "referral")[0], "Instagram")
        self.assertEqual(c("utm", "instagram", "paid_social"), ("Instagram", "Instagram (paid)"))
        self.assertEqual(c("organic", "google", "organic")[0], "Google search")
        self.assertEqual(c("utm", "google", "cpc")[0], "Google Ads")
        self.assertEqual(c("typein", "(direct)", "typein")[0], "Direct")
        self.assertEqual(c("admin", "", "")[0], "Admin / manual")
        self.assertEqual(c("referral", "lankapost.com", "referral")[0], "Other websites")
        self.assertEqual(c("referral", "t.co", "referral")[0], "X / Twitter")
        self.assertEqual(c("", "", ""), ("Unknown", "Unknown"))

    def test_parse_keeps_only_marketing_fields(self):
        a = self.w.attribution(_woo_order(700, IG))
        self.assertEqual((a["source_group"], a["landing_path"], a["session_pages"],
                          a["device_type"]), ("Instagram", "/product/shampoo/", 4, "Mobile"))
        self.assertNotIn("user_agent", a)
        self.assertNotIn("fbclid", str(a))
        self.assertEqual(self.w.attribution(_woo_order(701))["source_type"], "none")

    def test_upsert_never_loses_a_known_source(self):
        salesdb.upsert_attribution([self.w.attribution(_woo_order(700, IG))])
        salesdb.upsert_attribution([self.w.attribution(_woo_order(700, status="completed"))])
        [a] = salesdb.list_attribution()
        self.assertEqual((a["source_group"], a["status"]), ("Instagram", "completed"))

    def test_webhook_stores_attribution(self):
        import base64, hashlib, hmac, imports
        os.environ["WOO_WEBHOOK_SECRET"] = "whsec"
        raw = json.dumps(_woo_order(702, IG)).encode()
        sig = base64.b64encode(hmac.new(b"whsec", raw, hashlib.sha256).digest()).decode()
        st, d = imports.woo_webhook({"X-WC-Webhook-Signature": sig}, raw)
        self.assertEqual(d["added"], 1)
        self.assertEqual(salesdb.list_attribution()[0]["order_id"], "702")

    def test_backfill_reads_all_orders_and_leaves_sales_alone(self):
        os.environ.update(WOO_BASE_URL="https://shop.example", WOO_CONSUMER_KEY="ck",
                          WOO_CONSUMER_SECRET="cs")
        seen = {}
        orig = self.w.fetch_orders

        def fake(cfg):
            seen.update(cfg)
            return [_woo_order(800, IG), _woo_order(801), _woo_order(802, IG, "cancelled")]
        self.w.fetch_orders = fake
        try:
            import imports
            r = imports.backfill_woo_attribution()
        finally:
            self.w.fetch_orders = orig
            for k in ("WOO_BASE_URL", "WOO_CONSUMER_KEY", "WOO_CONSUMER_SECRET"):
                os.environ.pop(k, None)
        self.assertEqual(seen["statuses"], ["any"])
        self.assertIsNone(seen.get("after"))
        self.assertIn("meta_data", seen["fields"])
        self.assertEqual((r["orders"], r["with_source"]), (3, 2))
        self.assertEqual(db.fetch_sales(), [])            # attribution only

    def test_website_page(self):
        import base64, hashlib, hmac, imports, portal_website
        os.environ["WOO_WEBHOOK_SECRET"] = "whsec"
        today = datetime.date.today().isoformat()
        for o in (_woo_order(900, IG, day=today), _woo_order(901, day=today),
                  _woo_order(902, {"source_type": "utm", "utm_source": "instagram",
                                   "utm_medium": "social", "utm_campaign": "dec-launch"},
                             day=today)):
            raw = json.dumps(o).encode()
            sig = base64.b64encode(hmac.new(b"whsec", raw, hashlib.sha256).digest()).decode()
            imports.woo_webhook({"X-WC-Webhook-Signature": sig}, raw)
        page = portal_website.website_page()
        self.assertIn("Instagram", page)
        self.assertIn("dec-launch", page)
        self.assertIn("/product/shampoo/", page)
        self.assertIn("67%", page)                        # 2 of 3 with a known source


class LinkBuilderTest(unittest.TestCase):
    def test_builder_on_website_page(self):
        _reset()
        import portal_website
        page = portal_website.website_page()
        for needle in ("Link builder", "id='lbout'", "paid_social", "utm_campaign",
                       "id='lbhelpbtn'", "What is a tagged link?"):
            self.assertIn(needle, page)


class SitePagesTest(unittest.TestCase):
    def test_fetch_and_cache(self):
        _reset()
        import woocommerce, imports
        os.environ.update(WOO_BASE_URL="https://shop.example", WOO_CONSUMER_KEY="ck",
                          WOO_CONSUMER_SECRET="cs")
        calls = []

        def fake_get(url, *a, **k):
            calls.append(url)
            hdr = {"X-WP-TotalPages": "1"}
            if "/wc/v3/products/categories" in url:
                return [{"id": 1, "name": "Hair", "slug": "hair", "parent": 0, "count": 5},
                        {"id": 2, "name": "Curly &amp; Coily", "slug": "curly", "parent": 1,
                         "count": 2},
                        {"id": 3, "name": "Uncategorized", "slug": "uncategorized",
                         "parent": 0, "count": 1}], hdr
            if "/wp/v2/product_cat" in url:
                return [{"id": 1, "link": "https://shop.example/shop/hair/"}], hdr
            if "/wc/v3/products" in url:
                return [{"id": 9, "name": "Curl Club Set",
                         "permalink": "https://shop.example/product/curl-club-set/",
                         "categories": [{"id": 2}]}], hdr
            return [], hdr
        orig, orig_sec = woocommerce._get, woocommerce._fetch_shop_sections
        woocommerce._get = fake_get
        woocommerce._fetch_shop_sections = lambda cfg: ["Shop_Hair_Care", "Shop_New_In"]
        try:
            r = imports.refresh_site_pages()
        finally:
            woocommerce._get, woocommerce._fetch_shop_sections = orig, orig_sec
            for k in ("WOO_BASE_URL", "WOO_CONSUMER_KEY", "WOO_CONSUMER_SECRET"):
                os.environ.pop(k, None)
        cats = {c["name"]: c["link"] for c in r["categories"]}
        self.assertEqual(cats, {"Hair": "https://shop.example/shop/hair/",
                                "Curly & Coily": "https://shop.example/product-category/hair/curly/"})
        self.assertEqual(r["products"][0]["cats"], [2])
        self.assertEqual([x["link"] for x in r["sections"]],
                         ["https://shop.example/shop/#Shop_Hair_Care",
                          "https://shop.example/shop/#Shop_New_In"])
        self.assertEqual(imports.site_pages()["shop"], "https://shop.example/shop/")
        self.assertTrue(all("status=publish" in u for u in calls if "/wc/v3/products?" in u))


class ShopSectionsTest(unittest.TestCase):
    def test_sections_parsed_in_order_without_duplicates(self):
        import woocommerce
        html_text = ('<div id="Shop_Hair_Care"></div><div id=\'Shop_Body_Care\'>'
                     '<div id="Shop_Skin_Care"></div><div id="Shop_Skin_Care"></div>'
                     '<div id="Shop_Gift_Cards"></div><div id="elementor-1"></div>')
        self.assertEqual(woocommerce.shop_sections(html_text),
                         ["Shop_Hair_Care", "Shop_Body_Care", "Shop_Skin_Care", "Shop_Gift_Cards"])
        self.assertEqual(woocommerce.section_label("Shop_Hair_Care"), "Hair Care")

    def test_real_shop_page_if_present(self):
        import glob, woocommerce
        f = glob.glob("/root/.claude/uploads/*/*Shop___ForestKind*.html")
        if not f:
            self.skipTest("no saved shop page")
        self.assertEqual(woocommerce.shop_sections(open(f[0], encoding="utf-8").read()),
                         woocommerce.SHOP_SECTIONS)


class InvoiceIdTest(unittest.TestCase):
    def setUp(self):
        _reset()
        os.environ.update(FK_PORTAL_PASSWORD="correct-horse-battery", FK_ADMIN_TOKEN="admintoken123")
        import pos
        self.pos = pos
        key = "Bearer " + pos.create_key("FK-CMB-01", "T1")
        item = [{"sku": "FK-HM-WB-10", "name": "Wash Bar", "qty": 1, "unit_price": 1500.0,
                 "line_total": 1500.0}]
        base = {"business_date": "2026-12-12", "sale_time": "2026-12-12T11:00:00+05:30",
                "tax_total": 228.81, "total": 1500.0, "items": item,
                "payments": [{"method": "Cash", "amount": 1500.0}]}
        sales = [dict(base, sale_id="1301", receipt_no="POS 1301", status="Sale"),
                 dict(base, sale_id="1302", receipt_no="POS 1302", status="Sale"),
                 dict(base, sale_id="1301-ret", status="Return", original_sale_id="1301"),
                 {"sale_id": "1302-void", "status": "Void", "original_sale_id": "1302",
                  "business_date": "2026-12-12", "sale_time": "2026-12-12T12:00:00+05:30",
                  "tax_total": 0, "total": 0},
                 dict(base, sale_id="1310", status="Return", original_sale_id="1250"),
                 dict(base, sale_id="13010", receipt_no="POS 13010", status="Sale")]
        r = pos.ingest_sales(key, {"store_id": "FK-CMB-01", "terminal_id": "T1",
                                   "sent_at": "2026-12-12T12:01:00+05:30", "sales": sales})
        self.assertEqual(len(r["accepted"]), 6, r)

    def test_invoice_ref(self):
        import portal
        f = portal.invoice_ref
        self.assertEqual(f("1201", "Sale"), {"invoice_id": "1201", "kind": "", "original": ""})
        self.assertEqual(f("1201-void", "Void", "1201"),
                         {"invoice_id": "1201", "kind": "Void", "original": "1201"})
        self.assertEqual(f("1201-RET", "Return"),
                         {"invoice_id": "1201", "kind": "Return", "original": "1201"})
        self.assertEqual(f("1310", "Return", "1250"),
                         {"invoice_id": "1310", "kind": "Return", "original": "1250"})
        q = portal.invoice_query
        for typed in ("1301", "POS 1301", "pos1301", "#1301", " 1301-void ", "Receipt: 1301"):
            self.assertEqual(q(typed), "1301", typed)
        self.assertIsNone(q("drop table;"))

    def test_search_finds_sale_and_its_void_or_return_only(self):
        import portal
        ids = sorted(s["sale_id"] for s in portal.search_pos_sales("POS 1301"))
        self.assertEqual(ids, ["1301", "1301-ret"])                  # not 13010
        ids = sorted(s["sale_id"] for s in portal.search_pos_sales("1302"))
        self.assertEqual(ids, ["1302", "1302-void"])
        self.assertEqual([s["sale_id"] for s in portal.search_pos_sales("1250")], ["1310"])
        self.assertEqual(portal.search_pos_sales("9999"), [])

    def test_tills_page_columns_and_search(self):
        import portal
        page = portal.tills_page()
        self.assertIn("<th>Invoice ID</th>\n  <th>Business date</th><th>Time</th>", page)
        self.assertNotIn("<th>Original invoice</th>", page)
        self.assertIn("(<a href='/tills/sale?uid=FK-CMB-01%3AT1%3A1250'>1250</a>)", page)
        self.assertIn("<td>Sat 2026-12-12</td><td>11:00:00</td>", page)
        self.assertIn("Sat 2026-12-12 subtotal: 2 sales, 2 returns</td><td class='r'>0.00", page)
        self.assertNotIn("<span class='pill off'>Void</span>", page)  # hidden by default
        self.assertNotIn("1302</a>", page)
        self.assertIn("2 voided record(s) hidden among the latest 50", page)
        self.assertIn("1301</a>", page)
        page = portal.tills_page(show_voided=True)
        self.assertIn("<span class='pill off'>Void</span>", page)
        self.assertIn("name='voided' value='1' checked", page)
        self.assertNotIn(">1302-void<", page)                         # base number shown
        found = portal.tills_page("POS 1302")
        self.assertIn("0 record(s) for invoice <b>1302</b>", found)
        self.assertIn("2 voided record(s) hidden", found)
        found = portal.tills_page("POS 1302", show_voided=True)
        self.assertIn("2 record(s) for invoice <b>1302</b>", found)
        self.assertIn("<input type='hidden' name='voided' value='1'>", found)
        self.assertNotIn("http-equiv='refresh'", found)               # no auto-refresh on search
        self.assertIn("not an invoice number", portal.tills_page("<script>"))
        self.assertNotIn("<script>'", portal.tills_page("<script>"))
        sp = portal.sale_page(self.pos.sale_uid("FK-CMB-01", "T1", "1302-void"))
        self.assertIn("Invoice 1302", sp)
        self.assertIn("Till record</th><td>1302-void", sp)


class PosPurgeTest(unittest.TestCase):
    def setUp(self):
        _reset()
        import pos
        self.pos = pos
        it = [{"sku": "FK-HM-WB-10", "name": "Wash Bar", "qty": 1, "unit_price": 1500.0,
               "line_total": 1500.0}]

        def sale(sid, day, **kw):
            return dict({"sale_id": sid, "status": "Sale", "business_date": day,
                         "sale_time": f"{day}T11:00:00+05:30", "tax_total": 228.81,
                         "total": 1500.0, "items": it,
                         "payments": [{"method": "Cash", "amount": 1500.0}]}, **kw)
        for term in ("T1", "T2"):
            key = "Bearer " + pos.create_key("FK-CMB-01", term)
            pos.ingest_sales(key, {"store_id": "FK-CMB-01", "terminal_id": term,
                                   "sent_at": "2026-12-17T10:00:00+05:30",
                                   "sales": [sale("100", "2026-12-15"),
                                             sale("101", "2026-12-16"),
                                             sale("101-ret", "2026-12-16", status="Return",
                                                  original_sale_id="101"),
                                             sale("200", "2026-12-17")]})
            setattr(self, "key_" + term, key)
        con = db.connect(); cur = con.cursor()
        for uid, at in (("h1", "2026-12-16T18:29:59Z"), ("h2", "2026-12-16T18:30:00Z")):
            cur.execute(f"INSERT INTO {db.T('pos_health')} (health_uid, store_id, terminal_id, "
                        f"sent_at, received_at, payload) VALUES ({db.PH},{db.PH},{db.PH},{db.PH},"
                        f"{db.PH},{db.PH})", [uid, "FK-CMB-01", "T1", at, at, "{}"])
        con.commit(); con.close()
        salesdb.ingest([line("woocommerce", "W1", "FK-X", 999.0, day="2026-12-10")],
                       source="t", require_seeded=False)

    def ids(self, term):
        con = db.connect(); cur = con.cursor()
        cur.execute(f"SELECT sale_id FROM {db.T('pos_sales')} WHERE terminal_id={db.PH}", [term])
        out = sorted(r[0] for r in cur.fetchall()); con.close(); return out

    def test_cutoff_is_colombo_midnight(self):
        import pos_purge
        self.assertEqual(pos_purge.cutoff_utc("2026-12-17"), "2026-12-16T18:30:00Z")

    def test_preview_changes_nothing_then_delete_only_t1_before_cutoff(self):
        import pos_purge
        p = pos_purge.plan("FK-CMB-01", "T1", "2026-12-17")
        self.assertEqual(sorted(s["sale_id"] for s in p["sales"]), ["100", "101", "101-ret"])
        self.assertEqual((p["lines"], p["health"]), (3, 1))
        self.assertEqual(self.ids("T1"), ["100", "101", "101-ret", "200"])   # preview only
        r = pos_purge.purge("FK-CMB-01", "T1", "2026-12-17")
        self.assertEqual((r["sales"], r["lines"], r["health"]), (3, 3, 1))
        self.assertEqual(self.ids("T1"), ["200"])
        self.assertEqual(self.ids("T2"), ["100", "101", "101-ret", "200"])   # other till kept
        retail = [r for r in db.fetch_sales(channel="retail")]
        self.assertEqual(sorted((r["order_id"], r["order_date"]) for r in retail
                                if r["order_id"].startswith("FK-CMB-01:T1:")),
                         [("FK-CMB-01:T1:200", "2026-12-17")])
        self.assertEqual(len([r for r in retail if r["order_id"].startswith("FK-CMB-01:T2:")]), 4)
        self.assertEqual(total("woocommerce"), 999.0)                         # other channels kept
        con = db.connect(); cur = con.cursor()
        cur.execute(f"SELECT health_uid FROM {db.T('pos_health')}")
        self.assertEqual([r[0] for r in cur.fetchall()], ["h2"]); con.close()
        # the till still works afterwards (key kept)
        st = self.pos.whoami(self.key_T1)
        self.assertEqual(st["terminal_id"], "T1")

    def test_cli_preview_and_yes(self):
        import io, contextlib, pos_purge
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            pos_purge.main(["FK-CMB-01", "T1", "--before", "2026-12-17"])
        self.assertIn("Preview only", out.getvalue())
        self.assertEqual(len(self.ids("T1")), 4)
        with contextlib.redirect_stdout(io.StringIO()):
            pos_purge.main(["FK-CMB-01", "T1", "--before", "2026-12-17", "--yes"])
        self.assertEqual(self.ids("T1"), ["200"])


class PosCleanupPageTest(PosPurgeTest):
    def test_api_preview_then_confirm(self):
        import portal_ops, imports, pos_purge
        orig = pos_purge.colombo_today
        pos_purge.colombo_today = lambda: "2026-12-17"
        try:
            with self.assertRaises(imports.ImportError_):
                portal_ops.pos_cleanup({"store": "FK-CMB-01", "terminal": "T9", "before": "2026-12-17"})
            with self.assertRaises(imports.ImportError_):
                portal_ops.pos_cleanup({"store": "FK-CMB-01", "terminal": "T1", "before": "2026-12-18"})
            d = portal_ops.pos_cleanup({"store": "FK-CMB-01", "terminal": "T1", "before": "2026-12-17"})
            self.assertEqual((d["count"], d["lines"], d["health"]), (3, 3, 1))
            self.assertIn({"invoice_id": "101", "kind": "Return", "original": "101",
                           "business_date": "2026-12-16", "status": "Return", "total": 1500.0},
                          d["sales"])
            self.assertEqual(len(self.ids("T1")), 4)                          # preview only
            r = portal_ops.pos_cleanup({"store": "FK-CMB-01", "terminal": "T1",
                                        "before": "2026-12-17", "confirm": True})
            self.assertEqual(r["deleted"], {"sales": 3, "lines": 3, "health": 1})
            self.assertEqual(self.ids("T1"), ["200"])
            self.assertIn("FK-CMB-01 / T1", portal_ops.cleanup_page())
        finally:
            pos_purge.colombo_today = orig

    def test_route_needs_login(self):
        import pos_http
        st, hdrs, _ = pos_http._portal("GET", "/tills/cleanup", {}, {}, lambda n: b"")
        self.assertEqual((st, dict(hdrs)["Location"]), (303, "/login?next=/tills/cleanup"))


class PosPurgeByInvoiceTest(PosPurgeTest):
    def test_below_invoice_keeps_that_number_and_later(self):
        import pos_purge
        self.assertEqual([pos_purge._base_num(x) for x in ("43", "43-void", "43-RET", "A7", "")],
                         [43, 43, 43, None, None])
        p = pos_purge.plan("FK-CMB-01", "T1", below=101)
        self.assertEqual([s["sale_id"] for s in p["sales"]], ["100"])
        self.assertEqual((p["lines"], p["kept"]), (1, 3))
        r = pos_purge.purge("FK-CMB-01", "T1", below=101)
        self.assertEqual((r["sales"], r["lines"]), (1, 1))
        self.assertEqual(self.ids("T1"), ["101", "101-ret", "200"])
        self.assertEqual(self.ids("T2"), ["100", "101", "101-ret", "200"])
        r = pos_purge.purge("FK-CMB-01", "T1", below=200)          # voids/returns of 101 go too
        self.assertEqual(self.ids("T1"), ["200"])
        self.assertEqual(sorted(x["order_id"] for x in db.fetch_sales(channel="retail")
                                if x["order_id"].startswith("FK-CMB-01:T1:")),
                         ["FK-CMB-01:T1:200"])

    def test_portal_invoice_mode_and_cli(self):
        import io, contextlib, portal_ops, imports, pos_purge
        with self.assertRaises(imports.ImportError_):
            portal_ops.pos_cleanup({"store": "FK-CMB-01", "terminal": "T1", "mode": "invoice",
                                    "below": "abc"})
        d = portal_ops.pos_cleanup({"store": "FK-CMB-01", "terminal": "T1", "mode": "invoice",
                                    "below": "200"})
        self.assertEqual((d["count"], d["kept"]), (3, 1))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            pos_purge.main(["FK-CMB-01", "T1", "--below-invoice", "200"])
        self.assertIn("invoice numbers below 200", out.getvalue())
        self.assertIn("Preview only", out.getvalue())
        with contextlib.redirect_stdout(io.StringIO()):
            pos_purge.main(["FK-CMB-01", "T1", "--below-invoice", "200", "--yes"])
        self.assertEqual(self.ids("T1"), ["200"])
        with self.assertRaises(ValueError):
            pos_purge.plan("FK-CMB-01", "T1")


class DayCheckTest(unittest.TestCase):
    def setUp(self):
        _reset()
        os.environ.update(FK_PORTAL_PASSWORD="correct-horse-battery", FK_ADMIN_TOKEN="admintoken123")
        import pos
        self.pos = pos
        key = "Bearer " + pos.create_key("FK-CMB-01", "T1")

        def sale(sid, total, pays, **kw):
            return dict({"sale_id": sid, "status": "Sale", "business_date": "2026-12-17",
                         "sale_time": "2026-12-17T17:00:00+05:30",
                         "tax_total": round(total * 18 / 118, 2), "total": total,
                         "items": [{"sku": "FK-X", "name": "X", "qty": 1, "unit_price": total,
                                    "line_total": total}], "payments": pays}, **kw)
        sales = [sale("44", 7800.0, [{"method": "Debit Card", "amount": 7800.0}]),
                 sale("45", 1850.0, [{"method": "debit card", "amount": 1850.0}]),
                 sale("47", 1000.0, [{"method": "Cash", "amount": 1000.0}]),
                 sale("51", 16941.6, [{"method": "Debit Card", "amount": 1941.6},
                                      {"method": "Cash", "amount": 15000.0}]),
                 sale("61", 4650.0, [{"method": "Credit Card", "amount": 4650.0}]),
                 sale("47-void", 0.0, [], status="Void", original_sale_id="47", items=[]),
                 sale("44-ret", 1000.0, [{"method": "Debit Card", "amount": 1000.0}],
                      status="Return", original_sale_id="44")]
        r = pos.ingest_sales(key, {"store_id": "FK-CMB-01", "terminal_id": "T1",
                                   "sent_at": "2026-12-17T19:10:00+05:30", "sales": sales})
        self.r = r

    def test_card_types_accepted_without_warnings(self):
        methods = [w for w in self.r.get("warnings", []) if "method" in json.dumps(w)]
        self.assertEqual(methods, [])
        con = db.connect(); cur = con.cursor()
        cur.execute(f"SELECT payments FROM {db.T('pos_sales')} WHERE sale_id = {db.PH}", ["45"])
        self.assertEqual(json.loads(cur.fetchone()[0])[0]["method"], "Debit Card")
        con.close()

    def test_day_check_totals_gaps_and_voids(self):
        import portal
        [t] = portal.day_check("2026-12-17")
        self.assertEqual((t["count"], t["returns"]), (4, 1))
        self.assertEqual(t["gross"], round(7800 + 1850 + 16941.6 + 4650 - 1000, 2))
        self.assertEqual(t["pay"], {"Cash": 15000.0, "Credit Card": 4650.0,
                                    "Debit Card": round(7800 + 1850 + 1941.6 - 1000, 2)})
        self.assertEqual([r["sale_id"] for r in t["voided"]], ["47"])
        self.assertEqual((t["first"], t["last"]), (44, 61))
        self.assertEqual(t["gaps"], [46, 48, 49, 50, 52, 53, 54, 55, 56, 57, 58, 59, 60])
        self.assertAlmostEqual(t["net_ex_vat"], t["gross"], delta=0.05)      # VAT kept in
        page = portal.day_page("2026-12-17")
        self.assertIn("30,241.60", page)
        self.assertIn("Voided (not counted): <b>47</b>", page)
        self.assertIn("No till records for 2026-12-01", portal.day_page("2026-12-01"))

    def test_route_needs_login(self):
        import pos_http
        st, hdrs, _ = pos_http._portal("GET", "/tills/day", {}, {}, lambda n: b"")
        self.assertEqual(st, 303)


class TillsSubtotalTest(unittest.TestCase):
    def test_one_subtotal_per_day_excluding_voids(self):
        import portal
        from datetime import datetime, timezone
        rows = [{"business_date": d, "terminal_id": "T1", "sale_id": i, "status": st,
                 "voided": v, "total": t, "warnings": [], "received_at": None, "sale_uid": "",
                 "payment": "Cash", "original_sale_id": "", "original_uid": "",
                 "receipt_no": "", "sale_time": d + "T10:00:00+05:30"}
                for d, i, st, v, t in (("2026-12-18", "70", "Sale", 0, 100.0),
                                       ("2026-12-18", "71", "Sale", 1, 50.0),
                                       ("2026-12-18", "71-void", "Void", 0, 0.0),
                                       ("2026-12-17", "60", "Sale", 0, 200.0),
                                       ("2026-12-17", "61", "Return", 0, 20.0))]
        html_ = portal._sales_rows(rows, datetime.now(timezone.utc), partial_last=True)
        self.assertEqual(html_.count("class='subtot'"), 2)
        self.assertIn("Fri 2026-12-18 subtotal: 1 sale</td><td class='r'>100.00", html_)
        self.assertIn("Thu 2026-12-17 subtotal: 1 sale, 1 return (partial: earlier records of "
                      "this day are not listed)</td><td class='r'>180.00", html_)


class WhenTest(unittest.TestCase):
    def test_colombo_clock_time(self):
        import portal
        from datetime import datetime, timezone
        now = datetime(2026, 12, 18, 14, 0, tzinfo=timezone.utc)          # 19:30 Colombo
        self.assertEqual(portal._when("2026-12-18T13:38:00Z", now),
                         "19:08<br><span class='hint'>22 min ago</span>")
        self.assertTrue(portal._when("2026-12-16T13:38:00Z", now).startswith("Wed 2026-12-16 19:08"))
        self.assertEqual(portal._when(None, now), "never")
