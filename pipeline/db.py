"""
Database layer for the cloud (Vercel) move.

Same code runs on SQLite locally (no setup) and Postgres in production. The only
difference is the DATABASE_URL env var:
    unset                    -> SQLite file at data/fk.db  (local dev + tests)
    postgresql://... (Supabase transaction pooler, port 6543) -> Postgres (Vercel)

Postgres specifics (Supabase):
  * All tables live in their own schema (FK_SCHEMA, default "fk"), NOT "public".
    Supabase exposes "public" through its REST API to anyone holding the anon
    key; "fk" is not exposed. Access is revoked from the anon/authenticated
    roles and row level security is enabled on every table as a second layer.
    The backend connects as the database owner, which bypasses RLS.
  * The transaction pooler does not support server-side prepared statements,
    so psycopg's automatic prepares are switched off (prepare_threshold=None).

Rows carry a deterministic `line_uid` so re-ingests / POS resends upsert instead
of double-counting.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from common import ROOT, SalesLine  # noqa: E402

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
IS_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
PH = "%s" if IS_PG else "?"            # parameter placeholder per driver
SCHEMA = os.environ.get("FK_SCHEMA", "fk").strip() or "fk"
if not re.fullmatch(r"[a-z_][a-z0-9_]*", SCHEMA):
    raise ValueError("FK_SCHEMA must be a simple lower-case identifier")

# canonical sales columns + the retail/POS extensions
SALE_COLS = SalesLine.header() + ["terminal_id", "receipt_no", "employee"]
_NUMERIC = {"quantity", "gross_amount", "tax", "discount", "fees", "net_amount"}

TABLES = ["sales_lines", "stores", "pos_terminals", "pos_sales", "pos_health",
          "invoice_counter", "invoice_ledger", "sku_map", "unmapped_skus",
          "settings", "import_log", "order_attribution"]


def T(name: str) -> str:
    """Schema-qualified table name (Postgres) or plain name (SQLite)."""
    return f"{SCHEMA}.{name}" if IS_PG else name


def connect():
    if IS_PG:
        import psycopg  # lazy: only needed in prod
        kw = {"prepare_threshold": None, "connect_timeout": 10}
        if "sslmode=" not in DATABASE_URL and "supabase." in DATABASE_URL:
            kw["sslmode"] = "require"
        return psycopg.connect(DATABASE_URL, **kw)
    import sqlite3
    path = os.environ.get("FK_SQLITE", os.path.join(ROOT, "data", "fk.db"))
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    return con


def _num_type():
    return "numeric(16,2)" if IS_PG else "REAL"


def _ddl():
    n = _num_type()
    sale_cols = ",\n  ".join(
        f"{c} {n}" if c in _NUMERIC else f"{c} text" for c in SALE_COLS)
    i = "integer"
    stmts = []
    if IS_PG:
        stmts.append(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
    stmts += [
        f"""CREATE TABLE IF NOT EXISTS {T('sales_lines')} (
  line_uid text PRIMARY KEY,
  {sale_cols}
)""",
        # store registry (multi-store / multi-channel)
        f"""CREATE TABLE IF NOT EXISTS {T('stores')} (
  store_id text PRIMARY KEY, name text, address text, timezone text,
  currency text, channel text, active {i} DEFAULT 1,
  trading_open text, trading_close text
)""",
        # per-till API keys (only a SHA-256 hash of the secret is stored)
        f"""CREATE TABLE IF NOT EXISTS {T('pos_terminals')} (
  key_id text PRIMARY KEY, store_id text, terminal_id text, key_hash text,
  active {i} DEFAULT 1, created_at text, last_seen text, last_health_at text,
  label text
)""",
        # one row per till transaction, exactly as received (plus portal state)
        f"""CREATE TABLE IF NOT EXISTS {T('pos_sales')} (
  sale_uid text PRIMARY KEY, store_id text, terminal_id text, sale_id text,
  receipt_no text, status text, original_sale_id text, original_uid text,
  business_date text, sale_time text, employee text, currency text,
  subtotal {n}, discount_total {n}, promotion_total {n}, tax_total {n},
  total {n}, items text, payments text, warnings text,
  voided {i} DEFAULT 0, void_reason text, source text,
  received_at text, updated_at text
)""",
        f"""CREATE INDEX IF NOT EXISTS pos_sales_day
  ON {T('pos_sales')} (store_id, terminal_id, business_date)""",
        f"""CREATE INDEX IF NOT EXISTS pos_sales_orig
  ON {T('pos_sales')} (original_uid)""",
        f"""CREATE TABLE IF NOT EXISTS {T('pos_health')} (
  health_uid text PRIMARY KEY, store_id text, terminal_id text,
  sent_at text, received_at text, payload text
)""",
        f"""CREATE INDEX IF NOT EXISTS pos_health_latest
  ON {T('pos_health')} (store_id, terminal_id, received_at)""",
        f"""CREATE INDEX IF NOT EXISTS sales_lines_order
  ON {T('sales_lines')} (channel, order_id)""",
        f"""CREATE TABLE IF NOT EXISTS {T('invoice_counter')} (
  id {i} PRIMARY KEY, fkb_next {i}, isi_next {i}
)""",
        f"""CREATE TABLE IF NOT EXISTS {T('invoice_ledger')} (
  fkb text PRIMARY KEY, isi text, tax_invoice_number text, invoice_date text,
  delivery_date text, period_from text, period_to text, outlet text,
  customer text, subtotal {n}, discount {n}, vat {n}, total {n},
  n_lines {i}, sheet_id text, sheet_url text, pdf_path text, issued_at text,
  payload text
)""",
        # channel product key -> master SKU (was output/sku_map.csv)
        f"""CREATE TABLE IF NOT EXISTS {T('sku_map')} (
  map_key text PRIMARY KEY, channel text, channel_key text,
  master_sku text, product_name text
)""",
        # products seen without a master SKU (was output/unmapped_skus.csv)
        f"""CREATE TABLE IF NOT EXISTS {T('unmapped_skus')} (
  map_key text PRIMARY KEY, channel text, channel_key text,
  suggested_master_sku text, first_seen text
)""",
        # small JSON settings (payment fees, Daraz tokens, seeding marker)
        f"""CREATE TABLE IF NOT EXISTS {T('settings')} (
  key text PRIMARY KEY, value text, updated_at text
)""",
        # where a website order came from (WooCommerce order attribution; no customer data)
        f"""CREATE TABLE IF NOT EXISTS {T('order_attribution')} (
  order_key text PRIMARY KEY, channel text, order_id text, order_date text, status text,
  source_type text, source_group text, source_label text, utm_source text,
  utm_medium text, utm_campaign text, referrer_host text, device_type text,
  landing_path text, session_pages {i}, session_count {i}, updated_at text
)""",
        # one row per import/sync run (no file contents, no customer data)
        f"""CREATE TABLE IF NOT EXISTS {T('import_log')} (
  run_id text PRIMARY KEY, at text, channel text, source text,
  rows_in {i}, added {i}, replaced {i}, removed {i}, skipped {i},
  net_delta {n}, date_from text, date_to text
)""",
    ]
    if IS_PG:
        # Lock the schema away from Supabase's API roles, then RLS as a backstop.
        stmts.append(f"REVOKE ALL ON SCHEMA {SCHEMA} FROM PUBLIC")
        stmts.append(f"""DO $$
DECLARE r text;
BEGIN
  FOREACH r IN ARRAY ARRAY['anon', 'authenticated'] LOOP
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
      EXECUTE format('REVOKE ALL ON SCHEMA {SCHEMA} FROM %I', r);
      EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA {SCHEMA} FROM %I', r);
      EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA {SCHEMA} REVOKE ALL ON TABLES FROM %I', r);
    END IF;
  END LOOP;
END $$""")
        for t in TABLES:
            stmts.append(f"ALTER TABLE {T(t)} ENABLE ROW LEVEL SECURITY")
    return stmts


def _migrate_columns(cur):
    """Add columns introduced after a table was first created (idempotent)."""
    adds = {
        "stores": ["trading_open text", "trading_close text"],
        "pos_terminals": ["last_health_at text", "label text"],
        "invoice_ledger": ["payload text"],
    }
    for table, cols in adds.items():
        for col in cols:
            if IS_PG:
                cur.execute(f"ALTER TABLE {T(table)} ADD COLUMN IF NOT EXISTS {col}")
            else:
                name = col.split()[0]
                cur.execute(f"PRAGMA table_info({table})")
                if name not in {r[1] for r in cur.fetchall()}:
                    cur.execute(f"ALTER TABLE {table} ADD COLUMN {col}")


def init_schema():
    con = connect()
    try:
        cur = con.cursor()
        for stmt in _ddl():
            cur.execute(stmt)
        _migrate_columns(cur)
        con.commit()
    finally:
        con.close()


_SCHEMA_OK = False


def ensure_schema():
    """Create any missing tables (once per process). Cheap check first, so a
    deployment that adds tables works before anyone runs a migration."""
    global _SCHEMA_OK
    if _SCHEMA_OK:
        return
    con = connect()
    try:
        cur = con.cursor()
        missing = False
        for t in TABLES:
            if IS_PG:
                cur.execute("SELECT to_regclass(%s)", [T(t)])
            else:
                cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", [t])
            row = cur.fetchone()
            if not row or row[0] is None:
                missing = True
                break
    finally:
        con.close()
    if missing:
        init_schema()
    _SCHEMA_OK = True


def upsert_sql(table: str, cols: list, pk: str) -> str:
    """INSERT ... ON CONFLICT(pk) DO UPDATE for both drivers."""
    placeholders = ", ".join([PH] * len(cols))
    updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c != pk)
    return (f"INSERT INTO {T(table)} ({', '.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT({pk}) DO UPDATE SET {updates}")


# ---------------------------------------------------------------------------
# Sales
# ---------------------------------------------------------------------------
def line_uid(r: dict) -> str:
    """Deterministic id for a canonical line: same inputs => same id, so a
    re-import updates the row in place instead of duplicating."""
    parts = [str(r.get(k, "")) for k in
             ("channel", "order_id", "sku", "order_date", "location",
              "quantity", "gross_amount", "net_amount", "product_name",
              "terminal_id", "receipt_no")]
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()


def insert_sales_lines(cur, rows: list) -> int:
    """Upsert canonical rows using an open cursor (caller commits)."""
    if not rows:
        return 0
    cols = ["line_uid"] + SALE_COLS
    sql = upsert_sql("sales_lines", cols, "line_uid")
    def cell(r, c):
        v = r.get(c, "")
        if c in _NUMERIC:
            return None if v in ("", None) else float(v)
        return "" if v is None else str(v)
    vals = [[r.get("line_uid") or line_uid(r)] + [cell(r, c) for c in SALE_COLS]
            for r in rows]
    cur.executemany(sql, vals)
    return len(vals)


def upsert_sales(rows: list) -> int:
    """Insert or update canonical rows by line_uid. Returns the number written."""
    if not rows:
        return 0
    con = connect()
    try:
        n = insert_sales_lines(con.cursor(), rows)
        con.commit()
        return n
    finally:
        con.close()


def count_sales() -> int:
    con = connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT COUNT(*) FROM {T('sales_lines')}")
        return cur.fetchone()[0]
    finally:
        con.close()


def fetch_sales(channel=None, date_from=None, date_to=None) -> list:
    """Canonical rows as dicts, optionally filtered. Powers the dashboard/report."""
    where, args = [], []
    if channel:
        where.append(f"channel = {PH}"); args.append(channel)
    if date_from:
        where.append(f"order_date >= {PH}"); args.append(date_from)
    if date_to:
        where.append(f"order_date <= {PH}"); args.append(date_to)
    sql = "SELECT " + ", ".join(SALE_COLS) + f" FROM {T('sales_lines')}"
    if where:
        sql += " WHERE " + " AND ".join(where)
    con = connect()
    try:
        cur = con.cursor()
        cur.execute(sql, args)
        out = []
        for row in cur.fetchall():
            d = dict(zip(SALE_COLS, row))
            for c in _NUMERIC:
                if d.get(c) is not None and not isinstance(d[c], str):
                    d[c] = float(d[c])
            out.append(d)
        return out
    finally:
        con.close()


# ---------------------------------------------------------------------------
# Invoice counter + ledger (mirrors invoicing.py's JSON/CSV, now in the DB)
# ---------------------------------------------------------------------------
def get_counter_row():
    """The stored counter, or None if the database has never been given one."""
    con = connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT fkb_next, isi_next FROM {T('invoice_counter')} WHERE id=1")
        row = cur.fetchone()
        return {"fkb_next": int(row[0]), "isi_next": int(row[1])} if row else None
    finally:
        con.close()


def get_counter() -> dict:
    con = connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT fkb_next, isi_next FROM {T('invoice_counter')} WHERE id=1")
        row = cur.fetchone()
        return {"fkb_next": row[0], "isi_next": row[1]} if row else {"fkb_next": 1, "isi_next": 1}
    finally:
        con.close()


def set_counter(fkb_next: int, isi_next: int):
    con = connect()
    try:
        cur = con.cursor()
        cur.execute(upsert_sql("invoice_counter", ["id", "fkb_next", "isi_next"], "id"),
                    [1, int(fkb_next), int(isi_next)])
        con.commit()
    finally:
        con.close()


LEDGER_COLS = ["fkb", "isi", "tax_invoice_number", "invoice_date", "delivery_date",
               "period_from", "period_to", "outlet", "customer", "subtotal",
               "discount", "vat", "total", "n_lines", "sheet_id", "sheet_url",
               "pdf_path", "issued_at", "payload"]
_LEDGER_NUM = {"subtotal", "discount", "vat", "total", "n_lines"}


def append_ledger(row: dict):
    vals = []
    for c in LEDGER_COLS:
        v = row.get(c, "")
        if c in _LEDGER_NUM and v == "":
            v = None   # empty CSV cell -> NULL (Postgres rejects '' for numeric)
        vals.append(v)
    con = connect()
    try:
        cur = con.cursor()
        cur.execute(upsert_sql("invoice_ledger", LEDGER_COLS, "fkb"), vals)
        con.commit()
    finally:
        con.close()


if __name__ == "__main__":
    init_schema()
    print(f"Schema ready ({'Postgres, schema ' + SCHEMA if IS_PG else 'SQLite'}). "
          f"sales_lines rows: {count_sales()}")
