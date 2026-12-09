"""
Database-backed sales store: the same double-count protection as the CSV store
in common.py, plus the SKU map, the unmapped-product queue, small settings and
an import log.

Used automatically when common.db_backend() is true (a Postgres DATABASE_URL,
or FK_STORE=db). Every import goes through ingest(), which can run as a dry run
so the portal can show exactly what will be added or replaced before anything
is written.

Dedup rules (identical to common.append_sales_lines):
  * ubereats / daraz / woocommerce rows with an order_id are handled per ORDER.
    A new order is added. An order already stored is replaced only when the
    incoming version is richer (has fees, or more line items); otherwise the
    incoming copy is skipped.
  * Everything else (Odel, rows without an order id) dedups on the full row
    signature: channel, order_id, sku, order_date, location, quantity, gross.
POS rows (channel "retail") are never touched by an import.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import sys
import uuid
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from common import (  # noqa: E402
    ORDER_ID_CHANNELS, SALES_LINES, SalesLine, normalise_incoming, num,
)
import db  # noqa: E402
from db import PH, SALE_COLS, T  # noqa: E402

PREVIEW_LIMIT = 400
SEEDED_KEY = "seeded_at"


class NotSeeded(RuntimeError):
    pass


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _map_key(channel, key):
    return f"{(channel or '').strip().lower()}\x1f{(key or '').strip().lower()}"


# ---------------------------------------------------------------------------
# Settings (JSON values)
# ---------------------------------------------------------------------------
def get_setting(key, default=None, cur=None):
    def run(c):
        c.execute(f"SELECT value FROM {T('settings')} WHERE key = {PH}", [key])
        row = c.fetchone()
        return json.loads(row[0]) if row and row[0] is not None else default
    if cur is not None:
        return run(cur)
    con = db.connect()
    try:
        return run(con.cursor())
    finally:
        con.close()


def set_setting(key, value, cur=None):
    sql = db.upsert_sql("settings", ["key", "value", "updated_at"], "key")
    args = [key, json.dumps(value), _now()]
    if cur is not None:
        cur.execute(sql, args)
        return
    con = db.connect()
    try:
        con.cursor().execute(sql, args)
        con.commit()
    finally:
        con.close()


def is_seeded() -> bool:
    return bool(get_setting(SEEDED_KEY))


# ---------------------------------------------------------------------------
# SKU map + unmapped queue
# ---------------------------------------------------------------------------
def load_sku_map() -> dict:
    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT channel, channel_key, master_sku, product_name FROM {T('sku_map')}")
        out = {}
        for ch, key, sku, name in cur.fetchall():
            out[((ch or "").strip().lower(), (key or "").strip().lower())] = {
                "channel": ch, "channel_key": key, "master_sku": sku or "",
                "product_name": name or ""}
        return out
    finally:
        con.close()


def append_sku_map(rows: list, overwrite: bool = False) -> int:
    """Insert mappings; existing keys are kept unless overwrite=True."""
    if not rows:
        return 0
    cols = ["map_key", "channel", "channel_key", "master_sku", "product_name"]
    if overwrite:
        sql = db.upsert_sql("sku_map", cols, "map_key")
    else:
        sql = (f"INSERT INTO {T('sku_map')} ({', '.join(cols)}) VALUES "
               f"({', '.join([PH] * len(cols))}) ON CONFLICT(map_key) DO NOTHING")
    vals = []
    for r in rows:
        ch, key = (r.get("channel") or "").strip(), (r.get("channel_key") or "").strip()
        if ch and key:
            vals.append([_map_key(ch, key), ch, key, (r.get("master_sku") or "").strip(),
                         (r.get("product_name") or "").strip()])
    con = db.connect()
    try:
        cur = con.cursor()
        cur.executemany(sql, vals)
        # a mapped key is no longer "unmapped"
        cur.executemany(f"DELETE FROM {T('unmapped_skus')} WHERE map_key = {PH}",
                        [[v[0]] for v in vals])
        con.commit()
        return len(vals)
    finally:
        con.close()


def record_unmapped(channel: str, items: list):
    keys = sorted({(i or "").strip() for i in items if (i or "").strip()})
    if not keys:
        return
    known = load_sku_map()
    vals = [[_map_key(channel, k), channel, k, "", _now()] for k in keys
            if (channel.lower(), k.lower()) not in known]
    if not vals:
        return
    con = db.connect()
    try:
        con.cursor().executemany(
            f"INSERT INTO {T('unmapped_skus')} (map_key, channel, channel_key, "
            f"suggested_master_sku, first_seen) VALUES ({PH}, {PH}, {PH}, {PH}, {PH}) "
            f"ON CONFLICT(map_key) DO NOTHING", vals)
        con.commit()
    finally:
        con.close()


def list_unmapped() -> list:
    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT channel, channel_key, first_seen FROM {T('unmapped_skus')} "
                    f"ORDER BY channel, channel_key")
        return [{"channel": a, "channel_key": b, "first_seen": c} for a, b, c in cur.fetchall()]
    finally:
        con.close()


def map_product(channel: str, channel_key: str, master_sku: str, product_name: str = "") -> int:
    """Map an unmapped channel product to a master SKU, and re-label the rows
    already stored under the raw key. Returns the number of rows re-labelled."""
    channel, channel_key = channel.strip(), channel_key.strip()
    master_sku = master_sku.strip().upper()
    if not (channel and channel_key and master_sku):
        raise ValueError("channel, product and master SKU are all required")
    from common import load_name_overrides
    name = product_name.strip() or load_name_overrides().get(master_sku, "")
    append_sku_map([{"channel": channel, "channel_key": channel_key,
                     "master_sku": master_sku, "product_name": name}], overwrite=True)
    con = db.connect()
    try:
        cur = con.cursor()
        sets, args = [f"sku = {PH}"], [master_sku]
        if name:
            sets.append(f"product_name = {PH}"); args.append(name)
        cur.execute(f"UPDATE {T('sales_lines')} SET {', '.join(sets)} "
                    f"WHERE channel = {PH} AND (lower(sku) = {PH} OR lower(product_name) = {PH})",
                    args + [channel, channel_key.lower(), channel_key.lower()])
        n = cur.rowcount
        con.commit()
        return n
    finally:
        con.close()


# ---------------------------------------------------------------------------
# Ingest with dedup
# ---------------------------------------------------------------------------
def _order_key(r):
    oid = (r.get("order_id") or "").strip()
    return (r["channel"], oid) if (r["channel"] in ORDER_ID_CHANNELS and oid) else None


def _f(v, places):
    try:
        return f"{float(v or 0):.{places}f}"
    except (TypeError, ValueError):
        return str(v)


def _row_key(r):
    return (r["channel"], (r.get("order_id") or "").strip(), (r.get("sku") or "").strip(),
            (r.get("order_date") or "")[:10], (r.get("location") or "").strip(),
            _f(r.get("quantity"), 4), _f(r.get("gross_amount"), 2))


def _richness(rows):
    return (1 if any(num(r.get("fees")) > 0 for r in rows) else 0, len(rows))


_EXIST_COLS = ["line_uid", "channel", "order_id", "sku", "order_date", "location",
               "quantity", "gross_amount", "fees", "net_amount"]


def _existing(cur, channels):
    if not channels:
        return []
    cur.execute(f"SELECT {', '.join(_EXIST_COLS)} FROM {T('sales_lines')} "
                f"WHERE channel IN ({', '.join([PH] * len(channels))})", list(channels))
    return [dict(zip(_EXIST_COLS, row)) for row in cur.fetchall()]


def _brief(r):
    return {"date": (r.get("order_date") or "")[:10], "sku": r.get("sku") or "",
            "product": r.get("product_name") or "", "qty": num(r.get("quantity")),
            "net": round(num(r.get("net_amount")), 2), "location": r.get("location") or ""}


def plan(cur, incoming: list) -> dict:
    """Work out what an import would do. `incoming` are normalised row dicts."""
    channels = sorted({r["channel"] for r in incoming})
    ex_groups, ex_singles = {}, set()
    for r in _existing(cur, channels):
        k = _order_key(r)
        if k:
            ex_groups.setdefault(k, []).append(r)
        else:
            ex_singles.add(_row_key(r))

    in_groups, in_singles = {}, []
    for r in incoming:
        k = _order_key(r)
        (in_groups.setdefault(k, []).append(r) if k else in_singles.append(r))

    add_rows, delete_uids, changes = [], [], []
    stats = {"rows_in": len(incoming), "added": 0, "replaced": 0, "removed": 0,
             "skipped": 0, "net_delta": 0.0}
    by_channel = {}

    def bump(ch, field, n):
        by_channel.setdefault(ch, {"added": 0, "replaced": 0, "skipped": 0, "net_delta": 0.0})
        by_channel[ch][field] += n

    for (ch, oid), rows in in_groups.items():
        old = ex_groups.get((ch, oid))
        net_new = round(sum(num(r.get("net_amount")) for r in rows), 2)
        if old is None:
            add_rows += rows
            stats["added"] += len(rows); stats["net_delta"] += net_new
            bump(ch, "added", len(rows)); bump(ch, "net_delta", net_new)
            changes.append({"action": "add", "channel": ch, "order_id": oid,
                            "rows": len(rows), "net": net_new, **_brief(rows[0])})
        elif _richness(rows) > _richness(old):
            net_old = round(sum(num(r.get("net_amount")) for r in old), 2)
            add_rows += rows
            delete_uids += [r["line_uid"] for r in old]
            stats["replaced"] += len(rows); stats["removed"] += len(old)
            stats["net_delta"] += net_new - net_old
            bump(ch, "replaced", len(rows)); bump(ch, "net_delta", net_new - net_old)
            changes.append({"action": "replace", "channel": ch, "order_id": oid,
                            "rows": len(rows), "old_rows": len(old), "net": net_new,
                            "old_net": net_old, **_brief(rows[0])})
        else:
            stats["skipped"] += len(rows); bump(ch, "skipped", len(rows))

    for r in in_singles:
        k = _row_key(r)
        if k in ex_singles:
            stats["skipped"] += 1; bump(r["channel"], "skipped", 1)
            continue
        ex_singles.add(k)
        add_rows.append(r)
        n = round(num(r.get("net_amount")), 2)
        stats["added"] += 1; stats["net_delta"] += n
        bump(r["channel"], "added", 1); bump(r["channel"], "net_delta", n)
        changes.append({"action": "add", "channel": r["channel"],
                        "order_id": r.get("order_id") or "", "rows": 1, "net": n, **_brief(r)})

    stats["net_delta"] = round(stats["net_delta"], 2)
    for v in by_channel.values():
        v["net_delta"] = round(v["net_delta"], 2)
    dates = sorted((r.get("order_date") or "")[:10] for r in incoming if r.get("order_date"))
    changes.sort(key=lambda c: (c["date"], c["channel"], c["order_id"]))
    return {**stats, "changed": stats["added"] + stats["replaced"],
            "by_channel": by_channel, "date_from": dates[0] if dates else "",
            "date_to": dates[-1] if dates else "",
            "changes": changes[:PREVIEW_LIMIT], "changes_total": len(changes),
            "_add_rows": add_rows, "_delete_uids": delete_uids}


def _assign_uids(rows):
    seen = set()
    for r in rows:
        base = db.line_uid(r)
        uid, n = base, 1
        while uid in seen:
            n += 1
            uid = f"{base}-{n}"
        seen.add(uid)
        r["line_uid"] = uid


def ingest(lines: list, source: str = "", dry_run: bool = False,
           require_seeded: bool = True) -> dict:
    """Import SalesLine objects (or row dicts) into the database with dedup.
    Returns a summary (see plan()). Nothing is written when dry_run is True."""
    incoming = normalise_incoming(lines)
    con = db.connect()
    try:
        cur = con.cursor()
        if db.IS_PG:   # one import at a time
            cur.execute("SELECT pg_advisory_xact_lock(724001)")
        if require_seeded and not get_setting(SEEDED_KEY, cur=cur):
            raise NotSeeded("The database has not been seeded with the sales history yet. "
                            "Run: py pipeline/migrate_to_db.py")
        result = plan(cur, incoming)
        add_rows, delete_uids = result.pop("_add_rows"), result.pop("_delete_uids")
        result["dry_run"] = dry_run
        if dry_run:
            con.rollback()
            return result
        if delete_uids:
            cur.executemany(f"DELETE FROM {T('sales_lines')} WHERE line_uid = {PH}",
                            [[u] for u in delete_uids])
        _assign_uids(add_rows)
        db.insert_sales_lines(cur, add_rows)
        if incoming:
            channels = sorted({r["channel"] for r in incoming})
            cur.execute(
                f"INSERT INTO {T('import_log')} (run_id, at, channel, source, rows_in, added, "
                f"replaced, removed, skipped, net_delta, date_from, date_to) VALUES "
                f"({', '.join([PH] * 12)})",
                [uuid.uuid4().hex, _now(), ",".join(channels), source[:200],
                 result["rows_in"], result["added"], result["replaced"], result["removed"],
                 result["skipped"], result["net_delta"], result["date_from"], result["date_to"]])
        con.commit()
    finally:
        con.close()
    if not dry_run and result["changed"]:
        export_csv_if_local()
    return result


def remove_order(channel: str, order_id: str, source: str) -> int:
    """Delete a stored order (e.g. cancelled or refunded after it was paid) and
    log it. Returns the number of rows removed."""
    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT COUNT(*), COALESCE(SUM(net_amount), 0) FROM {T('sales_lines')} "
                    f"WHERE channel = {PH} AND order_id = {PH}", [channel, order_id])
        n, net = cur.fetchone()
        if n:
            cur.execute(f"DELETE FROM {T('sales_lines')} WHERE channel = {PH} AND order_id = {PH}",
                        [channel, order_id])
            cur.execute(
                f"INSERT INTO {T('import_log')} (run_id, at, channel, source, rows_in, added, "
                f"replaced, removed, skipped, net_delta, date_from, date_to) VALUES "
                f"({', '.join([PH] * 12)})",
                [uuid.uuid4().hex, _now(), channel, source[:200], 0, 0, 0, int(n), 0,
                 -round(float(net), 2), "", ""])
        con.commit()
    finally:
        con.close()
    if n:
        export_csv_if_local()
    return int(n)


def log_sync(channel: str, source: str, note: dict | None = None):
    """Record a sync attempt that imported nothing (e.g. a blocked API)."""
    con = db.connect()
    try:
        con.cursor().execute(
            f"INSERT INTO {T('import_log')} (run_id, at, channel, source, rows_in, added, "
            f"replaced, removed, skipped, net_delta, date_from, date_to) VALUES "
            f"({', '.join([PH] * 12)})",
            [uuid.uuid4().hex, _now(), channel, source[:200], 0, 0, 0, 0, 0, 0, "", ""])
        con.commit()
    finally:
        con.close()


def last_imports() -> dict:
    """channel -> latest import_log row (as a dict)."""
    cols = ["at", "channel", "source", "rows_in", "added", "replaced", "skipped",
            "net_delta", "date_from", "date_to"]
    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT {', '.join(cols)} FROM {T('import_log')} ORDER BY at DESC LIMIT 500")
        out = {}
        for row in cur.fetchall():
            d = dict(zip(cols, row))
            d["net_delta"] = float(d["net_delta"] or 0)
            for ch in (d["channel"] or "").split(","):
                out.setdefault(ch, d)
        return out
    finally:
        con.close()


def channel_coverage() -> dict:
    """channel -> {rows, net, first, last} from the store."""
    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT channel, COUNT(*), COALESCE(SUM(net_amount), 0), MIN(order_date), "
                    f"MAX(order_date) FROM {T('sales_lines')} GROUP BY channel")
        return {ch: {"rows": n, "net": round(float(s), 2), "first": (lo or "")[:10],
                     "last": (hi or "")[:10]} for ch, n, s, lo, hi in cur.fetchall()}
    finally:
        con.close()


# ---------------------------------------------------------------------------
# WooCommerce payment fees (stored in settings, applied to stored rows)
# ---------------------------------------------------------------------------
def get_payment_fees() -> dict:
    return get_setting("payment_fees", {}) or {}


def apply_payment_fees(fees: dict) -> int:
    """Save the fee table and recompute fees/net on every WooCommerce row."""
    sys.path.insert(0, os.path.join(HERE, "adapters"))
    from woocommerce import normalize_payment
    fees = {k: float(v or 0) for k, v in (fees or {}).items()}
    con = db.connect()
    try:
        cur = con.cursor()
        set_setting("payment_fees", fees, cur=cur)
        cur.execute(f"SELECT line_uid, gross_amount, discount, payment_method FROM "
                    f"{T('sales_lines')} WHERE channel = {PH}", ["woocommerce"])
        updates = []
        for uid, gross, disc, pm in cur.fetchall():
            base = num(gross) - num(disc)
            fee = round(base * fees.get(normalize_payment(pm or ""), 0) / 100, 2)
            updates.append([fee, round(base - fee, 2), uid])
        cur.executemany(f"UPDATE {T('sales_lines')} SET fees = {PH}, net_amount = {PH} "
                        f"WHERE line_uid = {PH}", updates)
        con.commit()
    finally:
        con.close()
    export_csv_if_local()
    return len(updates)


# ---------------------------------------------------------------------------
# CSV export (local runs keep output/sales_lines.csv for report.py etc.)
# ---------------------------------------------------------------------------
def export_csv(path: str = SALES_LINES) -> int:
    rows = db.fetch_sales()
    header = SalesLine.header()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    rows.sort(key=lambda r: ((r.get("order_date") or ""), r["channel"], r.get("order_id") or ""))
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=header)
        w.writeheader()
        for r in rows:
            w.writerow({h: ("" if r.get(h) is None else r.get(h)) for h in header})
    os.replace(tmp, path)
    return len(rows)


def export_csv_if_local():
    """Refresh the local CSV copy, except on Vercel (read-only filesystem)."""
    if os.environ.get("VERCEL") or os.environ.get("FK_NO_CSV_EXPORT"):
        return
    try:
        export_csv()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Website order attribution (where each WooCommerce order came from)
# ---------------------------------------------------------------------------
ATTR_COLS = ["order_key", "channel", "order_id", "order_date", "status", "source_type",
             "source_group", "source_label", "utm_source", "utm_medium", "utm_campaign",
             "referrer_host", "device_type", "landing_path", "session_pages",
             "session_count", "updated_at"]


def upsert_attribution(rows: list) -> int:
    """Store attribution rows (from woocommerce.attribution). Orders without any
    attribution data never overwrite a row that has it."""
    rows = [r for r in rows or [] if r and r.get("order_id")]
    if not rows:
        return 0
    now = _now()
    con = db.connect()
    try:
        cur = con.cursor()
        sql = db.upsert_sql("order_attribution", ATTR_COLS, "order_key")
        n = 0
        for r in rows:
            key = f"{r['channel']}:{r['order_id']}"
            if r.get("source_type") == "none":
                cur.execute(f"SELECT source_type FROM {T('order_attribution')} "
                            f"WHERE order_key = {PH}", [key])
                old = cur.fetchone()
                if old and old[0] not in (None, "", "none"):
                    cur.execute(f"UPDATE {T('order_attribution')} SET status = {PH}, "
                                f"updated_at = {PH} WHERE order_key = {PH}",
                                [r.get("status", ""), now, key])
                    continue
            cur.execute(sql, [key] + [r.get(c) for c in ATTR_COLS[1:-1]] + [now])
            n += 1
        con.commit()
        return n
    finally:
        con.close()


def list_attribution(channel: str = "woocommerce") -> list:
    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT {', '.join(ATTR_COLS)} FROM {T('order_attribution')} "
                    f"WHERE channel = {PH}", [channel])
        return [dict(zip(ATTR_COLS, r)) for r in cur.fetchall()]
    finally:
        con.close()
