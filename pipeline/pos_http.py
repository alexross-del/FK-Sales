"""
HTTP layer for the portal: one dependency-free WSGI app.

    /api/pos/*                till API (JSON, per-till keys), see docs/POS_API.md
    /api                      service check (JSON)
    /, /tills, /login, /logout  browser pages behind a password (pipeline/portal.py)
    /imports, /invoices, /portal/api/*  imports, syncs, invoicing (pipeline/portal_ops.py)

Vercel runs it via app.py at the repo root (its default Python entrypoint).
Locally, pipeline/pos_devserver.py serves the same app. Errors map to JSON
{"ok": false, "error": ...} with the status codes in docs/POS_API.md.
Request bodies are never logged (they are sales data).
"""

from __future__ import annotations

import hmac
import html
import json
import os
import re
import sys
import traceback
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import db  # noqa: E402
import pos  # noqa: E402
import portal  # noqa: E402

_REASONS = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
            404: "Not Found", 405: "Method Not Allowed", 413: "Payload Too Large",
            415: "Unsupported Media Type", 503: "Service Unavailable",
            204: "No Content", 303: "See Other"}


def check_admin(headers) -> None:
    """Portal-side (read) endpoints: Authorization: Bearer <FK_ADMIN_TOKEN>."""
    token = os.environ.get("FK_ADMIN_TOKEN", "")
    got = (headers.get("Authorization") or "").removeprefix("Bearer ").strip()
    if not token or not hmac.compare_digest(got, token):
        raise pos.ApiError(401, "admin token required")


def _status(headers, _body):
    if not portal.session_from(headers):
        check_admin(headers)
    return {"ok": True, "terminals": pos.terminal_status()}


# path -> {method: fn(headers, body)}
ROUTES = {
    "/api/pos/sales": {"POST": lambda h, b: pos.ingest_sales(h.get("Authorization"), b)},
    "/api/pos/reconcile": {"POST": lambda h, b: pos.reconcile(h.get("Authorization"), b)},
    "/api/pos/health": {"GET": lambda h, _b: pos.whoami(h.get("Authorization")),
                        "POST": lambda h, b: pos.record_health(h.get("Authorization"), b)},
    "/api/pos/status": {"GET": _status},
}


def handle(method: str, path: str, headers: dict, read_body) -> tuple:
    """Framework-free core: returns (status, json_obj)."""
    path = path.split("?")[0].rstrip("/") or "/"
    if path == "/api" and method == "GET":
        return 200, {"ok": True, "service": "fk-sales-portal",
                     "endpoints": sorted(list(ROUTES) + ["/api/woo/webhook"])}
    if path in ("/api/cron/daily-sync", "/api/cron/woo-sync"):
        # Vercel Cron: GET with "Authorization: Bearer $CRON_SECRET". Website and Daraz
        # run independently, so one failing does not stop the other.
        secret = os.environ.get("CRON_SECRET", "")
        got = (headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        if not secret or not hmac.compare_digest(got, secret):
            return 401, {"ok": False, "error": "unauthorised"}
        import imports
        out = {}
        jobs = [("woocommerce", lambda: imports.sync_woocommerce(days=14, source="daily sync"))]
        if imports.daraz_status().get("authorised"):
            jobs.append(("daraz", lambda: imports.sync_daraz(source="daily sync")))
        for name, job in jobs:
            try:
                r = job()
                out[name] = {k: r[k] for k in ("ok", "orders", "added", "replaced", "skipped")}
            except imports.ImportError_ as e:
                out[name] = {"ok": False, "error": str(e)}
            except Exception:
                traceback.print_exc()
                out[name] = {"ok": False, "error": "temporary server error"}
        return 200, {"ok": all(v.get("ok") for v in out.values()), **out}
    if path == "/api/woo/webhook":
        if method != "POST":
            return 405, {"ok": False, "error": "method not allowed"}
        n = int(headers.get("Content-Length") or 0)
        if n > pos.MAX_BODY_BYTES:
            return 413, {"ok": False, "error": "body too large"}
        try:
            import imports
            return imports.woo_webhook(headers, read_body(n) if n else b"")
        except Exception:
            traceback.print_exc()   # WooCommerce retries failed deliveries
            return 503, {"ok": False, "error": "temporary server error, retry later"}
    route = ROUTES.get(path)
    if route is None:
        return 404, {"ok": False, "error": "not found", "path": path}
    fn = route.get(method)
    if fn is None:
        return 405, {"ok": False, "error": "method not allowed"}
    try:
        body = None
        if method == "POST":
            n = int(headers.get("Content-Length") or 0)
            if n > pos.MAX_BODY_BYTES:
                raise pos.ApiError(413, "body larger than 4 MB")
            ctype = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                raise pos.ApiError(415, "Content-Type must be application/json")
            try:
                body = json.loads(read_body(n) or b"null")
            except (ValueError, UnicodeDecodeError):
                raise pos.ApiError(400, "body is not valid JSON")
        return 200, fn(headers, body)
    except pos.ApiError as e:
        return e.status, {"ok": False, "error": e.message}
    except Exception:   # DB down etc: the till should retry later
        traceback.print_exc()
        return 503, {"ok": False, "error": "temporary server error, retry later"}


class _Headers(dict):
    """Case-insensitive header lookup built from a WSGI environ."""
    def __init__(self, environ):
        super().__init__()
        for k, v in environ.items():
            if k.startswith("HTTP_"):
                self[k[5:].replace("_", "-").lower()] = v
        for k in ("CONTENT_TYPE", "CONTENT_LENGTH"):
            if environ.get(k):
                self[k.replace("_", "-").lower()] = environ[k]

    def get(self, key, default=None):
        return super().get(key.lower(), default)


_HTML_HEADERS = [("Content-Type", "text/html; charset=utf-8"), ("Cache-Control", "no-store"),
                 ("X-Frame-Options", "DENY"), ("X-Content-Type-Options", "nosniff"),
                 ("Referrer-Policy", "same-origin")]


def _portal(method, path, query, headers, read_body):
    """Browser pages. Returns (status, extra_headers, html_or_None)."""
    if path in ICONS:
        fname, ctype = ICONS[path]
        with open(os.path.join(HERE, "assets", fname), "rb") as fh:
            return 200, [], Raw(fh.read(), ctype, cache="public, max-age=86400")
    if path not in ("/login", "/logout") and portal.session_from(headers):
        try:
            db.ensure_schema()   # new tables appear without a manual migration
            pos.ensure_lines_version()   # recalculates till figures after a formula change
        except Exception:
            traceback.print_exc()
    if path == "/login":
        if method == "POST":
            n = min(int(headers.get("Content-Length") or 0), 10_000)
            form = portal.parse_form(read_body(n))
            nxt = portal.safe_next(form.get("next", "/"))
            if portal.check_password(form.get("password", "")):
                return 303, [portal.set_cookie_header(portal.make_cookie()),
                             ("Location", nxt)], None
            return 401, [], portal.login_page("Incorrect password.", nxt)
        return 200, [], portal.login_page(next_path=query.get("next", "/"))
    if path == "/logout" and method == "POST":
        return 303, [portal.set_cookie_header("", 0), ("Location", "/login")], None
    if path.startswith("/portal/api/"):
        return _portal_api(method, path, query, headers, read_body)
    if path == "/invoices/pdf" and method == "GET":
        if not portal.session_from(headers):
            return 303, [("Location", "/login?next=/invoices")], None
        import portal_ops
        fkb = query.get("fkb", "")
        pdf = portal_ops.invoice_pdf(fkb) if re.fullmatch(r"FKB\d{5}", fkb) else None
        if pdf is None:
            return 404, [], portal._page("Not found", "<div class='box'><h1>No PDF</h1>"
                                         "<p>That invoice has no stored details.</p></div>")
        return 200, [("Content-Disposition", f'attachment; filename="{fkb}.pdf"')], \
            Raw(pdf, "application/pdf")
    if path == "/daraz/callback" and method == "GET":
        code = query.get("code", "")
        if not portal.session_from(headers):
            import urllib.parse
            nxt = "/daraz/callback?" + urllib.parse.urlencode({"code": code})
            return 303, [("Location", "/login?" + urllib.parse.urlencode({"next": nxt}))], None
        import imports
        try:
            imports.daraz_exchange_code(code)
            msg, ok = "Daraz is authorised. You can now use Sync Daraz orders.", True
        except imports.ImportError_ as e:
            msg, ok = str(e), False
        except Exception:
            traceback.print_exc()
            msg, ok = "Temporary server error; try the authorisation link again.", False
        return (200 if ok else 400), [], portal._page(
            "Daraz", f"<div class='box'><h1>{'Daraz connected' if ok else 'Daraz not connected'}"
            f"</h1><p>{html.escape(msg)}</p><p><a href='/imports'>Back to Imports</a></p></div>")
    if path == "/tills/day" and method == "GET":
        if not portal.session_from(headers):
            return 303, [("Location", "/login?next=/tills/day")], None
        return 200, [], portal.day_page(query.get("date", ""))
    if path == "/tills/cleanup" and method == "GET":
        if not portal.session_from(headers):
            return 303, [("Location", "/login?next=/tills/cleanup")], None
        import portal_ops
        return 200, [], portal_ops.cleanup_page()
    if path == "/tills/sale" and method == "GET":
        if not portal.session_from(headers):
            return 303, [("Location", "/login?next=/tills")], None
        page = portal.sale_page(query.get("uid", "")[:200])
        if page is None:
            return 404, [], portal._page("Not found", "<div class='box'><h1>Sale not found</h1>"
                                         "<p><a href='/tills'>Back to Tills</a></p></div>")
        return 200, [], page
    if path in ("/", "/tills", "/imports", "/invoices", "/website") and method == "GET":
        if not portal.session_from(headers):
            loc = "/login" + ("" if path == "/" else "?next=" + path)
            return 303, [("Location", loc)], None
        try:
            if path == "/":
                page = portal.dashboard_page()
            elif path == "/tills":
                page = portal.tills_page(query.get("q", ""), query.get("voided") == "1")
            else:
                import portal_ops
                if path == "/website":
                    import portal_website
                    page = portal_website.website_page()
                else:
                    page = (portal_ops.imports_page() if path == "/imports"
                            else portal_ops.invoices_page())
        except Exception:
            traceback.print_exc()
            return 503, [], portal._page("Unavailable", "<div class='box'><h1>Temporarily "
                                         "unavailable</h1><p>The database could not be "
                                         "reached. Try again shortly.</p></div>")
        return 200, [], page
    return 404, [], portal._page("Not found", "<div class='box'><h1>Not found</h1>"
                                 "<p><a href='/'>Go to the dashboard</a></p></div>")


class Raw:
    """A non-HTML response body from _portal (JSON, PDF, icons)."""
    def __init__(self, data: bytes, ctype: str, cache: str = "no-store"):
        self.data, self.ctype, self.cache = data, ctype, cache


# browser tab icons, served without login (pipeline/assets/)
ICONS = {"/favicon.ico": ("favicon.ico", "image/x-icon"),
         "/favicon.svg": ("favicon.svg", "image/svg+xml"),
         "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png")}


MAX_UPLOAD = 4 * 1024 * 1024 + 4096


def _json(status, obj):
    return status, [], Raw(json.dumps(obj, separators=(",", ":")).encode("utf-8"),
                           "application/json")


def _portal_api(method, path, query, headers, read_body):
    """JSON actions for the Imports / Invoices pages (session + custom header)."""
    import imports
    import invoicing
    import portal_ops
    import salesdb
    if not portal.session_from(headers):
        return _json(401, {"ok": False, "error": "Signed out. Sign in again."})
    if method == "POST" and headers.get("X-FK-Portal") != "1":
        return _json(403, {"ok": False, "error": "missing X-FK-Portal header"})
    n = int(headers.get("Content-Length") or 0)
    if n > MAX_UPLOAD:
        return _json(413, {"ok": False, "error": "The file is larger than 4 MB."})
    raw = read_body(n) if (method == "POST" and n) else b""
    body_json = None
    ctype = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if ctype == "application/json":
        try:
            body_json = json.loads(raw or b"null")
        except (ValueError, UnicodeDecodeError):
            return _json(400, {"ok": False, "error": "body is not valid JSON"})
    try:
        return _json(200, portal_ops.api(method, path, query, body_json, raw))
    except LookupError:
        return _json(404, {"ok": False, "error": "not found"})
    except (imports.ImportError_, salesdb.NotSeeded, invoicing.CounterMissing) as e:
        return _json(400, {"ok": False, "error": str(e)})
    except Exception:
        traceback.print_exc()
        return _json(500, {"ok": False, "error": "Server error; nothing was changed if this "
                                                 "was an import. Try again."})


def app(environ, start_response):
    path = environ.get("PATH_INFO") or "/"
    if not path.startswith("/api/"):   # some hosts pass the rewritten path
        for k in ("RAW_URI", "REQUEST_URI", "HTTP_X_FORWARDED_URI"):
            if str(environ.get(k, "")).startswith("/api/"):
                path = environ[k]
                break
    query = environ.get("QUERY_STRING", "")
    if "?" in path:
        path, query = path.split("?", 1)
    method = environ.get("REQUEST_METHOD", "GET").upper()
    headers = _Headers(environ)
    read_body = lambda n: environ["wsgi.input"].read(n)  # noqa: E731
    clean = path.rstrip("/") or "/"

    if clean == "/api" or clean.startswith("/api/"):
        status, obj = handle(method, clean, headers, read_body)
        data = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        hdrs = [("Content-Type", "application/json"), ("Cache-Control", "no-store")]
    else:
        q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
        status, extra, page = _portal(method, clean, q, headers, read_body)
        if isinstance(page, Raw):
            data = page.data
            hdrs = [("Content-Type", page.ctype), ("Cache-Control", page.cache),
                    ("X-Content-Type-Options", "nosniff")] + extra
        else:
            data = (page or "").encode("utf-8")
            hdrs = (_HTML_HEADERS if page is not None
                    else [("Cache-Control", "no-store")]) + extra
    start_response(f"{status} {_REASONS.get(status, '')}".strip(),
                   hdrs + [("Content-Length", str(len(data)))])
    return [data]
