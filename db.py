"""
db.py — single access point for the data layer (PostgreSQL).

BACKEND: PostgreSQL. The connection string comes ONLY from the DATABASE_URL
environment variable (loaded from .env) — it holds a password and must never be
hardcoded or committed. See .env.example.

MULTI-USER ISOLATION (critical):
  Every bottle belongs to exactly one user (bottles.user_id -> users.id). All the
  per-user bottle accessors below take a REQUIRED user_id and filter on it — reads
  with `WHERE user_id=%s`, writes with `WHERE bottle_id=%s AND user_id=%s` so a
  forged bottle_id from another user simply matches zero rows. A user can never
  read or modify another user's bottles through these functions.

  The ONLY unscoped bottle accessors are batch/system helpers, named explicitly:
    * get_all_active_for_pricing()  — the pricing pipeline prices everyone's
      bottles (market value is owner-agnostic).
    * get_bottle_ids()             — global PK-collision check for intake slugs.
  These never return data to a user-facing request path.

COMPATIBILITY CONTRACT (why bottle reads return strings):
  Templates/pricing math were written against CSV rows (all values strings, blanks
  ""). The bottle/history read helpers return that same shape. User rows are NOT
  stringified — they are typed dicts consumed by auth.py.

ATOMICITY:
  Each write is a single Postgres transaction (commit / implicit rollback on error).
"""

import os
import re
from datetime import date

import psycopg2
import psycopg2.extras
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL is not set. Copy .env.example to .env and set the Postgres "
        "connection string (it holds the DB password; never hardcode it)."
    )

# Schema. `users` is created before `bottles` because bottles.user_id references it.
PG_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id            SERIAL PRIMARY KEY,
    email         TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    is_admin      BOOLEAN NOT NULL DEFAULT FALSE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS bottles (
    bottle_id        TEXT PRIMARY KEY,
    seq              SERIAL,
    user_id          INTEGER REFERENCES users(id),
    product_key      TEXT,
    name             TEXT,
    proof            TEXT,
    batch            TEXT,
    bottle_code      TEXT,
    paid             DOUBLE PRECISION,
    msrp             DOUBLE PRECISION,
    status           TEXT CHECK (status IN ('active','consumed','sold')),
    sale_price       DOUBLE PRECISION,
    date_acquired    TEXT,
    date_resolved    TEXT,
    wooden_cork_url  TEXT,
    bbb_url          TEXT,
    barrel_tap_url   TEXT,
    keg_n_bottle_url TEXT,
    -- Appended last on purpose: in the live Railway DB these two arrived via
    -- ALTER TABLE, so declaring them last keeps a fresh local DB's column
    -- order identical to prod's.
    category         TEXT NOT NULL DEFAULT 'bourbon'
                     CHECK (category IN ('bourbon','spirit','wine')),
    volume_ml        INTEGER NOT NULL DEFAULT 750,
    flask_fine_wines_url TEXT,
    seelbachs_url        TEXT,
    whisky_exchange_url  TEXT,
    whiskybase_url       TEXT,
    wine_searcher_url    TEXT,
    -- Store-pick multiplier override. NULL = automatic (pipeline applies its
    -- default premium when the name marks a store pick); 1.0 = no premium.
    pick_premium         DOUBLE PRECISION
);

CREATE TABLE IF NOT EXISTS price_history (
    id                 SERIAL PRIMARY KEY,
    "timestamp"        TEXT,
    bottle_id          TEXT REFERENCES bottles(bottle_id),
    wooden_cork_price  DOUBLE PRECISION,
    bbb_price          DOUBLE PRECISION,
    barrel_tap_price   DOUBLE PRECISION,
    keg_n_bottle_price DOUBLE PRECISION,
    market_value       DOUBLE PRECISION,
    sources_count      INTEGER,
    msrp               DOUBLE PRECISION,
    paid               DOUBLE PRECISION,
    gain_loss_dollar   DOUBLE PRECISION,
    gain_loss_pct      DOUBLE PRECISION,
    flask_fine_wines_price DOUBLE PRECISION,
    seelbachs_price        DOUBLE PRECISION,
    whisky_exchange_price  DOUBLE PRECISION,
    whiskybase_price       DOUBLE PRECISION,
    wine_searcher_price    DOUBLE PRECISION,
    -- market_value x pick_premium for a store pick; NULL otherwise. An
    -- estimate, kept apart so market_value stays the plain median.
    estimated_value        DOUBLE PRECISION,
    pick_premium           DOUBLE PRECISION
);

-- One-time password reset links an admin issues. Only the SHA-256 of the
-- token is stored: the link itself is shown once and never saved, so a copy
-- of this table cannot be used to reset anyone's password.
CREATE TABLE IF NOT EXISTS password_reset_tokens (
    id          SERIAL PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash  TEXT NOT NULL UNIQUE,
    created_by  INTEGER REFERENCES users(id),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ NOT NULL,
    used_at     TIMESTAMPTZ
);
"""

# Additive migrations for databases that already exist. Every statement must be
# safe to re-run against prod, where category/volume_ml were already added by
# hand — ADD COLUMN IF NOT EXISTS is a no-op there. Postgres has no
# ADD CONSTRAINT IF NOT EXISTS, so the CHECK is guarded by a catalog lookup on
# the name Postgres gives an inline column CHECK (bottles_category_check),
# which is exactly what the hand-run prod ALTER created.
PG_MIGRATIONS_SQL = """
ALTER TABLE bottles ADD COLUMN IF NOT EXISTS category  TEXT    NOT NULL DEFAULT 'bourbon';
ALTER TABLE bottles ADD COLUMN IF NOT EXISTS volume_ml INTEGER NOT NULL DEFAULT 750;

-- Price sources 5-9 (URL per bottle, USD-converted price per snapshot).
ALTER TABLE bottles ADD COLUMN IF NOT EXISTS flask_fine_wines_url TEXT;
ALTER TABLE bottles ADD COLUMN IF NOT EXISTS seelbachs_url        TEXT;
ALTER TABLE bottles ADD COLUMN IF NOT EXISTS whisky_exchange_url  TEXT;
ALTER TABLE bottles ADD COLUMN IF NOT EXISTS whiskybase_url       TEXT;
ALTER TABLE bottles ADD COLUMN IF NOT EXISTS wine_searcher_url    TEXT;
ALTER TABLE price_history ADD COLUMN IF NOT EXISTS flask_fine_wines_price DOUBLE PRECISION;
ALTER TABLE price_history ADD COLUMN IF NOT EXISTS seelbachs_price        DOUBLE PRECISION;
ALTER TABLE price_history ADD COLUMN IF NOT EXISTS whisky_exchange_price  DOUBLE PRECISION;
ALTER TABLE price_history ADD COLUMN IF NOT EXISTS whiskybase_price       DOUBLE PRECISION;
ALTER TABLE price_history ADD COLUMN IF NOT EXISTS wine_searcher_price    DOUBLE PRECISION;

-- Store-pick premium.
ALTER TABLE bottles       ADD COLUMN IF NOT EXISTS pick_premium    DOUBLE PRECISION;
ALTER TABLE price_history ADD COLUMN IF NOT EXISTS estimated_value DOUBLE PRECISION;
ALTER TABLE price_history ADD COLUMN IF NOT EXISTS pick_premium    DOUBLE PRECISION;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'bottles_category_check'
    ) THEN
        ALTER TABLE bottles ADD CONSTRAINT bottles_category_check
            CHECK (category IN ('bourbon','spirit','wine'));
    END IF;
END $$;
"""

ARCHIVE_STATUSES = ("consumed", "sold")

# category/volume_ml are NOT NULL with defaults, so a blank from a form or the
# vision step must fall back to the default here -- never be written as NULL.
CATEGORIES = ("bourbon", "spirit", "wine")
DEFAULT_CATEGORY = "bourbon"
DEFAULT_VOLUME_ML = 750

# Price-source column stems, in pipeline order. Each stem has a bottles.<stem>_url
# and a price_history.<stem>_price column.
SOURCE_KEYS = (
    "wooden_cork", "bbb", "barrel_tap", "keg_n_bottle",
    "flask_fine_wines", "seelbachs", "whisky_exchange", "whiskybase", "wine_searcher",
)
URL_COLS = tuple(f"{k}_url" for k in SOURCE_KEYS)
PRICE_COLS = tuple(f"{k}_price" for k in SOURCE_KEYS)

_MONEY_COLS = {"paid", "msrp", "sale_price"}
_UPDATABLE = _MONEY_COLS | set(URL_COLS) | {
    "product_key", "name", "proof", "batch", "bottle_code", "date_acquired",
    "category", "volume_ml", "pick_premium",
}


# --------------------------------------------------------------------------- #
# Connection
# --------------------------------------------------------------------------- #

def connect():
    """Open a Postgres connection whose cursors yield dict-like rows."""
    # connect_timeout: an unattended job must fail, not hang, if the DB is away.
    return psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor,
                            connect_timeout=15)


def init_db():
    """Create the tables if they don't exist (idempotent; loads no data)."""
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(PG_SCHEMA_SQL)
            cur.execute(PG_MIGRATIONS_SQL)
        conn.commit()
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Stringify helpers — reproduce the old CSV dict shape for bottle/history consumers
# --------------------------------------------------------------------------- #

def _money(v):
    return f"{v:.2f}" if v is not None else ""


def _int(v):
    """Integer for numeric columns the templates compare numerically (volume_ml).
    Unlike _str/_money this does NOT stringify -- `volume_ml != 750` has to work
    in Jinja."""
    if v is None or str(v).strip() == "":
        return None
    try:
        return int(float(str(v).strip()))
    except ValueError:
        return None


def normalize_category(v):
    """Coerce a form/vision value to a valid category. Blank or unrecognized ->
    DEFAULT_CATEGORY, so the NOT NULL column never sees NULL and the CHECK
    constraint is never the thing that reports a bad value."""
    s = (str(v).strip().lower() if v is not None else "")
    return s if s in CATEGORIES else DEFAULT_CATEGORY


def format_volume(volume_ml):
    """Display label for a millilitre volume: 1750 -> "1.75L", 750 -> "750ml".
    Lives here (not in a view) so intake's confirmation output and the web
    card render large formats identically."""
    if not volume_ml:
        return ""
    if volume_ml >= 1000:
        return f"{volume_ml / 1000.0:g}L"
    return f"{volume_ml}ml"


def normalize_volume_ml(v):
    """Coerce a form/vision value to a positive int millilitre volume. Blank,
    unparseable or <= 0 -> DEFAULT_VOLUME_ML (NOT NULL column)."""
    n = _int(v)
    return n if (n is not None and n > 0) else DEFAULT_VOLUME_ML


def _str(v):
    return "" if v is None else str(v)


def _num(v):
    """A multiplier as text: 1.2 -> "1.2", None -> ""."""
    return "" if v is None else f"{float(v):g}"


def normalize_pick_premium(v):
    """Form value -> multiplier or None. Blank -> None (automatic). Raises
    ValueError for anything that is not a positive number."""
    s = (str(v).strip() if v is not None else "")
    if s == "":
        return None
    n = float(s)
    if not n > 0:
        raise ValueError(f"pick_premium must be a positive number, got {v!r}")
    return n


def _bottle_dict(row):
    return {
        "bottle_id":        _str(row["bottle_id"]),
        # Numeric, not stringified: seq is the DB's ordering key and callers
        # sort and display it as a number.
        "seq":              _int(row.get("seq")),
        "product_key":      _str(row["product_key"]),
        "name":             _str(row["name"]),
        "proof":            _str(row["proof"]),
        "batch":            _str(row["batch"]),
        "bottle_code":      _str(row["bottle_code"]),
        "paid":             _money(row["paid"]),
        "msrp":             _money(row["msrp"]),
        "status":           _str(row["status"]),
        "sale_price":       _money(row["sale_price"]),
        "date_acquired":    _str(row["date_acquired"]),
        "date_resolved":    _str(row["date_resolved"]),
        **{col: _str(row.get(col)) for col in URL_COLS},
        "category":         normalize_category(row.get("category")),
        "volume_ml":        normalize_volume_ml(row.get("volume_ml")),
        "pick_premium":     _num(row.get("pick_premium")),
    }


def _history_dict(row):
    return {
        "timestamp":          _str(row["timestamp"]),
        "bottle_id":          _str(row["bottle_id"]),
        **{col: _money(row.get(col)) for col in PRICE_COLS},
        "estimated_value":    _money(row.get("estimated_value")),
        "pick_premium":       _num(row.get("pick_premium")),
        "market_value":       _money(row["market_value"]),
        "sources_count":      _str(row["sources_count"]),
        "msrp":               _money(row["msrp"]),
        "paid":               _money(row["paid"]),
        "gain_loss_dollar":   _money(row["gain_loss_dollar"]),
        "gain_loss_pct":      _money(row["gain_loss_pct"]),
    }


def _to_money(v):
    if v is None:
        return None
    s = str(v).strip()
    if s == "":
        return None
    # The vision model reads price stickers, which literally show "$", and the
    # web form takes free text. Strip currency decoration so "$69.99",
    # "1,299.00" and "69.99 USD" all parse. Anything left that is still not a
    # number raises, so bad data stays visible; the intake write loop routes
    # that bottle to failed rather than crashing the run.
    s = re.sub(r"(?i)usd|[$,\s]", "", s)
    if s == "":
        return None
    return float(s)


def _blank_to_none(v):
    return v if (v is not None and str(v).strip() != "") else None


# --------------------------------------------------------------------------- #
# Users
# --------------------------------------------------------------------------- #

def create_user(email, password_hash, is_admin=False):
    """Insert a user. `password_hash` must already be a bcrypt hash (never a
    plaintext password). Returns the new user id. Raises ValueError on a duplicate
    email."""
    email = (email or "").strip().lower()
    if not email:
        raise ValueError("email is required")
    if not password_hash:
        raise ValueError("password_hash is required")
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (email, password_hash, is_admin) "
                "VALUES (%s, %s, %s) RETURNING id",
                (email, password_hash, is_admin),
            )
            new_id = cur.fetchone()["id"]
        conn.commit()
        return new_id
    except psycopg2.IntegrityError:
        raise ValueError(f"an account already exists for {email!r}")
    finally:
        conn.close()


def get_user_by_email(email):
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, email, password_hash, is_admin FROM users WHERE email=%s",
                ((email or "").strip().lower(),),
            )
            return cur.fetchone()
    finally:
        conn.close()


def get_user_by_id(user_id):
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, email, password_hash, is_admin FROM users WHERE id=%s",
                (user_id,),
            )
            return cur.fetchone()
    finally:
        conn.close()


def count_users():
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM users")
            return cur.fetchone()["n"]
    finally:
        conn.close()


def get_admin_user_id():
    """First admin's id (owner), or None. Used by batch intake/CLI to assign owner."""
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM users WHERE is_admin ORDER BY id LIMIT 1")
            r = cur.fetchone()
            return r["id"] if r else None
    finally:
        conn.close()


def list_users():
    """All accounts (id, email, is_admin) for the admin reset-link form."""
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, email, is_admin FROM users ORDER BY id")
            return cur.fetchall()
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Passwords and one-time reset links
# --------------------------------------------------------------------------- #

_VOID_RESETS = ("UPDATE password_reset_tokens SET used_at = now() "
                "WHERE user_id = %s AND used_at IS NULL")


def set_password_hash(user_id, password_hash):
    """Replace a user's bcrypt hash and void any reset link still open for
    them, in one transaction. Raises ValueError if the user does not exist."""
    if not password_hash:
        raise ValueError("password_hash is required")
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET password_hash=%s WHERE id=%s",
                        (password_hash, user_id))
            if cur.rowcount != 1:
                raise ValueError(f"no user {user_id!r}")
            cur.execute(_VOID_RESETS, (user_id,))
        conn.commit()
    finally:
        conn.close()


def create_password_reset(user_id, token_hash, created_by, ttl_hours):
    """Store a reset link's token hash, valid for ttl_hours. Any earlier
    unused link for the same user is voided, so only the newest one works.
    Returns the expiry (timestamptz)."""
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM users WHERE id=%s", (user_id,))
            if cur.fetchone() is None:
                raise ValueError(f"no user {user_id!r}")
            cur.execute(_VOID_RESETS, (user_id,))
            cur.execute(
                "INSERT INTO password_reset_tokens (user_id, token_hash, created_by, expires_at) "
                "VALUES (%s, %s, %s, now() + make_interval(hours => %s)) RETURNING expires_at",
                (user_id, token_hash, created_by, int(ttl_hours)),
            )
            expires_at = cur.fetchone()["expires_at"]
        conn.commit()
        return expires_at
    finally:
        conn.close()


def get_valid_reset(token_hash):
    """{user_id, email, expires_at} for an unused, unexpired link, else None."""
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT t.user_id, u.email, t.expires_at FROM password_reset_tokens t "
                "JOIN users u ON u.id = t.user_id "
                "WHERE t.token_hash=%s AND t.used_at IS NULL AND t.expires_at > now()",
                (token_hash,),
            )
            return cur.fetchone()
    finally:
        conn.close()


def consume_password_reset(token_hash, password_hash):
    """Use a reset link: mark it used and set the new password atomically.
    Claiming the row and checking expiry happen in one UPDATE, so two
    submissions of the same link can never both succeed. Returns the user id,
    or None when the link is unknown, used or expired (nothing is changed)."""
    if not password_hash:
        raise ValueError("password_hash is required")
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE password_reset_tokens SET used_at = now() "
                "WHERE token_hash=%s AND used_at IS NULL AND expires_at > now() "
                "RETURNING user_id",
                (token_hash,),
            )
            r = cur.fetchone()
            if r is None:
                conn.rollback()
                return None
            cur.execute("UPDATE users SET password_hash=%s WHERE id=%s",
                        (password_hash, r["user_id"]))
            cur.execute(_VOID_RESETS, (r["user_id"],))
        conn.commit()
        return r["user_id"]
    finally:
        conn.close()


def assign_orphans_to(user_id):
    """Assign every bottle with no owner (user_id IS NULL) to user_id. One-time,
    for importing the pre-accounts collection. Returns the number assigned."""
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE bottles SET user_id=%s WHERE user_id IS NULL", (user_id,))
            n = cur.rowcount
        conn.commit()
        return n
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Bottle reads — PER-USER (required user_id)
# --------------------------------------------------------------------------- #

def get_all_bottles(user_id):
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM bottles WHERE user_id=%s ORDER BY seq", (user_id,))
            rows = cur.fetchall()
    finally:
        conn.close()
    return [_bottle_dict(r) for r in rows]


def get_active_bottles(user_id):
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM bottles WHERE user_id=%s AND status='active' ORDER BY seq",
                (user_id,),
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    return [_bottle_dict(r) for r in rows]


def get_bottle(bottle_id, user_id):
    """One bottle, ONLY if it belongs to user_id (else None)."""
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM bottles WHERE bottle_id=%s AND user_id=%s",
                (bottle_id, user_id),
            )
            r = cur.fetchone()
    finally:
        conn.close()
    return _bottle_dict(r) if r else None


def latest_market_values(user_id):
    """{bottle_id: latest price_history row (CSV-shaped)} for THIS user's bottles."""
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ph.* FROM price_history ph "
                "JOIN bottles b ON b.bottle_id = ph.bottle_id "
                "WHERE b.user_id = %s ORDER BY ph.id",
                (user_id,),
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    latest = {}
    for row in rows:
        d = _history_dict(row)
        bid = d["bottle_id"]
        if not bid:
            continue
        if bid not in latest or d["timestamp"] > latest[bid]["timestamp"]:
            latest[bid] = d
    return latest


def price_history_rows(user_id):
    """Every price snapshot (CSV-shaped, oldest first) for THIS user's bottles,
    including ones since drunk or sold, for the value-over-time graph."""
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                'SELECT ph.* FROM price_history ph '
                'JOIN bottles b ON b.bottle_id = ph.bottle_id '
                'WHERE b.user_id = %s ORDER BY ph."timestamp", ph.id',
                (user_id,),
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    return [_history_dict(r) for r in rows]


def set_paid_prices(user_id, prices):
    """Fill in MISSING paid prices, {bottle_id: amount}, in one transaction.
    Only the user's own bottles with no price yet are touched, so a stale form
    can't overwrite one entered since. Returns how many were written."""
    if not prices:
        return 0
    conn = connect()
    try:
        written = 0
        with conn.cursor() as cur:
            for bottle_id, amount in prices.items():
                cur.execute(
                    "UPDATE bottles SET paid=%s "
                    "WHERE bottle_id=%s AND user_id=%s AND paid IS NULL",
                    (float(amount), bottle_id, user_id),
                )
                written += cur.rowcount
        conn.commit()
        return written
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Bottle reads — UNSCOPED batch/system helpers (never a user request path)
# --------------------------------------------------------------------------- #

def get_all_active_for_pricing():
    """ALL users' active bottles — for the pricing pipeline only (market value is
    owner-agnostic). Never use this to answer a logged-in user's request."""
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM bottles WHERE status='active' ORDER BY seq")
            rows = cur.fetchall()
    finally:
        conn.close()
    return [_bottle_dict(r) for r in rows]


def find_duplicate(user_id, name, proof=None, batch=None, bottle_code=None, volume_ml=None):
    """bottle_id of an ACTIVE bottle owned by user_id whose identity fields all
    match, or None.

    Identity is (name, proof, batch, bottle_code, volume_ml), compared
    case-insensitively with blank and NULL treated as equal. Intake uses this
    so re-running the same photos after a crash does not write the same bottle
    twice. Only active bottles count: a consumed or sold one followed by a new
    purchase of the same thing is a new bottle. Note the deliberate consequence:
    two physically identical bottles with no distinguishing code are also
    reported as duplicates of each other -- the hang-tag bottle number is what
    tells them apart.
    """
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT bottle_id FROM bottles
                   WHERE user_id=%s AND status='active'
                     AND lower(trim(coalesce(name,'')))        = lower(trim(%s))
                     AND lower(trim(coalesce(proof,'')))       = lower(trim(%s))
                     AND lower(trim(coalesce(batch,'')))       = lower(trim(%s))
                     AND lower(trim(coalesce(bottle_code,''))) = lower(trim(%s))
                     AND volume_ml = %s
                   ORDER BY seq LIMIT 1""",
                (user_id, name or "", proof or "", batch or "", bottle_code or "",
                 normalize_volume_ml(volume_ml)),
            )
            r = cur.fetchone()
            return r["bottle_id"] if r else None
    finally:
        conn.close()


def get_bottle_ids():
    """Set of ALL bottle_ids (global) — intake slug-collision check only. bottle_id
    is the global PK, so uniqueness must be checked across every user."""
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT bottle_id FROM bottles")
            rows = cur.fetchall()
    finally:
        conn.close()
    return {r["bottle_id"] for r in rows}


# --------------------------------------------------------------------------- #
# Bottle writes — PER-USER (required user_id)
# --------------------------------------------------------------------------- #

def append_price_history(*, timestamp, bottle_id, prices=None,
                         market_value=None, sources_count=None,
                         estimated_value=None, pick_premium=None,
                         msrp=None, paid=None,
                         gain_loss_dollar=None, gain_loss_pct=None):
    """Insert one price snapshot (pipeline; keyed to a bottle, owner-agnostic).

    `prices` maps a PRICE_COLS column (e.g. "bbb_price") to its USD value;
    missing sources are written as NULL."""
    prices = prices or {}
    unknown = set(prices) - set(PRICE_COLS)
    if unknown:
        raise ValueError(f"unknown price columns: {sorted(unknown)}")
    cols = ['"timestamp"', "bottle_id", *PRICE_COLS, "market_value", "sources_count",
            "msrp", "paid", "gain_loss_dollar", "gain_loss_pct",
            "estimated_value", "pick_premium"]
    vals = [timestamp, bottle_id, *(prices.get(c) for c in PRICE_COLS), market_value,
            sources_count, msrp, paid, gain_loss_dollar, gain_loss_pct,
            estimated_value, pick_premium]
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO price_history ({', '.join(cols)}) "
                f"VALUES ({', '.join(['%s'] * len(cols))})",
                vals,
            )
        conn.commit()
    finally:
        conn.close()


def insert_bottle(*, bottle_id, name, user_id, product_key=None, proof=None,
                  batch=None, bottle_code=None, paid=None, msrp=None,
                  status="active", sale_price=None, date_acquired=None,
                  date_resolved=None, wooden_cork_url=None, bbb_url=None,
                  barrel_tap_url=None, keg_n_bottle_url=None,
                  category=None, volume_ml=None):
    """Insert a brand-new bottle owned by user_id (the photo-intake write path)."""
    if not bottle_id:
        raise ValueError("bottle_id is required")
    if not name or str(name).strip() == "":
        raise ValueError("name is required")
    if not user_id:
        raise ValueError("user_id is required — every bottle must have an owner")

    row = {
        "bottle_id":        bottle_id,
        "user_id":          user_id,
        "product_key":      _blank_to_none(product_key),
        "name":             name,
        "proof":            _blank_to_none(proof),
        "batch":            _blank_to_none(batch),
        "bottle_code":      _blank_to_none(bottle_code),
        "paid":             _to_money(paid),
        "msrp":             _to_money(msrp),
        "status":           status,
        "sale_price":       _to_money(sale_price),
        "date_acquired":    _blank_to_none(date_acquired),
        "date_resolved":    _blank_to_none(date_resolved),
        "wooden_cork_url":  _blank_to_none(wooden_cork_url),
        "bbb_url":          _blank_to_none(bbb_url),
        "barrel_tap_url":   _blank_to_none(barrel_tap_url),
        "keg_n_bottle_url": _blank_to_none(keg_n_bottle_url),
        "category":         normalize_category(category),
        "volume_ml":        normalize_volume_ml(volume_ml),
    }
    cols = list(row.keys())
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO bottles ({', '.join(cols)}) "
                f"VALUES ({', '.join(['%s'] * len(cols))})",
                [row[c] for c in cols],
            )
        conn.commit()
    except psycopg2.IntegrityError as e:
        raise ValueError(f"could not insert bottle {bottle_id!r}: {e}")
    finally:
        conn.close()
    return get_bottle(bottle_id, user_id)


def update_bottle_fields(bottle_id, fields, user_id):
    """Update editable columns for one bottle, ONLY if it belongs to user_id.
    Raises ValueError on an unknown column, a bad money value, or if the bottle is
    not owned by user_id (0 rows matched)."""
    sets, vals = [], []
    for col, v in fields.items():
        if col not in _UPDATABLE:
            raise ValueError(f"field {col!r} is not updatable")
        if col in _MONEY_COLS:
            v = _to_money(v)
        elif col == "category":
            v = normalize_category(v)
        elif col == "volume_ml":
            v = normalize_volume_ml(v)
        elif col == "pick_premium":
            v = normalize_pick_premium(v)
        else:
            v = v if (v is not None and str(v).strip() != "") else None
        sets.append(f"{col}=%s")
        vals.append(v)
    if not sets:
        return
    vals.extend([bottle_id, user_id])
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE bottles SET {', '.join(sets)} "
                f"WHERE bottle_id=%s AND user_id=%s", vals
            )
            affected = cur.rowcount
        conn.commit()
        if affected == 0:
            raise ValueError(f"no bottle {bottle_id!r} owned by this user")
    finally:
        conn.close()


def set_status(bottle_id, status, user_id, sale_price=None):
    """Archive a bottle as 'consumed'/'sold', ONLY if it belongs to user_id.
    Stamps date_resolved = today. Returns the updated bottle, or raises ValueError
    if the bottle is not owned by user_id."""
    status = (status or "").strip()
    if status not in ARCHIVE_STATUSES:
        raise ValueError(f"status must be one of {ARCHIVE_STATUSES}, got {status!r}")

    sale = None
    if status == "sold":
        if sale_price is None or str(sale_price).strip() == "":
            raise ValueError("sale_price is required when status is 'sold'")
        try:
            sale = _to_money(sale_price)
        except ValueError:
            raise ValueError(f"sale_price must be a number, got {sale_price!r}")

    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE bottles SET status=%s, date_resolved=%s, sale_price=%s "
                "WHERE bottle_id=%s AND user_id=%s",
                (status, date.today().isoformat(), sale, bottle_id, user_id),
            )
            affected = cur.rowcount
        conn.commit()
        if affected == 0:
            raise ValueError(f"no bottle {bottle_id!r} owned by this user")
    finally:
        conn.close()
    return get_bottle(bottle_id, user_id)
