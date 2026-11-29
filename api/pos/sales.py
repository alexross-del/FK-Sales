import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "pipeline"))
import pos  # noqa: E402
from pos_http import make_handler  # noqa: E402

handler = make_handler(post=lambda h, body: pos.ingest_sales(h.get("Authorization"), body))
