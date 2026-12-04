"""
Load the file-based store (output/ + config/) into the database.

    py pipeline/migrate_to_db.py            # top up: dedup import, nothing removed
    py pipeline/migrate_to_db.py --reset    # replace every non-POS sales row with the CSV

Target is DATABASE_URL from .env (Supabase), or SQLite at data/fk.db if unset.

What it moves:
  1. output/sales_lines.csv  -> sales_lines, through the same dedup as every
     import ("richer replaces" per order, full-row match for Odel), so it never
     double-counts. POS rows (channel "retail") are never touched.
  2. output/sku_map.csv and output/unmapped_skus.csv -> sku_map / unmapped_skus
  3. the invoice counter (only ever moves FORWARD), the ledger, and each issued
     invoice's JSON (output/invoices/pending/) so its PDF can be re-rendered
  4. WooCommerce payment fees from config/woocommerce.json (if not already set)

At the end it compares the database totals with the CSV and marks the database
as seeded, which unlocks imports from the portal.
"""

from __future__ import annotations

import csv
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import envfile  # noqa: E402
envfile.load()
os.environ.setdefault("FK_STORE", "db")
import db  # noqa: E402
import salesdb  # noqa: E402
from common import OUTPUT, SALES_LINES, SKU_MAP, UNMAPPED, num  # noqa: E402
from db import PH, T  # noqa: E402

COUNTER = os.path.join(HERE, "config", "invoice_counter.json")
WOO_CFG = os.path.join(HERE, "config", "woocommerce.json")
INVOICES = os.path.join(OUTPUT, "invoices")
LEDGER_CSV = os.path.join(INVOICES, "ledger.csv")
PENDING = os.path.join(INVOICES, "pending")


def _csv(path, enc="utf-8-sig"):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding=enc) as fh:
        return list(csv.DictReader(fh))


def _totals(rows):
    out = {}
    for r in rows:
        t = out.setdefault(r["channel"], [0, 0.0])
        t[0] += 1
        t[1] += num(r.get("net_amount"))
    return out


def main(argv):
    reset = "--reset" in argv
    db.init_schema()
    print(f"Target: {'Postgres (schema ' + db.SCHEMA + ')' if db.IS_PG else 'SQLite'}")

    # 1) sales lines
    rows = _csv(SALES_LINES)
    if not rows:
        print(f"  No {SALES_LINES} found; nothing to migrate.")
        return 1
    if reset:
        con = db.connect()
        try:
            cur = con.cursor()
            cur.execute(f"DELETE FROM {T('sales_lines')} WHERE channel <> {PH}", ["retail"])
            print(f"  --reset: removed {cur.rowcount} non-POS row(s)")
            con.commit()
        finally:
            con.close()
    res = salesdb.ingest(rows, source="migrate_to_db (sales_lines.csv)", require_seeded=False)
    print(f"  sales_lines: {res['rows_in']} in CSV, {res['added']} added, "
          f"{res['replaced']} replaced, {res['skipped']} already present")

    # 2) SKU map + unmapped queue
    smap = _csv(SKU_MAP)
    salesdb.append_sku_map(smap, overwrite=True)
    unm = _csv(UNMAPPED)
    for ch in sorted({r["channel"] for r in unm}):
        salesdb.record_unmapped(ch, [r["channel_key"] for r in unm if r["channel"] == ch])
    print(f"  sku_map: {len(smap)} mapping(s); unmapped queue: {len(salesdb.list_unmapped())}")

    # 3) invoice counter (forward only), ledger, payloads
    if os.path.exists(COUNTER):
        c = json.load(open(COUNTER, encoding="utf-8"))
        cur_c = db.get_counter_row()
        fkb, isi = int(c["fkb_next"]), int(c["isi_next"])
        if cur_c:
            fkb, isi = max(fkb, cur_c["fkb_next"]), max(isi, cur_c["isi_next"])
        db.set_counter(fkb, isi)
        print(f"  counter: next FKB{fkb:05d} / ISI{isi:05d}")
    led = _csv(LEDGER_CSV, enc="utf-8")
    for r in led:
        p = os.path.join(PENDING, f"{r['fkb']}.json")
        if os.path.exists(p):
            r["payload"] = open(p, encoding="utf-8").read()
        db.append_ledger(r)
    print(f"  ledger: {len(led)} invoice(s)")

    # 4) payment fees
    if not salesdb.get_payment_fees() and os.path.exists(WOO_CFG):
        fees = json.load(open(WOO_CFG, encoding="utf-8")).get("payment_fees") or {}
        if fees:
            salesdb.set_setting("payment_fees", fees)
            print(f"  payment fees: {fees}")

    # 5) check the totals match the CSV, then mark seeded
    want = _totals(rows)
    have = {ch: [v["rows"], v["net"]] for ch, v in salesdb.channel_coverage().items()}
    ok = True
    print("  check (CSV vs database, excluding POS):")
    for ch in sorted(want):
        w, h = want[ch], have.get(ch, [0, 0.0])
        flag = "ok" if (w[0] == h[0] and abs(w[1] - h[1]) < 0.005) else "DIFFERENT"
        ok &= flag == "ok"
        print(f"    {ch:12} rows {w[0]:>5} / {h[0]:>5}   net {w[1]:>14,.2f} / {h[1]:>14,.2f}   {flag}")
    extra = sorted(set(have) - set(want) - {"retail"})
    if extra:
        ok = False
        print(f"    channels only in the database: {', '.join(extra)}")
    if not ok and not reset:
        print("  The database differs from the CSV (probably rows from an earlier migration).\n"
              "  Run again with --reset to make the database match the CSV exactly.")
    salesdb.set_setting(salesdb.SEEDED_KEY, salesdb._now())
    print("Migration complete." + ("" if ok else " (see differences above)"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
