"""
Local stand-in for Vercel: serves the same WSGI app on one port, so the till
script can be tested against a laptop before the portal is deployed.

    py pipeline/pos_devserver.py            # http://127.0.0.1:8770
"""

from __future__ import annotations

import os
import sys
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import envfile  # noqa: E402
envfile.load()
import db  # noqa: E402
from pos_http import app  # noqa: E402


class _Server(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _Quiet(WSGIRequestHandler):
    def log_message(self, *args):   # keep request lines out of logs
        pass


def serve(port=0):
    return make_server("127.0.0.1", int(port), app, server_class=_Server,
                       handler_class=_Quiet)


def main(port=None):
    db.init_schema()
    srv = serve(port or os.environ.get("PORT", 8770))
    print(f"POS API on http://127.0.0.1:{srv.server_port}/api/pos/  (Ctrl+C to stop)")
    srv.serve_forever()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)
