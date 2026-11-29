import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "pipeline"))
import pos  # noqa: E402
from pos_http import make_handler  # noqa: E402

# GET: connectivity + key check.  POST: 15-minute heartbeat.
handler = make_handler(get=lambda h, _b: pos.whoami(h.get("Authorization")),
                       post=lambda h, body: pos.record_health(h.get("Authorization"), body))
