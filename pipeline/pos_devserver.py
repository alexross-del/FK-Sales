"""
Local stand-in for Vercel: serves the /api/pos/* functions on one port so the
till script can be tested against a laptop before the portal is deployed.

    py pipeline/pos_devserver.py            # http://127.0.0.1:8770
"""

from __future__ import annotations

import importlib.util
import os
import sys
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
API = os.path.join(os.path.dirname(HERE), "api", "pos")
sys.path.insert(0, HERE)
import envfile  # noqa: E402
envfile.load()
import db  # noqa: E402


def _load(name):
    spec = importlib.util.spec_from_file_location(f"api_pos_{name}",
                                                  os.path.join(API, f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.handler


ROUTES = {f"/api/pos/{n}": _load(n) for n in ("sales", "reconcile", "health", "status")}


class Router(ROUTES["/api/pos/sales"]):
    def _route(self, method):
        h = ROUTES.get(self.path.split("?")[0])
        if not h:
            return self._send(404, {"ok": False, "error": "not found"})
        getattr(h, method)(self)

    def do_GET(self):
        self._route("do_GET")

    def do_POST(self):
        self._route("do_POST")


def main(port=None):
    db.init_schema()
    port = int(port or os.environ.get("PORT", 8770))
    srv = ThreadingHTTPServer(("127.0.0.1", port), Router)
    print(f"POS API on http://127.0.0.1:{port}/api/pos/  (Ctrl+C to stop)")
    srv.serve_forever()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)
