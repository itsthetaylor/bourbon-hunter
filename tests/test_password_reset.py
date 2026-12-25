"""Change-password page and admin one-time reset links, through the Flask app.

The db calls are replaced with an in-memory fake, so these run without
Postgres; tests/scripts/test_password_db.py covers the real SQL.
"""
import datetime as dt
import os
import re

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://unused:unused@127.0.0.1:1/unused")
os.environ.setdefault("FLASK_SECRET_KEY", "test-only-secret")

import auth  # noqa: E402
import db  # noqa: E402
import flask_app  # noqa: E402

ADMIN_PW = "admin-pass-1"
MEMBER_PW = "member-pass-1"


class FakeDB:
    """Just the user/reset calls the routes make, with the same contracts."""

    def __init__(self):
        self.now = dt.datetime(2026, 12, 22, 12, 0, tzinfo=dt.timezone.utc)
        self.users = {
            1: {"id": 1, "email": "owner@example.com", "is_admin": True,
                "password_hash": auth.hash_password(ADMIN_PW)},
            2: {"id": 2, "email": "friend@example.com", "is_admin": False,
                "password_hash": auth.hash_password(MEMBER_PW)},
        }
        self.tokens = []   # dicts: user_id, token_hash, expires_at, used_at

    def _void(self, user_id):
        for t in self.tokens:
            if t["user_id"] == user_id and t["used_at"] is None:
                t["used_at"] = self.now

    def get_user_by_id(self, uid):
        return self.users.get(uid)

    def list_users(self):
        return [{k: u[k] for k in ("id", "email", "is_admin")} for u in self.users.values()]

    def set_password_hash(self, uid, h):
        self.users[uid]["password_hash"] = h
        self._void(uid)

    def create_password_reset(self, uid, token_hash, created_by, ttl_hours):
        self._void(uid)
        exp = self.now + dt.timedelta(hours=ttl_hours)
        self.tokens.append({"user_id": uid, "token_hash": token_hash, "created_by": created_by,
                            "expires_at": exp, "used_at": None})
        return exp

    def _live(self, token_hash):
        return next((t for t in self.tokens if t["token_hash"] == token_hash
                     and t["used_at"] is None and t["expires_at"] > self.now), None)

    def get_valid_reset(self, token_hash):
        t = self._live(token_hash)
        if t is None:
            return None
        return {"user_id": t["user_id"], "email": self.users[t["user_id"]]["email"],
                "expires_at": t["expires_at"]}

    def consume_password_reset(self, token_hash, h):
        t = self._live(token_hash)
        if t is None:
            return None
        t["used_at"] = self.now
        self.users[t["user_id"]]["password_hash"] = h
        self._void(t["user_id"])
        return t["user_id"]


@pytest.fixture
def fake(monkeypatch):
    f = FakeDB()
    for name in ("get_user_by_id", "list_users", "set_password_hash", "create_password_reset",
                 "get_valid_reset", "consume_password_reset"):
        monkeypatch.setattr(db, name, getattr(f, name))
    flask_app.app.config["TESTING"] = True
    return f


def client_as(user_id=None):
    c = flask_app.app.test_client()
    if user_id is not None:
        with c.session_transaction() as s:
            s["_user_id"] = str(user_id)
            s["_fresh"] = True
    return c


def issue_link(fake, for_user=2):
    r = client_as(1).post("/admin/reset-link", data={"user_id": str(for_user)})
    assert r.status_code == 200
    m = re.search(r'class="link-box">([^<]+)<', r.get_data(as_text=True))
    assert m, "link not shown"
    return m.group(1).strip()


def token_of(link):
    return link.rsplit("/reset/", 1)[1]


# ----- change password ------------------------------------------------------ #

def test_change_password_requires_login(fake):
    r = client_as().get("/account/password")
    assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_change_password_rejects_wrong_current(fake):
    before = fake.users[2]["password_hash"]
    r = client_as(2).post("/account/password", data={
        "current_password": "nope", "new_password": "brand-new-pw", "confirm_password": "brand-new-pw"})
    assert r.status_code == 400
    assert fake.users[2]["password_hash"] == before


@pytest.mark.parametrize("new,confirm,msg", [
    ("short", "short", "at least 8"),
    ("long-enough-1", "long-enough-2", "match"),
    ("x" * 73, "x" * 73, "too long"),
])
def test_change_password_validates_new(fake, new, confirm, msg):
    r = client_as(2).post("/account/password", data={
        "current_password": MEMBER_PW, "new_password": new, "confirm_password": confirm})
    assert r.status_code == 400 and msg in r.get_data(as_text=True)
    assert auth.verify_password(MEMBER_PW, fake.users[2]["password_hash"])


def test_change_password_success(fake):
    c = client_as(2)
    r = c.post("/account/password", data={
        "current_password": MEMBER_PW, "new_password": "brand-new-pw", "confirm_password": "brand-new-pw"})
    # Signed out and sent to the sign-in screen, which says what happened.
    assert r.status_code == 302 and r.headers["Location"].endswith("/login")
    page = c.get("/login")
    assert page.status_code == 200 and "Password changed" in page.get_data(as_text=True)
    assert c.get("/account/password").status_code == 302
    assert auth.verify_password("brand-new-pw", fake.users[2]["password_hash"])
    assert not auth.verify_password(MEMBER_PW, fake.users[2]["password_hash"])


def test_changing_password_voids_open_reset_link(fake):
    link = issue_link(fake)
    client_as(2).post("/account/password", data={
        "current_password": MEMBER_PW, "new_password": "brand-new-pw", "confirm_password": "brand-new-pw"})
    assert client_as().get(f"/reset/{token_of(link)}").status_code == 404


# ----- admin reset links ---------------------------------------------------- #

def test_reset_link_page_is_admin_only(fake):
    assert client_as().get("/admin/reset-link").status_code == 302          # anonymous -> login
    assert client_as(2).get("/admin/reset-link").status_code == 404         # member
    assert client_as(2).post("/admin/reset-link", data={"user_id": "1"}).status_code == 404
    assert fake.tokens == []
    assert client_as(1).get("/admin/reset-link").status_code == 200


def test_only_the_token_hash_is_stored(fake):
    link = issue_link(fake)
    token = token_of(link)
    assert len(fake.tokens) == 1
    stored = fake.tokens[0]
    assert stored["token_hash"] == auth.hash_reset_token(token)
    assert token not in repr(stored)
    assert stored["created_by"] == 1


def test_reset_link_expires_in_24_hours(fake):
    issue_link(fake)
    assert fake.tokens[0]["expires_at"] - fake.now == dt.timedelta(hours=24)


def test_reset_pages_are_not_cached_or_referred(fake):
    r = client_as(1).post("/admin/reset-link", data={"user_id": "2"})
    assert r.headers["Cache-Control"] == "no-store"
    assert r.headers["Referrer-Policy"] == "no-referrer"
    token = token_of(re.search(r'class="link-box">([^<]+)<', r.get_data(as_text=True)).group(1))
    g = client_as().get(f"/reset/{token}")
    assert g.headers["Cache-Control"] == "no-store" and g.headers["Referrer-Policy"] == "no-referrer"


def test_reset_link_sets_password_once(fake):
    token = token_of(issue_link(fake))
    c = client_as()
    assert c.get(f"/reset/{token}").status_code == 200
    r = c.post(f"/reset/{token}", data={"new_password": "reset-pass-1", "confirm_password": "reset-pass-1"})
    assert r.status_code == 200 and "password is set" in r.get_data(as_text=True)
    assert auth.verify_password("reset-pass-1", fake.users[2]["password_hash"])
    # Second use of the same link: refused, password unchanged.
    r2 = c.post(f"/reset/{token}", data={"new_password": "other-pass-2", "confirm_password": "other-pass-2"})
    assert r2.status_code == 404
    assert auth.verify_password("reset-pass-1", fake.users[2]["password_hash"])


def test_reset_form_errors_keep_the_link_usable(fake):
    token = token_of(issue_link(fake))
    r = client_as().post(f"/reset/{token}", data={"new_password": "short", "confirm_password": "short"})
    assert r.status_code == 400
    assert fake.get_valid_reset(auth.hash_reset_token(token)) is not None


def test_expired_link_is_refused(fake):
    token = token_of(issue_link(fake))
    fake.now += dt.timedelta(hours=24, seconds=1)
    before = fake.users[2]["password_hash"]
    assert client_as().get(f"/reset/{token}").status_code == 404
    assert client_as().post(f"/reset/{token}", data={
        "new_password": "reset-pass-1", "confirm_password": "reset-pass-1"}).status_code == 404
    assert fake.users[2]["password_hash"] == before


def test_new_link_cancels_the_previous_one(fake):
    first = token_of(issue_link(fake))
    second = token_of(issue_link(fake))
    assert first != second
    assert client_as().get(f"/reset/{first}").status_code == 404
    assert client_as().get(f"/reset/{second}").status_code == 200


def test_unknown_token_is_refused(fake):
    assert client_as().get("/reset/not-a-real-token").status_code == 404


def test_tokens_are_random_and_long():
    a, ha = auth.new_reset_token()
    b, hb = auth.new_reset_token()
    assert a != b and ha != hb
    assert len(a) >= 43                      # 32 random bytes, url-safe base64
    assert re.fullmatch(r"[0-9a-f]{64}", ha)
    assert auth.hash_reset_token(a) == ha
