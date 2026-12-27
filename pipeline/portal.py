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
import re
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
REFRESH_SECONDS = 300          # Tills page auto-refresh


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
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
  font-family:"DM Sans",system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
  font-size:15px;line-height:1.5;-webkit-font-smoothing:antialiased}
h1,h2{font-family:"Bricolage Grotesque","Segoe UI",system-ui,sans-serif;font-weight:700;
  letter-spacing:-.02em;margin:0}
h1{font-size:34px}
h2{font-size:19px;margin:0 0 4px}
.wrap{max-width:1120px;margin:0 auto;padding:40px 24px 72px}
.brandlogo{font-family:"Bricolage Grotesque","Segoe UI",system-ui,sans-serif;font-weight:800;
  font-size:30px;letter-spacing:-.03em;line-height:1;color:var(--ink);margin:0 0 14px;
  display:inline-block;text-decoration:none}
.brandlogo .pd{color:var(--accent)}
.eyebrow{font-size:12px;letter-spacing:.18em;text-transform:uppercase;color:var(--brand2);
  font-weight:700;margin:0 0 8px}
.lead,.hint{color:var(--muted)}
.lead{margin:6px 0 0}
.hint{font-size:12.5px;margin:2px 0 14px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:16px;
  padding:20px 20px 18px;box-shadow:var(--shadow);margin-top:18px;min-width:0}
.box{max-width:420px;margin:12vh auto;padding:30px;background:var(--surface);
  border:1px solid var(--line);border-radius:16px;box-shadow:var(--shadow)}
.box .brandlogo{margin-bottom:6px}
label{display:block;font-size:13px;font-weight:600;margin:18px 0 6px}
input{width:100%;padding:11px 12px;font:inherit;border:1px solid var(--line);border-radius:10px;
  background:var(--bg);color:var(--ink)}
input:focus{outline:2px solid var(--accent);outline-offset:1px}
.btn{display:inline-block;padding:8px 14px;border-radius:10px;font:600 13px "DM Sans",system-ui,
  sans-serif;cursor:pointer;text-decoration:none;border:1px solid var(--line);
  background:var(--surface);color:var(--ink)}
.btn.primary{background:var(--accent);border-color:var(--accent);color:#fff}
.box .btn{width:100%;margin-top:18px;padding:11px;font-size:15px}
.err{color:#b3261e;font-size:13px;margin-top:12px}
.scroll{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{text-align:left;padding:10px 10px;border-bottom:1px solid var(--line);vertical-align:top}
tr:last-child td{border-bottom:0}
th{font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);font-weight:600}
td.r,th.r{text-align:right;font-variant-numeric:tabular-nums}
.pill{display:inline-block;padding:2px 10px;border-radius:999px;font-size:12px;font-weight:700}
.ok{background:var(--accent-soft);color:var(--accent-2)}
.off{background:#F6DEDA;color:#9C2B1F}
.idle{background:var(--surface-2);color:var(--muted)}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]) .off{background:#3A1F22;color:#F2A69C}}
:root[data-theme="dark"] .off{background:#3A1F22;color:#F2A69C}
.findform{display:flex;gap:8px;margin:10px 0 4px;max-width:460px}
.findform input{flex:1;padding:9px 11px}
.voidtoggle{margin:6px 0 2px}
tr.subtot td{background:var(--surface-2);font-weight:700;border-bottom:2px solid var(--line)}
.voidtoggle label{display:inline-flex;align-items:center;gap:8px;margin:0;font-weight:500;
  font-size:13.5px;cursor:pointer}
.voidtoggle input{width:18px;height:18px;margin:0;accent-color:var(--accent)}
.topnav{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap}
.topnav .actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.topnav form{margin:0}
a{color:var(--accent)}
"""

# Apply the theme the dashboard's Light/Dark toggle saved (same storage key).
_THEME_JS = ("<script>try{var t=localStorage.getItem('fk-theme');"
             "if(t==='light'||t==='dark')document.documentElement.dataset.theme=t;}"
             "catch(e){}</script>")


# One tab title for every portal page, and the tab icon (served by pos_http.py).
TAB_TITLE = "FK Sales"
ICON_LINKS = ("<link rel='icon' href='/favicon.svg' type='image/svg+xml'>"
              "<link rel='icon' href='/favicon.ico' sizes='16x16 32x32 48x48'>"
              "<link rel='apple-touch-icon' href='/apple-touch-icon.png'>")


def _page(title: str, body: str, refresh_s: int = 0) -> str:
    import build_dashboard   # single source of the ForestKind fonts + colour tokens
    meta = f"<meta http-equiv='refresh' content='{int(refresh_s)}'>" if refresh_s else ""
    return (f"<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'>{meta}"
            f"<title>{TAB_TITLE}</title>{ICON_LINKS}{_THEME_JS}{build_dashboard.BRAND_HEAD}"
            f"<style>{build_dashboard.BRAND_TOKENS}{_STYLE}{MOBILE_CSS}</style></head>"
            f"<body>{body}</body></html>")


def login_page(error: str = "", next_path: str = "/") -> str:
    if not configured():
        items = "".join(f"<li>{html.escape(p)}</li>" for p in config_problems())
        return _page("FK Sales Portal", "<div class='box'><div class='brandlogo'>forestkind"
                     "<span class='pd'>.</span></div><p class='eyebrow'>Sales portal</p>"
                     f"<p>The portal is locked:</p><ul style='color:var(--muted);"
                     f"font-size:14px'>{items}</ul><p>Fix this in Vercel's environment "
                     "variables (Production), then create a new deployment. Variables "
                     "only apply to deployments built after they were saved.</p></div>")
    err = f"<div class='err'>{html.escape(error)}</div>" if error else ""
    return _page("Sign in", f"""<div class='box'>
<div class='brandlogo'>forestkind<span class='pd'>.</span></div>
<p class='eyebrow'>Sales portal</p>
<form method='post' action='/login'>
<input type='hidden' name='next' value='{html.escape(safe_next(next_path))}'>
<label for='pw'>Password</label>
<input id='pw' name='password' type='password' autocomplete='current-password' required autofocus>
<button class='btn primary' type='submit'>Sign in</button>{err}
</form></div>""")


# Phones: keep the page exactly screen-wide (no sideways drift) and stop iPhones zooming
# into text boxes, which happens when their text is under 16px and leaves the page
# scrolled sideways. Wide tables still scroll inside their own card (.scroll).
MOBILE_CSS = """
html,body{max-width:100%;overflow-x:hidden}
@supports (overflow:clip){html,body{overflow-x:clip}}
img,svg,canvas,video{max-width:100%}
.scroll{overflow-x:auto;-webkit-overflow-scrolling:touch;max-width:100%}
td.r,th.r{white-space:nowrap}
@media (max-width:700px){
  input,select,textarea{font-size:16px!important}
  .wrap{padding-left:16px!important;padding-right:16px!important}
}
"""

# The dashboard (build_dashboard.py) has no portal CSS, so the header nav brings its own.
NAV_CSS = """<style>""" + MOBILE_CSS + """
.topnav{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap}
.topnav .actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.topnav form{margin:0}
.topnav .btn{display:inline-block;padding:8px 14px;border-radius:10px;font:600 13px "DM Sans",
  system-ui,sans-serif;cursor:pointer;text-decoration:none;border:1px solid var(--line);
  background:var(--surface);color:var(--ink)}
.topnav .btn.primary{background:var(--accent);border-color:var(--accent);color:#fff}
.topnav a.brandlogo{text-decoration:none}
</style>"""


PAGES = [("/", "Dashboard"), ("/website", "Website"), ("/imports", "Imports"),
         ("/invoices", "Invoices"),
         ("/tills", "Tills")]


def topnav(active: str, eyebrow: str) -> str:
    """Header for the portal's own pages: wordmark + page links + sign out."""
    links = "".join(
        f"<a class='btn{' primary' if href == active else ''}' href='{href}'>{label}</a>"
        for href, label in PAGES)
    return (f"<div class='topnav'><div><a class='brandlogo' href='/'>forestkind"
            f"<span class='pd'>.</span></a><p class='eyebrow'>{html.escape(eyebrow)}</p></div>"
            f"<div class='actions'>{links}<form method='post' action='/logout'>"
            f"<button class='btn' type='submit'>Sign out</button></form></div></div>")


def dashboard_page(period: str | None = None) -> str:
    import build_dashboard   # imported lazily: large module, only needed here
    data = build_dashboard.aggregate(period, db.fetch_sales())
    page = build_dashboard.render_html(data)
    page = re.sub(r'<div class="brandlogo"[^>]*>forestkind<span class="pd">\.</span></div>\s*'
                  r'<p class="eyebrow">Consolidated Sales</p>',
                  lambda m: topnav("/", "Consolidated sales"), page, count=1)
    page = page.replace("</head>", NAV_CSS + "</head>", 1)
    return re.sub(r"<title>.*?</title>", f"<title>{TAB_TITLE}</title>{ICON_LINKS}", page,
                  count=1, flags=re.S)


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


def _when(ts: str | None, now: datetime) -> str:
    """Colombo clock time plus how long ago, e.g. 'Fri 2026-12-18 19:08 (12 min ago)'."""
    t = pos._parse_utc(ts)
    if not t:
        return "never"
    local = t.astimezone(pos._tz(pos.DEFAULT_TZ))
    today = now.astimezone(pos._tz(pos.DEFAULT_TZ)).date()
    stamp = local.strftime("%H:%M") if local.date() == today else local.strftime("%a %Y-%m-%d %H:%M")
    return f"{stamp}<br><span class='hint'>{_ago(ts, now)}</span>"


def _weekday(day: str) -> str:
    try:
        return datetime.strptime(day, "%Y-%m-%d").strftime("%a ") + day
    except ValueError:
        return day


def _local_time(sale_time: str) -> str:
    """HH:MM:SS as the till recorded it (the till sends its local time with offset)."""
    t = (sale_time or "")
    return t[11:19] if len(t) >= 19 else ""


def _sales_rows(sales: list, now, partial_last: bool = False) -> str:
    """Table rows grouped by business day, each day followed by a subtotal row.
    Subtotals count Sales minus Returns, leaving out voided sales and Void records."""
    out, day, tot, n_sale, n_ret = [], None, 0.0, 0, 0

    def close(last=False):
        if day is None:
            return
        note = " (partial: earlier records of this day are not listed)" if last and partial_last else ""
        bits = f"{n_sale} sale{'s' if n_sale != 1 else ''}"
        if n_ret:
            bits += f", {n_ret} return{'s' if n_ret != 1 else ''}"
        out.append(f"<tr class='subtot'><td colspan='6'>{html.escape(_weekday(day))} subtotal: "
                   f"{bits}{note}</td><td class='r'>{tot:,.2f}</td><td colspan='2'></td></tr>")

    for x in sales:
        if x["business_date"] != day:
            close()
            day, tot, n_sale, n_ret = x["business_date"], 0.0, 0, 0
        if x["status"] in ("Sale", "Return") and not x["voided"]:
            sign = -1 if x["status"] == "Return" else 1
            tot += sign * x["total"]
            if sign > 0:
                n_sale += 1
            else:
                n_ret += 1
        out.append(
            f"<tr><td>{_invoice_cell(x)}</td>"
            f"<td>{html.escape(_weekday(x['business_date']))}</td>"
            f"<td>{html.escape(_local_time(x.get('sale_time', '')))}</td>"
            f"<td>{html.escape(x['terminal_id'])}</td>"
            f"<td>{html.escape(x['status'])}{' (voided)' if x['voided'] else ''}</td>"
            f"<td>{html.escape(x['payment'])}</td>"
            f"<td class='r'>{(-x['total'] if x['status'] == 'Return' else x['total']):,.2f}</td>"
            f"<td class='r'>{len(x['warnings'])}</td><td>{_ago(x['received_at'], now)}</td></tr>")
    close(last=True)
    return "".join(out)


def _is_void_noise(s: dict) -> bool:
    """A voided sale, or the Void record that cancelled it."""
    return bool(s.get("voided")) or s.get("status") == "Void"


def tills_page(q: str = "", show_voided: bool = False) -> str:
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
            f"<span class='hint'>{html.escape(t['store_name'])}</span></td>"
            f"<td>{html.escape(t['terminal_id'])}</td><td>{state}</td>"
            f"<td>{_when(t['last_health_at'], now)}</td>"
            f"<td>{_when(t['last_sales_push_at'], now)}</td>"
            f"<td>{'<br>'.join(details) or '-'}</td></tr>")
    q = (q or "").strip()[:80]
    base = invoice_query(q) if q else None
    hidden = 0
    if q:
        sales = search_pos_sales(q)
        if not show_voided:
            hidden = sum(1 for x in sales if _is_void_noise(x))
            sales = [x for x in sales if not _is_void_noise(x)]
    elif show_voided:
        sales = _recent_pos_sales()
    else:      # the 50 latest that are not voided, so the list stays full
        sales = _pos_rows("WHERE voided = 0 AND status <> 'Void'", limit=50)
        hidden = sum(1 for x in _recent_pos_sales() if _is_void_noise(x))
    srows = _sales_rows(sales, now, partial_last=(not q and len(sales) >= 50))
    if q and not base:
        found = (f"<p class='err'>'{html.escape(q)}' is not an invoice number. Type the "
                 f"number from the receipt, for example 1201 or POS 1201.</p>")
    elif q:
        found = (f"<p class='hint'>{len(sales)} record(s) for invoice <b>{html.escape(base)}</b>"
                 f" (the sale and any voids or returns against it). "
                 f"<a href='/tills{'?voided=1' if show_voided else ''}'>Show latest instead</a></p>")
    else:
        found = ("<p class='hint'>The latest 50, by business day and time, newest first, with a "
                 "subtotal after each day. Original invoices are shown in brackets. Click an "
                 "invoice to see what was bought.</p>")
    if hidden:
        found += (f"<p class='hint'>{hidden} voided record(s) hidden"
                  f"{' among the latest 50' if not q else ''}. Tick "
                  f"<b>Show voided sales</b> to see them.</p>")
    title = "Find a sale" if q else "Latest POS transactions"
    local = now.astimezone(pos._tz(pos.DEFAULT_TZ)).strftime("%Y-%m-%d %H:%M")
    mins = REFRESH_SECONDS // 60
    body = f"""<div class='wrap'>
{topnav('/tills', 'Till status')}
<h1>Tills</h1>
<p class='lead'>Updated {local} (Colombo). This page refreshes every {mins} minutes.</p>
<div class='card'>
  <h2>Status</h2>
  <p class='hint'>A till is flagged offline when it is inside trading hours and no heartbeat
  has arrived for {pos.OFFLINE_AFTER_MIN} minutes. <a href='/tills/day'>Day check</a> &middot;
  <a href='/tills/cleanup'>Remove test data</a></p>
  <div class='scroll'><table><tr><th>Store</th><th>Till</th><th>Status</th>
  <th>Last heartbeat (Colombo)</th><th>Last sales push (Colombo)</th><th>Health</th></tr>
  {''.join(rows) or "<tr><td colspan='6'>No tills registered yet.</td></tr>"}</table></div>
</div>
<div class='card' id='sales'>
  <h2>{title}</h2>
  <form method='get' action='/tills#sales' class='findform' role='search'>
    {"<input type='hidden' name='voided' value='1'>" if show_voided else ""}
    <input name='q' value='{html.escape(q)}' placeholder='Invoice or receipt number, e.g. 1201'
      inputmode='search' autocomplete='off' aria-label='Invoice or receipt number'>
    <button class='btn primary' type='submit'>Find</button>
  </form>
  <form method='get' action='/tills#sales' class='voidtoggle'>
    {f"<input type='hidden' name='q' value='{html.escape(q)}'>" if q else ""}
    <label><input type='checkbox' name='voided' value='1' {'checked' if show_voided else ''}
      onchange='this.form.submit()'> Show voided sales</label>
    <noscript><button class='btn' type='submit'>Apply</button></noscript>
  </form>
  {found}
  <div class='scroll'><table class='saletbl'><tr><th>Invoice ID</th>
  <th>Business date</th><th>Time</th><th>Till</th><th>Status</th><th>Payment</th>
  <th class='r'>Total (LKR)</th><th class='r'>Warnings</th><th>Received</th></tr>
  {srows or f"<tr><td colspan='9'>{'No sale with that number.' if q else 'None yet.'}</td></tr>"}
  </table></div>
</div>
</div>"""
    return _page("Tills", body, refresh_s=0 if q else REFRESH_SECONDS)


def _payment_label(pays) -> str:
    methods = sorted({str(p.get("method") or "?") for p in pays or [] if p.get("amount")})
    return " + ".join(methods) or "-"


def _pos_sale(uid: str):
    import json
    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT store_id, terminal_id, sale_id, receipt_no, status, original_sale_id, "
                    f"original_uid, business_date, sale_time, employee, subtotal, discount_total, "
                    f"promotion_total, tax_total, total, items, payments, warnings, voided, "
                    f"void_reason, received_at, updated_at, sale_uid FROM {db.T('pos_sales')} "
                    f"WHERE sale_uid = {db.PH}", [uid])
        r = cur.fetchone()
        if not r:
            return None
        keys = ("store_id terminal_id sale_id receipt_no status original_sale_id original_uid "
                "business_date sale_time employee subtotal discount_total promotion_total "
                "tax_total total items payments warnings voided void_reason received_at "
                "updated_at sale_uid").split()
        d = dict(zip(keys, r))
        for k in ("items", "payments", "warnings"):
            d[k] = json.loads(d[k] or "[]")
        cur.execute(f"SELECT sale_uid, sale_id, status FROM {db.T('pos_sales')} "
                    f"WHERE original_uid = {db.PH} ORDER BY received_at", [uid])
        d["linked"] = [{"sale_uid": a, "sale_id": b, "status": c} for a, b, c in cur.fetchall()]
        return d
    finally:
        con.close()


def _qty(v) -> str:
    try:
        f = float(v)
        return str(int(f)) if f == int(f) else f"{f:g}"
    except (TypeError, ValueError):
        return html.escape(str(v))


def _money(v) -> str:
    try:
        return f"{float(v or 0):,.2f}"
    except (TypeError, ValueError):
        return html.escape(str(v))


def sale_page(uid: str):
    """One POS transaction: what was bought, how it was paid, and linked returns/voids."""
    s = _pos_sale(uid)
    if s is None:
        return None
    E = lambda v: html.escape(str(v if v is not None else ""))  # noqa: E731
    now = datetime.now(timezone.utc)
    items = "".join(
        f"<tr><td>{E(i.get('sku') or '-')}</td><td>{E(i.get('name'))}</td>"
        f"<td class='r'>{_qty(i.get('qty'))}</td><td class='r'>{_money(i.get('unit_price'))}</td>"
        f"<td class='r'>{_money(i.get('discount'))}</td>"
        f"<td class='r'>{_money(i.get('line_total'))}</td></tr>" for i in s["items"])
    pays = "".join(f"<tr><td>{E(p.get('method'))}</td><td class='r'>{_money(p.get('amount'))}"
                   f"</td></tr>" for p in s["payments"])
    status = E(s["status"]) + (" <span class='pill off'>Voided</span>" if s["voided"] else "")
    ref = invoice_ref(s["sale_id"], s["status"], s["original_sale_id"])
    facts = [("Store", s["store_id"]), ("Till", s["terminal_id"]),
             ("Invoice ID", ref["invoice_id"] + (f" ({ref['kind']})" if ref["kind"] else ""))]
    if s["sale_id"] != ref["invoice_id"]:
        facts.append(("Till record", s["sale_id"]))
    facts += [("Receipt", s["receipt_no"] or "-"), ("Business date", s["business_date"]),
             ("Time", (s["sale_time"] or "").replace("T", " ")[:19]),
             ("Staff", s["employee"] or "-")]
    fact_html = "".join(f"<tr><th>{k}</th><td>{E(v)}</td></tr>" for k, v in facts)
    fact_html += f"<tr><th>Status</th><td>{status}</td></tr>"
    if ref["original"]:
        orig = E(ref["original"])
        if s["original_uid"]:
            orig = (f"<a href='/tills/sale?uid={E(urllib.parse.quote(s['original_uid']))}'>"
                    f"{orig}</a>")
        fact_html += f"<tr><th>Original invoice</th><td>{orig}</td></tr>"
    for l in s["linked"]:
        lr = invoice_ref(l["sale_id"], l["status"])
        fact_html += (f"<tr><th>{E(lr['kind'] or l['status'])}</th><td><a href='/tills/sale?uid="
                      f"{E(urllib.parse.quote(l['sale_uid']))}'>{E(lr['invoice_id'])}</a>"
                      f"{' (' + E(l['sale_id']) + ')' if l['sale_id'] != lr['invoice_id'] else ''}"
                      f"</td></tr>")
    if s["void_reason"]:
        fact_html += f"<tr><th>Void reason</th><td>{E(s['void_reason'])}</td></tr>"
    totals = [("Items", sum(float(i.get("line_total") or 0) for i in s["items"])),
              ("Discount", s["discount_total"]), ("Promotion", s["promotion_total"]),
              ("Total (incl. VAT)", s["total"]), ("of which VAT", s["tax_total"])]
    tot_html = "".join(f"<tr><td>{k}</td><td class='r'>{_money(v)}</td></tr>" for k, v in totals)
    warn = "".join(f"<li>{E(w)}</li>" for w in s["warnings"])
    body = f"""<div class='wrap'>
{topnav('/tills', 'Till status')}
<p class='lead'><a href='/tills'>&larr; Back to Tills</a></p>
<h1>Invoice {E(ref['invoice_id'])}{(' <span class="pill ' + ('off' if ref['kind'] == 'Void' else 'idle') + '">' + ref['kind'] + '</span>') if ref['kind'] else ''}</h1>
<p class='lead'>Received {_ago(s['received_at'], now)}. Amounts in LKR, VAT inclusive.</p>
<div class='card'><h2>Items</h2><div class='scroll'><table><tr><th>SKU</th><th>Product</th>
<th class='r'>Qty</th><th class='r'>Unit price</th><th class='r'>Discount</th>
<th class='r'>Line total</th></tr>{items or "<tr><td colspan='6'>No items.</td></tr>"}
</table></div></div>
<div class='card'><h2>Payment</h2><div class='scroll'><table><tr><th>Method</th>
<th class='r'>Amount</th></tr>{pays or "<tr><td colspan='2'>No payments sent.</td></tr>"}
</table></div><div class='scroll' style='margin-top:12px'><table>{tot_html}</table></div></div>
<div class='card'><h2>Details</h2><div class='scroll'><table>{fact_html}</table></div>
{f"<h2 style='margin-top:16px'>Warnings</h2><ul>{warn}</ul>" if warn else ""}</div>
</div>"""
    return _page(TAB_TITLE, body)


# ---------------------------------------------------------------------------
# Invoice IDs. The till's sale_id is the number on the receipt ("POS 1201") and the
# mall's InvoiceId. Voids and exchanges arrive as "<n>-void" / "<n>-ret": staff see the
# base number with a Void / Return label. Use invoice_ref() wherever POS sales are
# listed (Tills, sale page, and the mall draft review screen when it is built).
# ---------------------------------------------------------------------------
_SUFFIX = re.compile(r"^(.+?)-(void|ret)$", re.I)
_QUERY_OK = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _base(sale_id: str) -> str:
    sid = (sale_id or "").strip()
    m = _SUFFIX.match(sid)
    return m.group(1) if m else sid


def invoice_ref(sale_id: str, status: str = "", original_sale_id: str = "") -> dict:
    """{'invoice_id': '1201', 'kind': 'Void'|'Return'|'', 'original': '1150'|''}"""
    sid = (sale_id or "").strip()
    m = _SUFFIX.match(sid)
    if m:
        base = m.group(1)
        kind = "Void" if m.group(2).lower() == "void" else "Return"
    else:
        base = sid
        kind = {"void": "Void", "return": "Return"}.get((status or "").strip().lower(), "")
    orig = _base(original_sale_id)
    if kind and not orig and m:
        orig = base
    return {"invoice_id": base, "kind": kind, "original": orig}


def invoice_query(q: str) -> str | None:
    """Normalise what staff type ('POS 1201', '#1201', '1201-void') to the base number."""
    t = re.sub(r"^\s*(pos|invoice|inv|receipt|no\.?|#)\s*[:#]?\s*", "", (q or "").strip(),
               flags=re.I)
    t = re.sub(r"\s+", "", t)
    t = _base(t)
    return t if _QUERY_OK.match(t) else None


def _invoice_cell(s: dict, link: bool = True) -> str:
    ref = invoice_ref(s["sale_id"], s["status"], s.get("original_sale_id", ""))
    num = html.escape(ref["invoice_id"])
    if link and s.get("sale_uid"):
        num = f"<a href='/tills/sale?uid={html.escape(urllib.parse.quote(s['sale_uid']))}'>{num}</a>"
    label = {"Void": "<span class='pill off'>Void</span>",
             "Return": "<span class='pill idle'>Return</span>"}.get(ref["kind"], "")
    orig = ""
    if ref["original"] and ref["original"] != ref["invoice_id"]:
        o = html.escape(ref["original"])
        if link and s.get("original_uid"):
            o = (f"<a href='/tills/sale?uid={html.escape(urllib.parse.quote(s['original_uid']))}'>"
                 f"{o}</a>")
        orig = f" <span class='hint' title='Original invoice'>({o})</span>"
    return f"<b>{num}</b>{orig} {label}".strip()


_POS_LIST_COLS = ("business_date, terminal_id, sale_id, status, voided, total, warnings, "
                  "received_at, sale_uid, payments, original_sale_id, original_uid, receipt_no, "
                  "sale_time")
_BY_DAY = "business_date DESC, sale_time DESC, received_at DESC"


def _pos_rows(where: str = "", args=None, limit: int = 50, order: str = _BY_DAY) -> list:
    import json
    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT {_POS_LIST_COLS} FROM {db.T('pos_sales')} {where} "
                    f"ORDER BY {order} LIMIT {int(limit)}", list(args or []))
        out = []
        for r in cur.fetchall():
            out.append({"business_date": r[0] or "", "terminal_id": r[1] or "",
                        "sale_id": r[2] or "", "status": r[3] or "", "voided": int(r[4] or 0),
                        "total": float(r[5] or 0), "warnings": json.loads(r[6] or "[]"),
                        "received_at": r[7], "sale_uid": r[8] or "",
                        "payment": _payment_label(json.loads(r[9] or "[]")),
                        "original_sale_id": r[10] or "", "original_uid": r[11] or "",
                        "receipt_no": r[12] or "", "sale_time": r[13] or ""})
        return out
    finally:
        con.close()


def day_check(day: str) -> list:
    """Per till, one business day as the till sees it: invoices, VAT-inclusive totals,
    payment split, voided records and gaps in the numbering. Matches the OSPOS sales list."""
    import json
    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT store_id, terminal_id, sale_id, status, voided, total, tax_total, "
                    f"payments, sale_uid, original_sale_id, original_uid, sale_time, warnings "
                    f"FROM {db.T('pos_sales')} WHERE business_date = {db.PH} "
                    f"ORDER BY store_id, terminal_id, sale_time", [day])
        rows = cur.fetchall()
        cur.execute(f"SELECT order_id, net_amount FROM {db.T('sales_lines')} "
                    f"WHERE channel = {db.PH} AND order_date = {db.PH}", [pos.CHANNEL, day])
        lines = cur.fetchall()
    finally:
        con.close()
    tills = {}
    for r in rows:
        t = tills.setdefault((r[0], r[1]), {"store_id": r[0], "terminal_id": r[1], "records": [],
                                           "count": 0, "returns": 0, "gross": 0.0, "vat": 0.0,
                                           "pay": {}, "voided": [], "net_ex_vat": 0.0})
        rec = {"sale_id": r[2] or "", "status": r[3] or "", "voided": int(r[4] or 0),
               "total": float(r[5] or 0), "tax": float(r[6] or 0),
               "payments": json.loads(r[7] or "[]"), "sale_uid": r[8] or "",
               "original_sale_id": r[9] or "", "original_uid": r[10] or "",
               "time": (r[11] or "")[11:19], "warnings": json.loads(r[12] or "[]")}
        rec["payment"] = _payment_label(rec["payments"])
        t["records"].append(rec)
        if rec["status"] not in ("Sale", "Return"):
            continue
        if rec["voided"]:
            t["voided"].append(rec)
            continue
        sign = -1 if rec["status"] == "Return" else 1
        t["count" if sign > 0 else "returns"] += 1
        t["gross"] += sign * rec["total"]
        t["vat"] += sign * rec["tax"]
        for p_ in rec["payments"]:
            m = str(p_.get("method") or "?")
            t["pay"][m] = t["pay"].get(m, 0.0) + sign * float(p_.get("amount") or 0)
    for oid, net in lines:
        st, _, rest = (oid or "").partition(":")
        term = rest.partition(":")[0]
        if (st, term) in tills:
            tills[(st, term)]["net_ex_vat"] += float(net or 0)
    for t in tills.values():
        nums = set()
        for rec in t["records"]:
            m = re.fullmatch(r"(\d+)(?:-(?:void|ret))?", rec["sale_id"], re.I)
            if m:
                nums.add(int(m.group(1)))
        t["first"], t["last"] = (min(nums), max(nums)) if nums else (None, None)
        t["gaps"] = [n for n in range(min(nums), max(nums)) if n not in nums] if nums else []
        for k in ("gross", "vat", "net_ex_vat"):
            t[k] = round(t[k], 2)
        t["pay"] = {k: round(v, 2) for k, v in sorted(t["pay"].items())}
    return list(tills.values())


def day_page(day: str = "") -> str:
    today = datetime.now(pos._tz(pos.DEFAULT_TZ)).strftime("%Y-%m-%d")
    day = day if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day or "") else today
    E = html.escape
    VOIDED = " <span class='pill off'>Voided</span>"
    cards = []
    for t in day_check(day):
        recs = "".join(
            f"<tr><td>{_invoice_cell(r)}</td><td>{E(r['time'])}</td>"
            f"<td>{E(r['status'])}{VOIDED if r['voided'] else ''}</td>"
            f"<td>{E(r['payment'])}</td><td class='r'>{r['total']:,.2f}</td>"
            f"<td class='r'>{len(r['warnings']) or ''}</td></tr>" for r in t["records"])
        pay = "".join(f"<tr><td>{E(m)}</td><td class='r'>{v:,.2f}</td></tr>"
                      for m, v in t["pay"].items())
        gaps = (", ".join(str(n) for n in t["gaps"][:60]) +
                (" …" if len(t["gaps"]) > 60 else "")) if t["gaps"] else "none"
        voided = ", ".join(E(invoice_ref(r["sale_id"], r["status"])["invoice_id"])
                           for r in t["voided"]) or "none"
        cards.append(f"""
<div class='card'><h2>{E(t['store_id'])} / {E(t['terminal_id'])}</h2>
  <div class='stat'><b>{t['count']}</b><span>sales</span></div>
  <div class='stat'><b>{t['returns']}</b><span>returns</span></div>
  <div class='stat'><b>{t['gross']:,.2f}</b><span>total incl. VAT (compare with OSPOS)</span></div>
  <div class='stat'><b>{t['vat']:,.2f}</b><span>of which VAT</span></div>
  <div class='stat'><b>{t['net_ex_vat']:,.2f}</b><span>net in the sales figures (dashboard)</span></div>
  <p class='hint'>Invoices {t['first'] if t['first'] is not None else '-'} to
  {t['last'] if t['last'] is not None else '-'}. Numbers with no record in the portal:
  <b>{E(gaps)}</b>. Voided (not counted): <b>{voided}</b>.</p>
  <div class='grid2'>
   <div><h3 class='h3'>By payment</h3><div class='scroll'><table>{pay or "<tr><td>-</td></tr>"}
   </table></div></div>
   <div></div>
  </div>
  <h3 class='h3'>Records</h3>
  <div class='scroll'><table><tr><th>Invoice ID</th><th>Time</th>
  <th>Status</th><th>Payment</th><th class='r'>Total (LKR)</th><th class='r'>Warnings</th></tr>
  {recs}</table></div>
</div>""")
    body = f"""<div class='wrap'>
{topnav('/tills', 'Till status')}
<p class='lead'><a href='/tills'>&larr; Back to Tills</a></p>
<h1>Day check</h1>
<p class='lead'>One business day per till, VAT inclusive like the OSPOS sales list. Voided
records are listed but not counted. Gaps are invoice numbers the portal never received
(deleted or suspended on the till, or not sent yet).</p>
<form method='get' action='/tills/day' class='findform'>
  <input type='date' name='date' value='{day}' max='{today}' aria-label='Business date'>
  <button class='btn primary' type='submit'>Show</button>
</form>
<style>.grid2{{display:grid;grid-template-columns:1fr 1fr;gap:18px}}
@media(max-width:860px){{.grid2{{grid-template-columns:1fr}}}}
.stat{{display:inline-block;margin:0 22px 10px 0}}
.stat b{{display:block;font-family:"Bricolage Grotesque",system-ui,sans-serif;font-size:22px}}
.stat span{{font-size:12px;color:var(--muted)}}
.h3{{font-size:15px;margin:14px 0 4px}}</style>
{''.join(cards) or f"<div class='card'><p>No till records for {day}.</p></div>"}
</div>"""
    return _page(TAB_TITLE, body)


def _recent_pos_sales(limit: int = 50) -> list:
    return _pos_rows(limit=limit)


def search_pos_sales(q: str, limit: int = 200) -> list:
    """Every POS record for an invoice number: the sale, its voids and returns
    ('<n>-void', '<n>-ret', or any record whose original is <n>), and receipt matches."""
    base = invoice_query(q)
    if not base:
        return []
    b = base.lower()
    ids = [b, b + "-void", b + "-ret"]
    ph = ", ".join([db.PH] * 3)
    where = (f"WHERE LOWER(sale_id) IN ({ph}) OR LOWER(original_sale_id) IN ({ph}) "
             f"OR LOWER(REPLACE(receipt_no, ' ', '')) IN ({db.PH}, {db.PH})")
    return _pos_rows(where, ids + ids + [b, "pos" + b], limit)
