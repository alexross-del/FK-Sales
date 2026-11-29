"""
Import a till's fallback file (the nightly Drive copy) when the API was
unreachable. The file uses exactly the same JSON as POST /api/pos/sales:

    {"store_id": "FK-CMB-01", "terminal_id": "T1", "sent_at": "...", "sales": [...]}

or JSON Lines (.jsonl): one such object per line. Sales go through the same
validation and upsert as the API, so importing a file that was also sent
online changes nothing.

    py pipeline/pos_import.py path/to/FK-CMB-01_T1_2026-11-29.json

Authentication: the till's own API key in the FK_POS_KEY environment variable
(the file is tied to the till that wrote it).
"""

from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import envfile  # noqa: E402
envfile.load()
import pos  # noqa: E402


def batches(path: str):
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    if path.lower().endswith(".jsonl"):
        for line in text.splitlines():
            if line.strip():
                yield json.loads(line)
    else:
        yield json.loads(text)


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    key = os.environ.get("FK_POS_KEY", "")
    if not argv or not key:
        sys.exit("usage: FK_POS_KEY=<till key> py pipeline/pos_import.py FILE [FILE...]")
    for path in argv:
        for body in batches(path):
            sales = body.get("sales") or []
            for i in range(0, len(sales), pos.MAX_SALES_PER_REQUEST):
                part = dict(body, sales=sales[i:i + pos.MAX_SALES_PER_REQUEST])
                res = pos.ingest_sales(f"Bearer {key}", part, source="file")
                print(f"{os.path.basename(path)}: accepted {len(res['accepted'])}, "
                      f"rejected {len(res['rejected'])}, warnings {len(res['warnings'])}")
                for r in res["rejected"]:
                    print(f"  rejected {r['sale_id']}: {'; '.join(r['errors'])}")


if __name__ == "__main__":
    main()
