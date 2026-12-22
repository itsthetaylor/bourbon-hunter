"""Run the app on your machine against the snapshot, never the real database.

    python preview/serve.py            then open http://127.0.0.1:5055

You are signed in automatically. Edits (paid prices and so on) are kept in
memory only and vanish when you stop the server. DATABASE_URL is replaced with
an address nothing listens on, and db.connect is disabled, so a call this file
forgets to fake fails loudly instead of reaching your data.
"""
import copy
import json
import os
import secrets
import sys
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DATABASE_URL"] = "postgresql://preview:preview@127.0.0.1:1/preview"
os.environ["FLASK_SECRET_KEY"] = secrets.token_hex(16)
os.environ.pop("RAILWAY_ENVIRONMENT", None)

import auth  # noqa: E402
import db  # noqa: E402
import flask_app  # noqa: E402
from flask import request  # noqa: E402
from flask_login import current_user, login_user  # noqa: E402

SNAPSHOT = os.path.join(ROOT, "preview", "data", "snapshot.json")


def install_fake(data):
    user = data["user"]
    bottles = copy.deepcopy(data["bottles"])
    history = data["history"]

    def refuse():
        raise RuntimeError("preview mode: the database is disabled")

    def mine(uid):
        return [b for b in bottles if b["user_id"] == uid]

    def get_bottle(bid, uid):
        return next((db._bottle_dict(b) for b in mine(uid) if b["bottle_id"] == bid), None)

    def latest(uid):
        ids = {b["bottle_id"] for b in mine(uid)}
        out = {}
        for row in history:
            d = db._history_dict(row)
            bid = d["bottle_id"]
            if bid in ids and (bid not in out or d["timestamp"] > out[bid]["timestamp"]):
                out[bid] = d
        return out

    def rows(uid):
        ids = {b["bottle_id"] for b in mine(uid)}
        return [db._history_dict(r) for r in history if r["bottle_id"] in ids]

    def update(bid, fields, uid):
        row = next((b for b in mine(uid) if b["bottle_id"] == bid), None)
        if row is None:
            raise ValueError("no such bottle")
        for k, v in fields.items():
            if k in db._MONEY_COLS:
                v = db._to_money(v)
            elif k == "volume_ml":
                v = db.normalize_volume_ml(v)
            row[k] = v

    def set_paid(uid, prices):
        n = 0
        for b in mine(uid):
            if b["bottle_id"] in prices and b["paid"] is None:
                b["paid"] = prices[b["bottle_id"]]
                n += 1
        return n

    def set_status(bid, status, uid, sale_price=None):
        update(bid, {}, uid)
        row = next(b for b in bottles if b["bottle_id"] == bid)
        row.update(status=status, date_resolved=date.today().isoformat(),
                   sale_price=db._to_money(sale_price))
        return db._bottle_dict(row)

    db.connect = refuse
    db.get_user_by_id = lambda uid: dict(user, password_hash="") if uid == user["id"] else None
    db.list_users = lambda: [user]
    db.get_all_bottles = lambda uid: [db._bottle_dict(b) for b in mine(uid)]
    db.get_active_bottles = lambda uid: [db._bottle_dict(b) for b in mine(uid) if b["status"] == "active"]
    db.get_bottle = get_bottle
    db.latest_market_values = latest
    db.price_history_rows = rows
    db.update_bottle_fields = update
    db.set_paid_prices = set_paid
    db.set_status = set_status
    return user


def main():
    if not os.path.exists(SNAPSHOT):
        raise SystemExit("No snapshot yet. Run:  python preview/snapshot.py")
    with open(SNAPSHOT, encoding="utf-8") as f:
        user = install_fake(json.load(f))

    @flask_app.app.before_request
    def auto_login():
        # ?signedout shows the public pages (used by the screenshot script).
        if "signedout" not in request.args and not current_user.is_authenticated:
            login_user(auth.User(user["id"], user["email"], user["is_admin"]))

    port = int(os.environ.get("PREVIEW_PORT", "5055"))
    print(f"Preview (snapshot data, nothing is saved): http://127.0.0.1:{port}/collection")
    flask_app.app.run(host="127.0.0.1", port=port, debug=False)


if __name__ == "__main__":
    main()
