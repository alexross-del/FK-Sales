"""Load the project-root .env into os.environ for command-line scripts.

Only CLI entry points call this (pos_keys, pos_import, migrate_to_db,
pos_devserver). Library modules and tests never do, so tests cannot reach the
production database by accident. Variables already set in the environment win.
"""

import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(path=None):
    path = path or os.path.join(ROOT, ".env")
    if not os.path.exists(path):
        return
    for line in open(path, encoding="utf-8-sig"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            v = v.strip().strip('"').strip("'")
            if v:
                os.environ.setdefault(k.strip(), v)
