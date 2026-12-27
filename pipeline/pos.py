"""
POS (OSPOS till) -> portal ingest.

Everything the /api/pos/* endpoints do lives here so it can be tested locally
(SQLite or Postgres) without Vercel. The HTTP layer is pipeline/pos_http.py.
The contract is documented in docs/POS_API.md; keep the two in step.

Model
-----
* pos_sales   : one row per till transaction (Sale / Return / Void), exactly as
                received, keyed by sale_uid = "<store_id>:<terminal_id>:<sale_id>".
                A resend of the same sale_id REPLACES the stored copy.
* sales_lines : the canonical store the dashboard/report read. Each Sale/Return
                item becomes one line with channel "retail" and
                order_id = sale_uid. Lines are rebuilt from pos_sales on every
                (re)send, so they can never double-count.
* Voids       : a Void record (status "Void", original_sale_id set) marks the
                original sale voided and removes its lines. If the Void arrives
                before the original, it is applied when the original arrives.
* Reconcile   : the till's nightly list for a business_date. Sales the portal
                holds but the till no longer has are voided (reason
                "reconcile:<date>"); missing/different ones are reported for
                resend.

Money: prices include VAT (18%). Payload amounts are always positive; the status
decides the sign. Canonical lines are stored ex-VAT like every other channel:
gross = line_total / 1.18, discount = allocated sale-level discount / 1.18,
tax = VAT inside the amount actually paid, net = gross - discount.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from datetime import datetime, timedelta, timezone

import db

VAT_RATE = 0.18
CHANNEL = "retail"
MAX_SALES_PER_REQUEST = 200
MAX_ITEMS_PER_SALE = 500
MAX_BODY_BYTES = 4 * 1024 * 1024
OFFLINE_AFTER_MIN = 30
TOLERANCE_LKR = 1.00                       # rounding slack for cross-checks
STATUSES = {"sale": "Sale", "sales": "Sale", "return": "Return", "void": "Void"}
PAYMENT_METHODS = {"Cash", "Card", "Credit Card", "Debit Card", "LankaQR", "Gift Card"}
_METHOD_CANON = {m.lower(): m for m in PAYMENT_METHODS}
DEFAULT_TZ = "Asia/Colombo"
DEFAULT_OPEN, DEFAULT_CLOSE = "10:00", "22:00"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")
_KEY_RE = re.compile(r"^fkpos_([0-9a-f]{12})\.([A-Za-z0-9_\-]{20,128})$")

SALE_FIELDS = ["sale_uid", "store_id", "terminal_id", "sale_id", "receipt_no",
               "status", "original_sale_id", "original_uid", "business_date",
               "sale_time", "employee", "currency", "subtotal", "discount_total",
               "promotion_total", "tax_total", "total", "items", "payments",
               "warnings", "voided", "void_reason", "source", "received_at",
               "updated_at"]


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _r2(x: float) -> float:
    return round(float(x) + 0.0, 2)


def sale_uid(store_id: str, terminal_id: str, sale_id: str) -> str:
    return f"{store_id}:{terminal_id}:{sale_id}"


# ---------------------------------------------------------------------------
# API keys
# ---------------------------------------------------------------------------
def _hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def create_key(store_id: str, terminal_id: str, label: str = "") -> str:
    """Register a till and return its API key. Only the hash is stored, so the
    key is shown once and cannot be recovered later (issue a new one instead)."""
    for v, what in ((store_id, "store_id"), (terminal_id, "terminal_id")):
        if not _ID_RE.match(v or ""):
            raise ValueError(f"invalid {what}: {v!r}")
    key_id = secrets.token_hex(6)
    secret = secrets.token_urlsafe(32)
    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(db.upsert_sql("pos_terminals",
                                  ["key_id", "store_id", "terminal_id", "key_hash",
                                   "active", "created_at", "label"], "key_id"),
                    [key_id, store_id, terminal_id, _hash_secret(secret), 1,
                     now_iso(), label])
        con.commit()
    finally:
        con.close()
    return f"fkpos_{key_id}.{secret}"


def revoke_key(key_id: str) -> int:
    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(f"UPDATE {db.T('pos_terminals')} SET active=0 WHERE key_id={db.PH}",
                    [key_id])
        con.commit()
        return cur.rowcount
    finally:
        con.close()


def authenticate(cur, auth_header: str) -> dict:
    """Bearer fkpos_<key_id>.<secret> -> {key_id, store_id, terminal_id}."""
    m = re.match(r"^Bearer\s+(\S+)$", (auth_header or "").strip())
    km = _KEY_RE.match(m.group(1)) if m else None
    if not km:
        raise ApiError(401, "missing or malformed Authorization header")
    key_id, secret = km.group(1), km.group(2)
    cur.execute(f"SELECT store_id, terminal_id, key_hash, active FROM "
                f"{db.T('pos_terminals')} WHERE key_id={db.PH}", [key_id])
    row = cur.fetchone()
    if not row or not hmac.compare_digest(row[2], _hash_secret(secret)):
        raise ApiError(401, "invalid API key")
    if not int(row[3] or 0):
        raise ApiError(401, "API key revoked")
    return {"key_id": key_id, "store_id": row[0], "terminal_id": row[1]}


def _check_identity(ident: dict, body: dict):
    if body.get("store_id") != ident["store_id"] or \
            body.get("terminal_id") != ident["terminal_id"]:
        raise ApiError(403, "store_id/terminal_id do not match this API key")


def _touch(cur, key_id: str, column: str):
    cur.execute(f"UPDATE {db.T('pos_terminals')} SET {column}={db.PH} "
                f"WHERE key_id={db.PH}", [now_iso(), key_id])


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def _num(v, field, errors, required=True, default=0.0, minimum=0.0):
    if v is None or v == "":
        if required:
            errors.append(f"{field} is required")
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        errors.append(f"{field} must be a number")
        return default
    if v < minimum:
        errors.append(f"{field} must be >= {minimum:g}")
    return float(v)


def _str(v, field, errors, required=True, maxlen=200):
    if v is None or v == "":
        if required:
            errors.append(f"{field} is required")
        return ""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        v = str(int(v)) if float(v).is_integer() else str(v)
    if not isinstance(v, str):
        errors.append(f"{field} must be a string")
        return ""
    if len(v) > maxlen:
        errors.append(f"{field} longer than {maxlen} characters")
    return v.strip()


def _parse_time(s: str):
    try:
        t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else None


def validate_sale(s: dict) -> tuple:
    """Return (clean_sale, errors, warnings). Errors reject the sale."""
    errors, warnings = [], []
    if not isinstance(s, dict):
        return None, ["sale must be a JSON object"], []
    if s.get("training") is True:
        return None, ["training-mode sales must not be sent"], []

    c = {}
    c["sale_id"] = _str(s.get("sale_id"), "sale_id", errors, maxlen=64)
    if c["sale_id"] and not _ID_RE.match(c["sale_id"]):
        errors.append("sale_id may only contain letters, digits, '.', '_' and '-'")
    status = str(s.get("status", "")).strip().lower()
    c["status"] = STATUSES.get(status, "")
    if not c["status"]:
        errors.append("status must be one of Sale, Return, Void")
    c["original_sale_id"] = _str(s.get("original_sale_id"), "original_sale_id",
                                 errors, required=c["status"] in ("Return", "Void"),
                                 maxlen=64)
    c["original_terminal_id"] = _str(s.get("original_terminal_id"),
                                     "original_terminal_id", errors, required=False,
                                     maxlen=64)
    c["receipt_no"] = _str(s.get("receipt_no"), "receipt_no", errors,
                           required=False, maxlen=64)
    c["business_date"] = _str(s.get("business_date"), "business_date", errors)
    if c["business_date"] and not _DATE_RE.match(c["business_date"]):
        errors.append("business_date must be YYYY-MM-DD")
    c["sale_time"] = _str(s.get("sale_time"), "sale_time", errors, maxlen=40)
    if c["sale_time"] and not _parse_time(c["sale_time"]):
        errors.append("sale_time must be ISO 8601 with a UTC offset, "
                      "e.g. 2026-11-29T14:05:09+05:30")
    c["employee"] = _str(s.get("employee"), "employee", errors, required=False,
                         maxlen=100)
    c["currency"] = _str(s.get("currency"), "currency", errors, required=False) or "LKR"
    if c["currency"] != "LKR":
        errors.append("currency must be LKR")

    c["discount_total"] = _num(s.get("discount_total"), "discount_total", errors,
                               required=False)
    c["promotion_total"] = _num(s.get("promotion_total"), "promotion_total", errors,
                                required=False)
    c["tax_total"] = _num(s.get("tax_total"), "tax_total", errors)
    c["total"] = _num(s.get("total"), "total", errors)

    items_in = s.get("items") if s.get("items") is not None else []
    if not isinstance(items_in, list):
        errors.append("items must be a list")
        items_in = []
    if c["status"] in ("Sale", "Return") and not items_in:
        errors.append("items must not be empty for a Sale or Return")
    if len(items_in) > MAX_ITEMS_PER_SALE:
        errors.append(f"more than {MAX_ITEMS_PER_SALE} items")
    items = []
    for n, it in enumerate(items_in, 1):
        f = f"items[{n}]"
        if not isinstance(it, dict):
            errors.append(f"{f} must be an object")
            continue
        ci = {
            "sku": _str(it.get("sku"), f + ".sku", errors, required=False, maxlen=64),
            "name": _str(it.get("name"), f + ".name", errors, maxlen=200),
            "qty": _num(it.get("qty"), f + ".qty", errors, minimum=0.0),
            "unit_price": _num(it.get("unit_price"), f + ".unit_price", errors),
            "discount": _num(it.get("discount"), f + ".discount", errors,
                             required=False),
            "line_total": _num(it.get("line_total"), f + ".line_total", errors),
        }
        if ci["qty"] == 0:
            errors.append(f"{f}.qty must be greater than 0")
        if not ci["sku"]:
            warnings.append(f"{f} has no sku")
        expect = ci["qty"] * ci["unit_price"] - ci["discount"]
        if abs(expect - ci["line_total"]) > 0.05:
            warnings.append(f"{f}.line_total {ci['line_total']:.2f} != qty*unit_price"
                            f"-discount {expect:.2f}")
        items.append(ci)
    c["items"] = items
    c["subtotal"] = _r2(sum(i["line_total"] for i in items))

    pays_in = s.get("payments") if s.get("payments") is not None else []
    if not isinstance(pays_in, list):
        errors.append("payments must be a list")
        pays_in = []
    pays = []
    for n, p in enumerate(pays_in, 1):
        f = f"payments[{n}]"
        if not isinstance(p, dict):
            errors.append(f"{f} must be an object")
            continue
        cp = {"method": _str(p.get("method"), f + ".method", errors, maxlen=40),
              "amount": _num(p.get("amount"), f + ".amount", errors)}
        if cp["method"] and cp["method"].strip().lower() in _METHOD_CANON:
            cp["method"] = _METHOD_CANON[cp["method"].strip().lower()]
        if cp["method"] and cp["method"] not in PAYMENT_METHODS:
            warnings.append(f"{f}.method '{cp['method']}' is not one of "
                            f"{', '.join(sorted(PAYMENT_METHODS))}")
        pays.append(cp)
    c["payments"] = pays

    if not errors and c["status"] in ("Sale", "Return"):
        net = c["subtotal"] - c["discount_total"] - c["promotion_total"]
        if abs(net - c["total"]) > TOLERANCE_LKR:
            warnings.append(f"total {c['total']:.2f} != sum(line_total) - "
                            f"discount_total - promotion_total {net:.2f}")
        paid = sum(p["amount"] for p in pays)
        if abs(paid - c["total"]) > TOLERANCE_LKR:
            warnings.append(f"payments sum {paid:.2f} != total {c['total']:.2f}")
        vat = c["total"] * VAT_RATE / (1 + VAT_RATE)
        if abs(vat - c["tax_total"]) > TOLERANCE_LKR:
            warnings.append(f"tax_total {c['tax_total']:.2f} != 18% VAT inside "
                            f"total {vat:.2f}")
    return c, errors, warnings


# ---------------------------------------------------------------------------
# Canonical lines
# ---------------------------------------------------------------------------
def _payment_label(pays: list) -> str:
    methods = sorted({p["method"] for p in pays if p.get("amount")})
    if not methods:
        return ""
    return methods[0] if len(methods) == 1 else "Split: " + " + ".join(methods)


# Bump when build_lines changes how figures are calculated: stored till sales are rebuilt
# once, on the next portal request (ensure_lines_version). 2 = VAT kept in (2026-12).
LINES_VERSION = 2
LINES_VERSION_KEY = "pos_lines_version"
_LINES_OK = False


def rebuild_all_lines() -> int:
    """Recalculate every till sale's rows in the sales figures from the stored till records."""
    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT sale_uid FROM {db.T('pos_sales')}")
        uids = [r[0] for r in cur.fetchall()]
        for uid in uids:
            s = _load_sale(cur, uid)
            if s:
                _rebuild_lines(cur, s)
        con.commit()
        return len(uids)
    finally:
        con.close()


def ensure_lines_version():
    global _LINES_OK
    if _LINES_OK:
        return
    import salesdb
    if int(salesdb.get_setting(LINES_VERSION_KEY, 1) or 1) < LINES_VERSION:
        n = rebuild_all_lines()
        salesdb.set_setting(LINES_VERSION_KEY, LINES_VERSION)
        salesdb.log_sync(CHANNEL, f"till figures recalculated (version {LINES_VERSION}, "
                                  f"VAT kept in): {n} till records")
    _LINES_OK = True


def build_lines(sale: dict) -> list:
    """Canonical sales_lines rows for one stored Sale/Return."""
    if sale["status"] not in ("Sale", "Return") or int(sale.get("voided") or 0):
        return []
    sign = -1.0 if sale["status"] == "Return" else 1.0
    items = sale["items"]
    subtotal = sum(i["line_total"] for i in items)
    sale_disc = float(sale["discount_total"]) + float(sale["promotion_total"])
    rows = []
    for n, it in enumerate(items, 1):
        # Figures keep VAT in, as the website and Daraz do (till prices include VAT).
        share = sale_disc * (it["line_total"] / subtotal) if subtotal else 0.0
        gross = it["line_total"]
        disc = share
        tax = 0.0
        rows.append({
            "line_uid": hashlib.sha1(f"{sale['sale_uid']}|{n}".encode()).hexdigest(),
            "channel": CHANNEL,
            "order_id": sale["sale_uid"],
            "order_date": sale["business_date"],
            "location": sale["store_id"],
            "sku": it["sku"],
            "product_name": it["name"],
            "quantity": sign * it["qty"],
            "currency": sale["currency"],
            "gross_amount": _r2(sign * gross),
            "tax": _r2(sign * tax),
            "discount": _r2(sign * disc),
            "fees": 0.0,
            "net_amount": _r2(sign * (gross - disc)),
            "order_status": sale["status"].lower(),
            "payment_method": _payment_label(sale["payments"]),
            "source_file": f"pos-{sale.get('source') or 'api'}",
            "ingested_at": sale["updated_at"],
            "terminal_id": sale["terminal_id"],
            "receipt_no": sale["receipt_no"],
            "employee": sale["employee"],
        })
    return rows


# ---------------------------------------------------------------------------
# Storage helpers
# ---------------------------------------------------------------------------
def _load_sale(cur, uid: str):
    cur.execute(f"SELECT {', '.join(SALE_FIELDS)} FROM {db.T('pos_sales')} "
                f"WHERE sale_uid={db.PH}", [uid])
    row = cur.fetchone()
    if not row:
        return None
    s = dict(zip(SALE_FIELDS, row))
    for k in ("items", "payments", "warnings"):
        s[k] = json.loads(s[k] or "[]")
    for k in ("subtotal", "discount_total", "promotion_total", "tax_total", "total"):
        s[k] = float(s[k] or 0)
    return s


def _save_sale(cur, s: dict):
    vals = []
    for k in SALE_FIELDS:
        v = s.get(k)
        if k in ("items", "payments", "warnings"):
            v = json.dumps(v or [], separators=(",", ":"))
        vals.append(v)
    cur.execute(db.upsert_sql("pos_sales", SALE_FIELDS, "sale_uid"), vals)


def _rebuild_lines(cur, s: dict):
    cur.execute(f"DELETE FROM {db.T('sales_lines')} WHERE channel={db.PH} "
                f"AND order_id={db.PH}", [CHANNEL, s["sale_uid"]])
    db.insert_sales_lines(cur, build_lines(s))


def _set_voided(cur, uid: str, voided: bool, reason: str):
    s = _load_sale(cur, uid)
    if not s:
        return False
    s["voided"] = 1 if voided else 0
    s["void_reason"] = reason if voided else ""
    s["updated_at"] = now_iso()
    _save_sale(cur, s)
    _rebuild_lines(cur, s)
    return True


def _store_one(cur, ident: dict, c: dict, warnings: list, source: str) -> dict:
    store, term = ident["store_id"], ident["terminal_id"]
    uid = sale_uid(store, term, c["sale_id"])
    orig_uid = ""
    if c["original_sale_id"]:
        orig_uid = sale_uid(store, c["original_terminal_id"] or term,
                            c["original_sale_id"])
    prev = _load_sale(cur, uid)
    ts = now_iso()
    s = {
        "sale_uid": uid, "store_id": store, "terminal_id": term,
        "sale_id": c["sale_id"], "receipt_no": c["receipt_no"],
        "status": c["status"], "original_sale_id": c["original_sale_id"],
        "original_uid": orig_uid, "business_date": c["business_date"],
        "sale_time": c["sale_time"], "employee": c["employee"],
        "currency": c["currency"], "subtotal": c["subtotal"],
        "discount_total": c["discount_total"],
        "promotion_total": c["promotion_total"], "tax_total": c["tax_total"],
        "total": c["total"], "items": c["items"], "payments": c["payments"],
        "warnings": warnings, "voided": 0, "void_reason": "", "source": source,
        "received_at": prev["received_at"] if prev else ts, "updated_at": ts,
    }
    # A Void record for this sale may have arrived first.
    cur.execute(f"SELECT sale_uid FROM {db.T('pos_sales')} WHERE original_uid={db.PH} "
                f"AND status='Void' AND voided=0", [uid])
    v = cur.fetchone()
    if v:
        s["voided"], s["void_reason"] = 1, f"void:{v[0]}"
    _save_sale(cur, s)
    _rebuild_lines(cur, s)

    # If this record itself was a Void, retire the original it points at; if it
    # used to be a Void and no longer is, restore the original.
    if c["status"] == "Void" and orig_uid:
        _set_voided(cur, orig_uid, True, f"void:{uid}")
    elif prev and prev["status"] == "Void" and prev["original_uid"]:
        o = _load_sale(cur, prev["original_uid"])
        if o and o["void_reason"] == f"void:{uid}":
            _set_voided(cur, prev["original_uid"], False, "")
    return {"sale_id": c["sale_id"], "voided": bool(s["voided"])}


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
def ingest_sales(auth_header: str, body: dict, source: str = "api") -> dict:
    if not isinstance(body, dict):
        raise ApiError(400, "body must be a JSON object")
    sales = body.get("sales")
    if not isinstance(sales, list):
        raise ApiError(400, "sales must be a list")
    if len(sales) > MAX_SALES_PER_REQUEST:
        raise ApiError(413, f"at most {MAX_SALES_PER_REQUEST} sales per request")
    con = db.connect()
    try:
        cur = con.cursor()
        ident = authenticate(cur, auth_header)
        _check_identity(ident, body)
        accepted, rejected, warned = [], [], []
        seen = set()
        for s in sales:
            c, errors, warnings = validate_sale(s)
            sid = (s.get("sale_id") if isinstance(s, dict) else None)
            sid = str(sid) if sid is not None else None
            if c and c["sale_id"] in seen:
                errors = errors + ["duplicate sale_id in this request"]
            if errors:
                rejected.append({"sale_id": sid, "errors": errors})
                continue
            seen.add(c["sale_id"])
            _store_one(cur, ident, c, warnings, source)
            accepted.append(c["sale_id"])
            if warnings:
                warned.append({"sale_id": c["sale_id"], "warnings": warnings})
        _touch(cur, ident["key_id"], "last_seen")
        con.commit()
    finally:
        con.close()
    return {"ok": True, "received_at": now_iso(), "received": len(sales),
            "accepted": accepted, "rejected": rejected, "warnings": warned}


_VOID_ID = re.compile(r"^(.+)-void$", re.I)


def reconcile(auth_header: str, body: dict) -> dict:
    if not isinstance(body, dict):
        raise ApiError(400, "body must be a JSON object")
    day = body.get("business_date")
    if not isinstance(day, str) or not _DATE_RE.match(day):
        raise ApiError(400, "business_date must be YYYY-MM-DD")
    till = body.get("sales")
    if not isinstance(till, list):
        raise ApiError(400, "sales must be a list (may be empty)")
    count = body.get("sale_count")
    if not isinstance(count, int) or count != len(till):
        raise ApiError(400, "sale_count is required and must equal len(sales)")
    allow_bulk = body.get("allow_bulk_void") is True

    till_map = {}
    for n, t in enumerate(till, 1):
        if not isinstance(t, dict) or t.get("sale_id") in (None, ""):
            raise ApiError(400, f"sales[{n}] needs sale_id, status and total")
        st = STATUSES.get(str(t.get("status", "")).lower())
        tot = t.get("total")
        if not st or isinstance(tot, bool) or not isinstance(tot, (int, float)):
            raise ApiError(400, f"sales[{n}] needs sale_id, status and total")
        orig = t.get("original_sale_id")
        till_map[str(t["sale_id"])] = {"status": st, "total": float(tot),
                                       "original": "" if orig in (None, "") else str(orig)}

    con = db.connect()
    try:
        cur = con.cursor()
        ident = authenticate(cur, auth_header)
        _check_identity(ident, body)
        cur.execute(f"SELECT sale_id, status, total, voided, void_reason, original_sale_id FROM "
                    f"{db.T('pos_sales')} WHERE store_id={db.PH} AND terminal_id={db.PH} "
                    f"AND business_date={db.PH}",
                    [ident["store_id"], ident["terminal_id"], day])
        portal = {r[0]: {"status": r[1], "total": float(r[2] or 0),
                         "voided": int(r[3] or 0), "reason": r[4] or "",
                         "original": r[5] or ""}
                  for r in cur.fetchall()}

        missing = sorted(k for k in till_map if k not in portal)
        mismatched = []
        restore = []
        for k, t in till_map.items():
            p = portal.get(k)
            if not p:
                continue
            if p["status"] != t["status"] or abs(p["total"] - t["total"]) > 0.005:
                mismatched.append({"sale_id": k, "till_status": t["status"],
                                   "till_total": t["total"],
                                   "portal_status": p["status"],
                                   "portal_total": p["total"]})
            elif p["voided"] and p["reason"].startswith("reconcile:"):
                restore.append(k)       # back on the till: undo an earlier auto-void
        extra = sorted(k for k, p in portal.items()
                       if k not in till_map and not p["voided"]
                       and p["status"] in ("Sale", "Return"))
        live = [k for k, p in portal.items() if not p["voided"]]
        held = bool(extra) and not allow_bulk and len(extra) * 2 > max(len(live), 1)
        voided = []
        if not held:
            for k in extra:
                _set_voided(cur, sale_uid(ident["store_id"], ident["terminal_id"], k),
                            True, f"reconcile:{day}")
                voided.append(k)
        for k in restore:
            _set_voided(cur, sale_uid(ident["store_id"], ident["terminal_id"], k),
                        False, "")
        _touch(cur, ident["key_id"], "last_seen")
        con.commit()

        def net(rows):
            return _r2(sum((-1 if r["status"] == "Return" else 1) * r["total"]
                           for r in rows if r["status"] in ("Sale", "Return")))
        cur = con.cursor()
        cur.execute(f"SELECT status, total FROM {db.T('pos_sales')} WHERE "
                    f"store_id={db.PH} AND terminal_id={db.PH} AND business_date={db.PH} "
                    f"AND voided=0",
                    [ident["store_id"], ident["terminal_id"], day])
        portal_net = net([{"status": r[0], "total": float(r[1] or 0)}
                          for r in cur.fetchall()])
    finally:
        con.close()
    # A Void on the till cancels its original sale (e.g. a deleted sale is sent as the Sale
    # plus "<n>-void"), so the till's net leaves both out, as the portal's does. The
    # original comes from the reconcile entry, else the "<n>-void" id, else the stored Void.
    cancelled = set()
    for k, t in till_map.items():
        if t["status"] != "Void":
            continue
        m = _VOID_ID.match(k)
        orig = t["original"] or (m.group(1) if m else "") or portal.get(k, {}).get("original", "")
        if orig:
            cancelled.add(orig)
    till_net = net([t for k, t in till_map.items() if k not in cancelled])
    return {"ok": True, "business_date": day, "till_count": len(till_map),
            "portal_count": len(portal), "missing": missing,
            "mismatched": mismatched, "voided": voided, "restored": restore,
            "voids_held": extra if held else [],
            "till_net_total": till_net, "portal_net_total": portal_net,
            "in_sync": not missing and not mismatched and not held
            and abs(till_net - portal_net) < 0.005}


def record_health(auth_header: str, body: dict) -> dict:
    if not isinstance(body, dict):
        raise ApiError(400, "body must be a JSON object")
    con = db.connect()
    try:
        cur = con.cursor()
        ident = authenticate(cur, auth_header)
        _check_identity(ident, body)
        payload = json.dumps(body, separators=(",", ":"))
        if len(payload) > 16384:
            raise ApiError(413, "health payload larger than 16 KB")
        ts = now_iso()
        uid = hashlib.sha1(f"{ident['store_id']}|{ident['terminal_id']}|"
                           f"{body.get('sent_at') or ts}".encode()).hexdigest()
        cur.execute(db.upsert_sql("pos_health", ["health_uid", "store_id", "terminal_id",
                                                 "sent_at", "received_at", "payload"],
                                  "health_uid"),
                    [uid, ident["store_id"], ident["terminal_id"],
                     str(body.get("sent_at") or ""), ts, payload])
        _touch(cur, ident["key_id"], "last_health_at")
        con.commit()
    finally:
        con.close()
    return {"ok": True, "received_at": ts}


def whoami(auth_header: str) -> dict:
    con = db.connect()
    try:
        ident = authenticate(con.cursor(), auth_header)
    finally:
        con.close()
    return {"ok": True, "store_id": ident["store_id"],
            "terminal_id": ident["terminal_id"], "server_time": now_iso()}


# ---------------------------------------------------------------------------
# Portal-side status (offline flag)
# ---------------------------------------------------------------------------
def _tz(name: str):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name or DEFAULT_TZ)
    except Exception:   # no tz database: Sri Lanka is a fixed +05:30
        return timezone(timedelta(hours=5, minutes=30))


def _in_hours(local: datetime, open_s: str, close_s: str) -> bool:
    def mins(s):
        h, m = (s or "0:0").split(":")
        return int(h) * 60 + int(m)
    cur, o, c = local.hour * 60 + local.minute, mins(open_s), mins(close_s)
    return o <= cur < c if o <= c else (cur >= o or cur < c)


def _parse_utc(s):
    if not s:
        return None
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def terminal_status(now: datetime | None = None) -> list:
    now = now or datetime.now(timezone.utc)
    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT t.store_id, t.terminal_id, t.key_id, t.active, "
                    f"t.last_seen, t.last_health_at, s.name, s.timezone, "
                    f"s.trading_open, s.trading_close FROM {db.T('pos_terminals')} t "
                    f"LEFT JOIN {db.T('stores')} s ON s.store_id = t.store_id")
        terms = cur.fetchall()
        out = []
        for (store, term, key_id, active, seen, health, name, tzname,
             t_open, t_close) in terms:
            if not int(active or 0):
                continue
            cur.execute(f"SELECT payload FROM {db.T('pos_health')} WHERE store_id={db.PH} "
                        f"AND terminal_id={db.PH} ORDER BY received_at DESC LIMIT 1",
                        [store, term])
            row = cur.fetchone()
            local = now.astimezone(_tz(tzname))
            trading = _in_hours(local, t_open or DEFAULT_OPEN, t_close or DEFAULT_CLOSE)
            last = _parse_utc(health)
            silent = last is None or (now - last) > timedelta(minutes=OFFLINE_AFTER_MIN)
            out.append({
                "store_id": store, "store_name": name or "", "terminal_id": term,
                "key_id": key_id, "last_health_at": health, "last_sales_push_at": seen,
                "trading_now": trading, "offline": bool(trading and silent),
                "latest_health": json.loads(row[0]) if row else None,
            })
        return out
    finally:
        con.close()


def upsert_store(store_id: str, name: str, channel: str = CHANNEL,
                 timezone_name: str = DEFAULT_TZ, trading_open: str = DEFAULT_OPEN,
                 trading_close: str = DEFAULT_CLOSE, address: str = ""):
    if not _ID_RE.match(store_id or ""):
        raise ValueError(f"invalid store_id: {store_id!r}")
    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(db.upsert_sql("stores", ["store_id", "name", "address", "timezone",
                                             "currency", "channel", "active",
                                             "trading_open", "trading_close"],
                                  "store_id"),
                    [store_id, name, address, timezone_name, "LKR", channel, 1,
                     trading_open, trading_close])
        con.commit()
    finally:
        con.close()
