"""
Hosted portal pages: password login, the live dashboard, and till status.

Served by the same WSGI app as the till API (pipeline/pos_http.py):
    GET  /          dashboard, built live from the database on each request
    GET  /tills     till status: last heartbeat, last push, offline flag
    GET  /login     login form          POST /login   check password
    POST /logout    end the session

Auth (interim, until Google sign-in): one shared password in the Vercel env var
FK_PORTAL_PASSWORD (at least 12 characters, otherwise the portal stays locked).
A successful login sets an HttpOnly, Secure, SameSite=Lax cookie signed with
HMAC-SHA256. The signing key is derived from FK_ADMIN_TOKEN and the password, so
changing either one signs everybody out. Sessions last 12 hours.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import os
import time
import urllib.parse
from datetime import datetime, timezone

import db
import pos

COOKIE = "fk_session"
SESSION_SECONDS = 12 * 3600
MIN_PASSWORD = 12
FAIL_DELAY_S = 1.0


def _password() -> str:
    return os.environ.get("FK_PORTAL_PASSWORD", "")


def _key() -> bytes:
    base = os.environ.get("FK_ADMIN_TOKEN", "") + "|" + _password()
    return hashlib.sha256(("fk-portal-session|" + base).encode()).digest()


def config_problems() -> list:
    """What stops the portal unlocking (names and rules only, never values)."""
    out = []
    pw = _password()
    if not pw:
        out.append("FK_PORTAL_PASSWORD is not set for this deployment")
    elif len(pw) < MIN_PASSWORD:
        out.append(f"FK_PORTAL_PASSWORD is shorter than {MIN_PASSWORD} characters")
    if not os.environ.get("FK_ADMIN_TOKEN"):
        out.append("FK_ADMIN_TOKEN is not set for this deployment")
    return out


def configured() -> bool:
    return not config_problems()


def make_cookie(now: float | None = None) -> str:
    exp = int((now or time.time()) + SESSION_SECONDS)
    sig = hmac.new(_key(), str(exp).encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def valid_cookie(value: str, now: float | None = None) -> bool:
    if not configured() or not value or "." not in value:
        return False
    exp, sig = value.split(".", 1)
    if not exp.isdigit() or int(exp) < (now or time.time()):
        return False
    good = hmac.new(_key(), exp.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, good)


def session_from(headers) -> bool:
    raw = headers.get("Cookie") or ""
    for part in raw.split(";"):
        k, _, v = part.strip().partition("=")
        if k == COOKIE:
            return valid_cookie(v)
    return False


def check_password(given: str) -> bool:
    ok = configured() and hmac.compare_digest(given.encode(), _password().encode())
    if not ok:
        time.sleep(FAIL_DELAY_S)   # slows guessing; use a long random password
    return ok


def set_cookie_header(value: str, max_age: int = SESSION_SECONDS) -> tuple:
    return ("Set-Cookie", f"{COOKIE}={value}; Max-Age={max_age}; Path=/; "
                          f"HttpOnly; Secure; SameSite=Lax")


def parse_form(body: bytes) -> dict:
    return {k: v[0] for k, v in urllib.parse.parse_qs(body.decode("utf-8", "replace")).items()}


def safe_next(path: str) -> str:
    """Only allow local redirects after login."""
    if path.startswith("/") and not path.startswith("//") and "\\" not in path:
        return path
    return "/"


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
_STYLE = """
<link href="https://fonts.googleapis.com/css2?family=Montserrat:wght@400;600;700&display=swap" rel="stylesheet">
<style>
:root{--ink:#1d1d1b;--muted:#5f6368;--line:#dfe3ea;--bg:#f5f6fa;--card:#fff;
  --blue:#1B3F92;--blue2:#4B68AB;--green:#45AC3B;--yellow:#F8D500;--red:#c0392b}
@media (prefers-color-scheme:dark){:root{--ink:#eceff4;--muted:#a3aab8;--line:#2e3440;
  --bg:#151922;--card:#1d222d;--blue:#7d9be0;--blue2:#9fb4e8}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font-family:Montserrat,system-ui,sans-serif}
.box{max-width:420px;margin:12vh auto;padding:32px;background:var(--card);border:1px solid var(--line);
  border-radius:14px}
.wide{max-width:1100px;margin:32px auto;padding:0 16px}
h1{font-size:22px;margin:0 0 6px;color:var(--blue)}
p{color:var(--muted);font-size:14px;line-height:1.5}
label{display:block;font-size:13px;font-weight:600;margin:18px 0 6px}
input{width:100%;padding:11px 12px;font:inherit;border:1px solid var(--line);border-radius:8px;
  background:var(--bg);color:var(--ink)}
button{margin-top:18px;width:100%;padding:11px;font:inherit;font-weight:600;color:#fff;
  background:var(--blue);border:0;border-radius:8px;cursor:pointer}
.err{color:var(--red);font-size:13px;margin-top:12px}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);
  border-radius:10px;overflow:hidden;font-size:14px}
th,td{text-align:left;padding:10px 12px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
.pill{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:600}
.ok{background:#e3f4e1;color:#2a7a22}.off{background:#fbe3e0;color:var(--red)}
.idle{background:#eef0f4;color:var(--muted)}
a{color:var(--blue)}
.scroll{overflow-x:auto}
</style>"""


def _page(title: str, body: str) -> str:
    return (f"<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(title)}</title>{_STYLE}</head><body>{body}</body></html>")


def login_page(error: str = "", next_path: str = "/") -> str:
    if not configured():
        items = "".join(f"<li>{html.escape(p)}</li>" for p in config_problems())
        return _page("FK Sales Portal", "<div class='box'><h1>FK Sales Portal</h1>"
                     f"<p>The portal is locked:</p><ul style='color:var(--muted);"
                     f"font-size:14px'>{items}</ul><p>Fix this in Vercel's environment "
                     "variables (Production), then create a new deployment. Variables "
                     "only apply to deployments built after they were saved.</p></div>")
    err = f"<div class='err'>{html.escape(error)}</div>" if error else ""
    return _page("Sign in", f"""<div class='box'>
<h1>FK Sales Portal</h1><p>ForestKind consolidated sales.</p>
<form method='post' action='/login'>
<input type='hidden' name='next' value='{html.escape(safe_next(next_path))}'>
<label for='pw'>Password</label>
<input id='pw' name='password' type='password' autocomplete='current-password' required autofocus>
<button type='submit'>Sign in</button>{err}
</form></div>""")


NAV = """<div id="fk-nav" style="position:fixed;top:12px;right:16px;z-index:1000;display:flex;gap:8px;
 font:600 12px Montserrat,system-ui,sans-serif">
<a href="/tills" style="padding:7px 12px;border-radius:8px;background:#1B3F92;color:#fff;text-decoration:none">Tills</a>
<form method="post" action="/logout" style="margin:0"><button type="submit"
 style="padding:7px 12px;border-radius:8px;border:1px solid #c9cfdb;background:#fff;color:#1B3F92;font:inherit;cursor:pointer">Sign out</button></form>
</div>"""


def dashboard_page(period: str | None = None) -> str:
    import build_dashboard   # imported lazily: large module, only needed here
    data = build_dashboard.aggregate(period, db.fetch_sales())
    return build_dashboard.render_html(data, NAV)


def _ago(ts: str | None, now: datetime) -> str:
    t = pos._parse_utc(ts)
    if not t:
        return "never"
    mins = int((now - t).total_seconds() // 60)
    if mins < 1:
        return "just now"
    if mins < 120:
        return f"{mins} min ago"
    if mins < 48 * 60:
        return f"{mins // 60} h ago"
    return t.strftime("%Y-%m-%d")


def tills_page() -> str:
    now = datetime.now(timezone.utc)
    rows = []
    for t in pos.terminal_status(now):
        if t["offline"]:
            state = "<span class='pill off'>Offline</span>"
        elif not t["trading_now"]:
            state = "<span class='pill idle'>Closed</span>"
        else:
            state = "<span class='pill ok'>Online</span>"
        h = t["latest_health"] or {}
        mall = h.get("last_mall_submission") or {}
        details = []
        for label, key in (("Disk free", "disk_free_gb"), ("Printer", "printer_ok"),
                           ("Last backup OK", "last_backup_ok"), ("Version", "fkmall_version")):
            if key in h:
                v = h[key]
                v = ("yes" if v else "no") if isinstance(v, bool) else v
                details.append(f"{label}: {html.escape(str(v))}")
        if mall:
            details.append("Mall: " + html.escape(" ".join(str(mall.get(k, "")) for k in
                                                           ("business_date", "state"))))
        rows.append(
            f"<tr><td><b>{html.escape(t['store_id'])}</b><br>"
            f"<span style='color:var(--muted)'>{html.escape(t['store_name'])}</span></td>"
            f"<td>{html.escape(t['terminal_id'])}</td><td>{state}</td>"
            f"<td>{_ago(t['last_health_at'], now)}</td>"
            f"<td>{_ago(t['last_sales_push_at'], now)}</td>"
            f"<td>{'<br>'.join(details) or '-'}</td></tr>")
    sales = _recent_pos_sales()
    srows = "".join(
        f"<tr><td>{html.escape(s['business_date'])}</td><td>{html.escape(s['terminal_id'])}</td>"
        f"<td>{html.escape(s['sale_id'])}</td><td>{html.escape(s['status'])}"
        f"{' (voided)' if s['voided'] else ''}</td>"
        f"<td style='text-align:right'>{s['total']:,.2f}</td>"
        f"<td>{len(s['warnings'])}</td><td>{_ago(s['received_at'], now)}</td></tr>"
        for s in sales)
    body = f"""<div class='wide'>
<p><a href='/'>&larr; Dashboard</a></p>
<h1>Tills</h1>
<p>A till is flagged offline when it is inside trading hours and no heartbeat has arrived for
{pos.OFFLINE_AFTER_MIN} minutes.</p>
<div class='scroll'><table><tr><th>Store</th><th>Till</th><th>Status</th><th>Last heartbeat</th>
<th>Last sales push</th><th>Health</th></tr>
{''.join(rows) or "<tr><td colspan='6'>No tills registered yet.</td></tr>"}</table></div>
<h1 style='margin-top:32px'>Latest POS transactions</h1>
<div class='scroll'><table><tr><th>Business date</th><th>Till</th><th>Sale</th><th>Status</th>
<th style='text-align:right'>Total (LKR)</th><th>Warnings</th><th>Received</th></tr>
{srows or "<tr><td colspan='7'>None yet.</td></tr>"}</table></div>
</div>"""
    return _page("Tills", body)


def _recent_pos_sales(limit: int = 50) -> list:
    import json
    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT business_date, terminal_id, sale_id, status, voided, total, "
                    f"warnings, received_at FROM {db.T('pos_sales')} "
                    f"ORDER BY received_at DESC LIMIT {int(limit)}")
        out = []
        for r in cur.fetchall():
            out.append({"business_date": r[0] or "", "terminal_id": r[1] or "",
                        "sale_id": r[2] or "", "status": r[3] or "", "voided": int(r[4] or 0),
                        "total": float(r[5] or 0), "warnings": json.loads(r[6] or "[]"),
                        "received_at": r[7]})
        return out
    finally:
        con.close()
