import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "pipeline"))
import pos  # noqa: E402
from pos_http import make_handler, check_admin  # noqa: E402


def _status(headers, _body):
    check_admin(headers)
    return {"ok": True, "terminals": pos.terminal_status()}


handler = make_handler(get=_status)
