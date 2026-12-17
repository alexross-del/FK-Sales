"""
Delete test till data for one till, dated before a cut-off day.

    py pipeline/pos_purge.py FK-CMB-01 T1                 # preview only (default: before today, Colombo)
    py pipeline/pos_purge.py FK-CMB-01 T1 --yes           # delete
    py pipeline/pos_purge.py FK-CMB-01 T1 --before 2026-12-17 --yes
    py pipeline/pos_purge.py FK-CMB-01 T1 --below-invoice 44 --yes   # keep invoice 44 onwards

What goes, for that store + till only:
  * till sales, returns and voids (pos_sales) with business_date before the cut-off
  * their rows in the sales figures (sales_lines, channel "retail", order_id = sale_uid)
  * heartbeats (pos_health) received before the cut-off (00:00 Colombo time)
What stays: anything on or after the cut-off, other tills and stores, the till's key,
and every other channel. Uses DATABASE_URL from .env, like migrate_to_db.py.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import envfile  # noqa: E402
envfile.load()
os.environ.setdefault("FK_STORE", "db")
import db  # noqa: E402
import pos  # noqa: E402
import salesdb  # noqa: E402
from db import PH, T  # noqa: E402

COLOMBO = "Asia/Colombo"


def colombo_today() -> str:
    return datetime.now(pos._tz(COLOMBO)).strftime("%Y-%m-%d")


def cutoff_utc(day: str) -> str:
    """00:00 Colombo on `day`, as the UTC ISO text pos_health.received_at uses."""
    local = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=pos._tz(COLOMBO))
    return local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _base_num(sale_id: str):
    """Invoice number of a till record ('43', '43-void', '43-ret' -> 43); None if not numeric."""
    m = re.fullmatch(r"(\d+)(?:-(?:void|ret))?", (sale_id or "").strip(), re.I)
    return int(m.group(1)) if m else None


def plan(store: str, terminal: str, before: str | None = None,
         below: int | None = None) -> dict:
    """What would go: by date (business_date < before) or by invoice number (< below)."""
    if (before is None) == (below is None):
        raise ValueError("give exactly one of before / below")
    prefix = f"{store}:{terminal}:"

    def goes(sale_id, day):
        if below is not None:
            n = _base_num(sale_id)
            return n is not None and n < below
        return (day or "") < before

    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT sale_uid, business_date, sale_id, status, total, received_at FROM "
                    f"{T('pos_sales')} WHERE store_id = {PH} AND terminal_id = {PH} "
                    f"ORDER BY business_date, received_at", [store, terminal])
        rows = [dict(zip(("sale_uid", "business_date", "sale_id", "status", "total",
                          "received_at"), r)) for r in cur.fetchall()]
        sales = [r for r in rows if goes(r["sale_id"], r["business_date"])]
        kept = [r for r in rows if not goes(r["sale_id"], r["business_date"])]
        skipped = [r["sale_id"] for r in kept
                   if below is not None and _base_num(r["sale_id"]) is None]
        uids = {r["sale_uid"] for r in sales}
        known = {r["sale_uid"] for r in rows}
        cur.execute(f"SELECT order_id, order_date, net_amount FROM {T('sales_lines')} "
                    f"WHERE channel = {PH}", [pos.CHANNEL])
        lines = []
        for oid, day, net in cur.fetchall():
            oid = oid or ""
            if not oid.startswith(prefix):
                continue
            # rows of a till record that goes, or orphans (no till record) that match
            if oid in uids or (oid not in known and goes(oid[len(prefix):], day)):
                lines.append((oid, float(net or 0)))
        if before is not None:
            health_cut = cutoff_utc(before)
        else:          # heartbeats before the first record that is kept (all, if none kept)
            health_cut = min((r["received_at"] for r in kept if r["received_at"]),
                             default=pos.now_iso())
        cur.execute(f"SELECT COUNT(*) FROM {T('pos_health')} WHERE store_id = {PH} "
                    f"AND terminal_id = {PH} AND received_at < {PH}",
                    [store, terminal, health_cut])
        health = int(cur.fetchone()[0])
        return {"sales": sales, "sale_uids": sorted(uids),
                "line_ids": sorted({o for o, _ in lines}), "lines": len(lines),
                "net": round(sum(n for _, n in lines), 2), "health": health,
                "health_cut": health_cut, "kept": len(kept), "skipped_non_numeric": skipped}
    finally:
        con.close()


def purge(store: str, terminal: str, before: str | None = None,
          below: int | None = None) -> dict:
    p = plan(store, terminal, before, below)
    con = db.connect()
    try:
        cur = con.cursor()
        n_lines = n_sales = 0
        for oid in p["line_ids"]:
            cur.execute(f"DELETE FROM {T('sales_lines')} WHERE channel = {PH} "
                        f"AND order_id = {PH}", [pos.CHANNEL, oid])
            n_lines += cur.rowcount
        for uid in p["sale_uids"]:
            cur.execute(f"DELETE FROM {T('pos_sales')} WHERE sale_uid = {PH} "
                        f"AND store_id = {PH} AND terminal_id = {PH}", [uid, store, terminal])
            n_sales += cur.rowcount
        cur.execute(f"DELETE FROM {T('pos_health')} WHERE store_id = {PH} AND terminal_id = {PH} "
                    f"AND received_at < {PH}", [store, terminal, p["health_cut"]])
        n_health = cur.rowcount
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    what = f"invoices below {below}" if below is not None else f"before {before}"
    salesdb.log_sync(pos.CHANNEL, f"test data deleted: {store}/{terminal} {what}: "
                                  f"{n_sales} till records, {n_lines} sales rows, "
                                  f"{n_health} heartbeats")
    salesdb.export_csv_if_local()
    return {"sales": n_sales, "lines": n_lines, "health": n_health}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Delete test till data before a cut-off day.")
    ap.add_argument("store")
    ap.add_argument("terminal")
    ap.add_argument("--before", default=None, help="YYYY-MM-DD (default: today in Colombo)")
    ap.add_argument("--below-invoice", type=int, default=None,
                    help="delete invoice numbers below this one instead (e.g. 44)")
    ap.add_argument("--yes", action="store_true", help="actually delete (otherwise preview)")
    a = ap.parse_args(argv)
    below = a.below_invoice
    before = None if below is not None else (a.before or colombo_today())
    if before is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", before):
        print("--before must be YYYY-MM-DD"); return 2
    db.init_schema()
    print(f"Target: {'Postgres (schema ' + db.SCHEMA + ')' if db.IS_PG else 'SQLite'}")
    print(f"Till {a.store} / {a.terminal}, " + (f"invoice numbers below {below}\n" if below
          is not None else f"everything dated before {before} (Colombo)\n"))
    p = plan(a.store, a.terminal, before, below)
    for s in p["sales"]:
        ref = (s["sale_id"] or "")
        print(f"  {s['business_date']}  {ref:<16} {s['status']:<7} {float(s['total'] or 0):>12,.2f}")
    print(f"\n  till records (sales/returns/voids): {len(p['sales'])}")
    print(f"  rows in the sales figures:          {p['lines']} (net {p['net']:,.2f} LKR)")
    print(f"  heartbeats:                         {p['health']}")
    if not (p["sales"] or p["lines"] or p["health"]):
        print("\nNothing to delete."); return 0
    if not a.yes:
        print("\nPreview only. Run again with --yes to delete these.")
        return 0
    r = purge(a.store, a.terminal, before, below)
    print(f"\nDeleted {r['sales']} till records, {r['lines']} sales rows, {r['health']} heartbeats.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
