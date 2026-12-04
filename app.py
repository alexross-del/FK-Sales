"""Vercel entrypoint: the portal's WSGI app (routes live in pipeline/pos_http.py)."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "pipeline"))
from pos_http import app as _portal_app  # noqa: E402

app = _portal_app
