"""
Register stores and tills, and issue / revoke per-till API keys.

Run on your own machine with DATABASE_URL in the environment (or .env):

    py pipeline/pos_keys.py init
    py pipeline/pos_keys.py add-store FK-CMB-01 "ForestKind Colombo" --open 10:00 --close 22:00
    py pipeline/pos_keys.py issue FK-CMB-01 T1 --label "Front till Pi"
    py pipeline/pos_keys.py list
    py pipeline/pos_keys.py revoke <key_id>

`issue` prints the key ONCE. Only a SHA-256 hash is stored, so a lost key
cannot be recovered: issue a new one and revoke the old key_id. Put the key on
the till only; never paste it into a chat, email or the repo.
"""

from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


import envfile  # noqa: E402
envfile.load()
import db  # noqa: E402
import pos  # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create/upgrade the database schema")
    s = sub.add_parser("add-store")
    s.add_argument("store_id"); s.add_argument("name")
    s.add_argument("--open", default=pos.DEFAULT_OPEN)
    s.add_argument("--close", default=pos.DEFAULT_CLOSE)
    s.add_argument("--timezone", default=pos.DEFAULT_TZ)
    s.add_argument("--channel", default=pos.CHANNEL)
    i = sub.add_parser("issue")
    i.add_argument("store_id"); i.add_argument("terminal_id")
    i.add_argument("--label", default="")
    r = sub.add_parser("revoke"); r.add_argument("key_id")
    sub.add_parser("list")
    a = ap.parse_args(argv)

    where = f"Postgres (schema {db.SCHEMA})" if db.IS_PG else "SQLite (local)"
    print(f"Database: {where}")
    db.init_schema()
    if a.cmd == "init":
        print("Schema ready.")
    elif a.cmd == "add-store":
        pos.upsert_store(a.store_id, a.name, a.channel, a.timezone, a.open, a.close)
        print(f"Store {a.store_id} saved (trading {a.open}-{a.close} {a.timezone}).")
    elif a.cmd == "issue":
        key = pos.create_key(a.store_id, a.terminal_id, a.label)
        print(f"API key for {a.store_id}/{a.terminal_id} (shown once, store it on the till only):")
        print(key)
    elif a.cmd == "revoke":
        n = pos.revoke_key(a.key_id)
        print("Revoked." if n else "No such key_id.")
    elif a.cmd == "list":
        for t in pos.terminal_status():
            print(f"{t['store_id']:<12} {t['terminal_id']:<6} key {t['key_id']}  "
                  f"last health {t['last_health_at'] or '-'}  "
                  f"last push {t['last_sales_push_at'] or '-'}  "
                  f"{'OFFLINE' if t['offline'] else 'ok'}")


if __name__ == "__main__":
    main()
