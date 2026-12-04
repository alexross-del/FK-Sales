"""
HTTP layer for the portal: one dependency-free WSGI app that routes /api/pos/*.

Vercel runs it via app.py at the repo root (its default Python entrypoint).
Locally, pipeline/pos_devserver.py serves the same app. Errors map to JSON
{"ok": false, "error": ...} with the status codes in docs/POS_API.md.
Request bodies are never logged (they are sales data).
"""

from __future__ import annotations

import hmac
import json
import os
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import pos  # noqa: E402

_REASONS = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
            404: "Not Found", 405: "Method Not Allowed", 413: "Payload Too Large",
            415: "Unsupported Media Type", 503: "Service Unavailable"}


def check_admin(headers) -> None:
    """Portal-side (read) endpoints: Authorization: Bearer <FK_ADMIN_TOKEN>."""
    token = os.environ.get("FK_ADMIN_TOKEN", "")
    got = (headers.get("Authorization") or "").removeprefix("Bearer ").strip()
    if not token or not hmac.compare_digest(got, token):
        raise pos.ApiError(401, "admin token required")


def _status(headers, _body):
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
    if path == "/" and method == "GET":
        return 200, {"ok": True, "service": "fk-sales-portal",
                     "endpoints": sorted(ROUTES)}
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


def app(environ, start_response):
    path = environ.get("PATH_INFO") or "/"
    if not path.startswith("/api/"):   # some hosts pass the rewritten path
        for k in ("RAW_URI", "REQUEST_URI", "HTTP_X_FORWARDED_URI"):
            if str(environ.get(k, "")).startswith("/api/"):
                path = environ[k]
                break
    status, obj = handle(environ.get("REQUEST_METHOD", "GET").upper(),
                         path, _Headers(environ),
                         lambda n: environ["wsgi.input"].read(n))
    data = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    start_response(f"{status} {_REASONS.get(status, '')}".strip(),
                   [("Content-Type", "application/json"), ("Cache-Control", "no-store"),
                    ("Content-Length", str(len(data)))])
    return [data]
