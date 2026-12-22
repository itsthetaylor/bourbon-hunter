"""Copy one user's collection into preview/data/snapshot.json, READ ONLY.

    python preview/snapshot.py [--user 1]

The connection is opened with default_transaction_read_only=on, so the server
itself refuses any write. No password hashes are copied. The file holds your
purchase prices and is gitignored.
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["PGOPTIONS"] = "-c default_transaction_read_only=on"

import db  # noqa: E402

OUT = os.path.join(ROOT, "preview", "data", "snapshot.json")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", type=int, default=1)
    args = ap.parse_args()
    conn = db.connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, email, is_admin FROM users WHERE id=%s", (args.user,))
            user = dict(cur.fetchone())
            cur.execute("SELECT * FROM bottles WHERE user_id=%s ORDER BY seq", (args.user,))
            bottles = [dict(r) for r in cur.fetchall()]
            cur.execute("SELECT ph.* FROM price_history ph JOIN bottles b ON b.bottle_id=ph.bottle_id "
                        "WHERE b.user_id=%s ORDER BY ph.id", (args.user,))
            history = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({"user": user, "bottles": bottles, "history": history}, f, default=str)
    print(f"{len(bottles)} bottles, {len(history)} price rows -> {OUT}")


if __name__ == "__main__":
    main()
