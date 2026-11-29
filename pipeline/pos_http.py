"""
HTTP glue for the /api/pos/* Vercel functions (and the local test server).

Each api/pos/<name>.py file is a few lines that call make_handler() with the
functions for GET/POST. Errors map to JSON {"ok": false, "error": ...} with the
status codes documented in docs/POS_API.md. Request bodies are never logged
(they are sales data).
"""

from __future__ import annotations

import hmac
import json
import os
import sys
import traceback
from http.server import BaseHTTPRequestHandler

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import pos  # noqa: E402


def check_admin(headers) -> None:
    """Portal-side (read) endpoints: Authorization: Bearer <FK_ADMIN_TOKEN>."""
    token = os.environ.get("FK_ADMIN_TOKEN", "")
    got = (headers.get("Authorization") or "").removeprefix("Bearer ").strip()
    if not token or not hmac.compare_digest(got, token):
        raise pos.ApiError(401, "admin token required")


def make_handler(get=None, post=None):
    class handler(BaseHTTPRequestHandler):
        def _send(self, status, obj):
            data = json.dumps(obj, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _run(self, fn, with_body):
            if fn is None:
                return self._send(405, {"ok": False, "error": "method not allowed"})
            try:
                body = None
                if with_body:
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > pos.MAX_BODY_BYTES:
                        raise pos.ApiError(413, "body larger than 4 MB")
                    ctype = (self.headers.get("Content-Type") or "").split(";")[0]
                    if ctype.strip().lower() != "application/json":
                        raise pos.ApiError(415, "Content-Type must be application/json")
                    try:
                        body = json.loads(self.rfile.read(n) or b"null")
                    except (ValueError, UnicodeDecodeError):
                        raise pos.ApiError(400, "body is not valid JSON")
                self._send(200, fn(self.headers, body))
            except pos.ApiError as e:
                self._send(e.status, {"ok": False, "error": e.message})
            except Exception:   # DB down etc: the till should retry later
                traceback.print_exc()
                self._send(503, {"ok": False, "error": "temporary server error, retry later"})

        def do_GET(self):
            self._run(get, False)

        def do_POST(self):
            self._run(post, True)

        def log_message(self, *args):   # keep request lines out of logs
            pass

    return handler
