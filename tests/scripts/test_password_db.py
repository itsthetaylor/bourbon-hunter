import sys
import auth, db
F=[]
def ck(n, ok, d=""):
    F.append(n) if not ok else None; print(f"  {'ok  ' if ok else 'FAIL'} {n}" + (f"  {d}" if d and not ok else ""))

def sql(q, args=()):
    conn = db.connect()
    try:
        with conn.cursor() as cur:
            cur.execute(q, args)
            rows = cur.fetchall() if cur.description else None
        conn.commit()
        return rows
    finally:
        conn.close()

db.init_db()
db.init_db()   # idempotent: a second run must not fail
admin = db.create_user("owner@x.com", auth.hash_password("owner-pass-1"), is_admin=True)
admin = admin["id"] if isinstance(admin, dict) else admin
uid = db.create_user("friend@x.com", auth.hash_password("friend-pass-1"))
uid = uid["id"] if isinstance(uid, dict) else uid
pw = lambda: db.get_user_by_id(uid)["password_hash"]

print("=== set_password_hash ===")
db.set_password_hash(uid, auth.hash_password("changed-pass-1"))
ck("new password works", auth.verify_password("changed-pass-1", pw()))
ck("old password fails", not auth.verify_password("friend-pass-1", pw()))
try:
    db.set_password_hash(999999, auth.hash_password("x" * 8)); ck("unknown user raises", False)
except ValueError:
    ck("unknown user raises", True)

print("\n=== create / get_valid_reset ===")
tok, th = auth.new_reset_token()
exp = db.create_password_reset(uid, th, admin, 24)
row = sql("SELECT * FROM password_reset_tokens WHERE token_hash=%s", (th,))[0]
ck("only the hash is stored", tok not in repr(row) and row["token_hash"] == th)
ck("created_by recorded", row["created_by"] == admin)
hours = (row["expires_at"] - row["created_at"]).total_seconds() / 3600
ck("expires 24h after creation", abs(hours - 24) < 0.01, str(hours))
ck("valid link found", (db.get_valid_reset(th) or {}).get("email") == "friend@x.com")
ck("unknown hash -> None", db.get_valid_reset(auth.hash_reset_token("nope")) is None)

print("\n=== consume_password_reset ===")
ck("consume -> user id", db.consume_password_reset(th, auth.hash_password("reset-pass-1")) == uid)
ck("password set by link", auth.verify_password("reset-pass-1", pw()))
ck("second use -> None", db.consume_password_reset(th, auth.hash_password("again-pass-1")) is None)
ck("second use changed nothing", auth.verify_password("reset-pass-1", pw()))
ck("used link no longer valid", db.get_valid_reset(th) is None)

print("\n=== expiry ===")
tok2, th2 = auth.new_reset_token()
db.create_password_reset(uid, th2, admin, 24)
sql("UPDATE password_reset_tokens SET expires_at = now() - interval '1 second' WHERE token_hash=%s", (th2,))
ck("expired -> not valid", db.get_valid_reset(th2) is None)
ck("expired -> consume refused", db.consume_password_reset(th2, auth.hash_password("late-pass-1")) is None)
ck("expired changed nothing", auth.verify_password("reset-pass-1", pw()))

print("\n=== newer link / password change void open links ===")
_, a = auth.new_reset_token(); db.create_password_reset(uid, a, admin, 24)
_, b = auth.new_reset_token(); db.create_password_reset(uid, b, admin, 24)
ck("newer link cancels older", db.get_valid_reset(a) is None and db.get_valid_reset(b) is not None)
db.set_password_hash(uid, auth.hash_password("changed-pass-2"))
ck("password change voids open link", db.get_valid_reset(b) is None)
_, c = auth.new_reset_token(); db.create_password_reset(admin, c, admin, 24)
_, d = auth.new_reset_token(); db.create_password_reset(uid, d, admin, 24)
ck("links are per user", db.get_valid_reset(c) is not None)
try:
    db.create_password_reset(999999, auth.new_reset_token()[1], admin, 24); ck("unknown user raises", False)
except ValueError:
    ck("unknown user raises", True)

print("\nPASSWORD DB:", "ALL PASS" if not F else f"FAILED {F}")
sys.exit(1 if F else 0)
