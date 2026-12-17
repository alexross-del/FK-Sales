"""
Delete test till data for one till, dated before a cut-off day.

    py pipeline/pos_purge.py FK-CMB-01 T1                 # preview only (default: before today, Colombo)
    py pipeline/pos_purge.py FK-CMB-01 T1 --yes           # delete
    py pipeline/pos_purge.py FK-CMB-01 T1 --before 2026-12-17 --yes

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


def plan(store: str, terminal: str, before: str) -> dict:
    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT sale_uid, business_date, sale_id, status, total FROM "
                    f"{T('pos_sales')} WHERE store_id = {PH} AND terminal_id = {PH} "
                    f"AND business_date < {PH} ORDER BY business_date, received_at",
                    [store, terminal, before])
        sales = [dict(zip(("sale_uid", "business_date", "sale_id", "status", "total"), r))
                 for r in cur.fetchall()]
        uids = [s["sale_uid"] for s in sales]
        prefix = f"{store}:{terminal}:"
        cur.execute(f"SELECT order_id, net_amount FROM {T('sales_lines')} "
                    f"WHERE channel = {PH} AND order_date < {PH}", [pos.CHANNEL, before])
        lines = [(o, float(n or 0)) for o, n in cur.fetchall()
                 if o in set(uids) or (o or "").startswith(prefix)]
        cur.execute(f"SELECT COUNT(*) FROM {T('pos_health')} WHERE store_id = {PH} "
                    f"AND terminal_id = {PH} AND received_at < {PH}",
                    [store, terminal, cutoff_utc(before)])
        health = int(cur.fetchone()[0])
        return {"sales": sales, "line_ids": sorted({o for o, _ in lines}),
                "lines": len(lines), "net": round(sum(n for _, n in lines), 2),
                "health": health}
    finally:
        con.close()


def purge(store: str, terminal: str, before: str) -> dict:
    p = plan(store, terminal, before)
    con = db.connect()
    try:
        cur = con.cursor()
        n_lines = 0
        for oid in p["line_ids"]:
            cur.execute(f"DELETE FROM {T('sales_lines')} WHERE channel = {PH} "
                        f"AND order_id = {PH} AND order_date < {PH}",
                        [pos.CHANNEL, oid, before])
            n_lines += cur.rowcount
        cur.execute(f"DELETE FROM {T('pos_sales')} WHERE store_id = {PH} AND terminal_id = {PH} "
                    f"AND business_date < {PH}", [store, terminal, before])
        n_sales = cur.rowcount
        cur.execute(f"DELETE FROM {T('pos_health')} WHERE store_id = {PH} AND terminal_id = {PH} "
                    f"AND received_at < {PH}", [store, terminal, cutoff_utc(before)])
        n_health = cur.rowcount
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    salesdb.log_sync(pos.CHANNEL, f"test data deleted: {store}/{terminal} before {before}: "
                                  f"{n_sales} till records, {n_lines} sales rows, "
                                  f"{n_health} heartbeats")
    salesdb.export_csv_if_local()
    return {"sales": n_sales, "lines": n_lines, "health": n_health}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Delete test till data before a cut-off day.")
    ap.add_argument("store")
    ap.add_argument("terminal")
    ap.add_argument("--before", default=None, help="YYYY-MM-DD (default: today in Colombo)")
    ap.add_argument("--yes", action="store_true", help="actually delete (otherwise preview)")
    a = ap.parse_args(argv)
    before = a.before or colombo_today()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", before):
        print("--before must be YYYY-MM-DD"); return 2
    db.init_schema()
    print(f"Target: {'Postgres (schema ' + db.SCHEMA + ')' if db.IS_PG else 'SQLite'}")
    print(f"Till {a.store} / {a.terminal}, everything dated before {before} (Colombo)\n")
    p = plan(a.store, a.terminal, before)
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
    r = purge(a.store, a.terminal, before)
    print(f"\nDeleted {r['sales']} till records, {r['lines']} sales rows, {r['health']} heartbeats.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
