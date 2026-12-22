import sys
import db
F=[]
def ck(n, ok, d=""):
    F.append(n) if not ok else None; print(f"  {'ok  ' if ok else 'FAIL'} {n}" + (f"  {d}" if d and not ok else ""))

db.init_db()
def make(email):
    u = db.create_user(email, "h"); return u["id"] if isinstance(u, dict) else u
me, other = make("me@x.com"), make("other@x.com")
db.insert_bottle(bottle_id="a", name="A", user_id=me)
db.insert_bottle(bottle_id="b", name="B", user_id=me, paid=40)
db.insert_bottle(bottle_id="c", name="C", user_id=other)

print("=== set_paid_prices ===")
ck("fills only my missing price", db.set_paid_prices(me, {"a": 25, "b": 99, "c": 5}) == 1)
ck("missing one set", db.get_bottle("a", me)["paid"] == "25.00")
ck("existing one kept", db.get_bottle("b", me)["paid"] == "40.00")
ck("other user's untouched", db.get_bottle("c", other)["paid"] == "")
ck("empty input", db.set_paid_prices(me, {}) == 0)

print("\n=== price_history_rows ===")
db.append_price_history(timestamp="2026-12-08T00:00:00", bottle_id="a", market_value=10, sources_count=1)
db.append_price_history(timestamp="2026-12-01T00:00:00", bottle_id="a", market_value=8, sources_count=1)
db.append_price_history(timestamp="2026-12-01T00:00:00", bottle_id="c", market_value=50, sources_count=1)
rows = db.price_history_rows(me)
ck("only my rows, oldest first", [r["market_value"] for r in rows] == ["8.00", "10.00"], str(rows))

print("\nDASHBOARD DB:", "ALL PASS" if not F else f"FAILED {F}")
sys.exit(1 if F else 0)
