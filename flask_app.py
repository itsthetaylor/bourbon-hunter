"""
Bourbon Hunter — hosted multi-user app (Flask).

Public landing page at /. The collection editor lives behind login and is scoped
to the logged-in user — a logged-out visitor can see NO bottle data anywhere.

SECURITY CONTRACT (do not break):
  * Every collection route is @login_required and passes current_user.id to db.py,
    which filters every bottle read/write by user_id. One user can never see or
    edit another user's bottles.
  * Passwords are bcrypt-hashed (auth.py); never stored or logged in plaintext.
  * Sessions via Flask-Login (signed cookie); secret from FLASK_SECRET_KEY env var.
  * Signup is invite-gated by the SIGNUP_CODE env var.
  * Password reset links are admin-issued, one-time and expire after 24h; only
    the SHA-256 of the token is stored, and the link is shown once.
"""

import logging
import hmac
import os
import traceback
from datetime import date

from flask import (
    Flask, request, redirect, url_for, render_template_string, abort, jsonify,
    get_flashed_messages, make_response, flash,
)
from flask_login import login_required, login_user, logout_user, current_user
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from dotenv import load_dotenv

import auth
import brands
import dashboard
import db
import pipeline

load_dotenv()

PORT      = int(os.getenv("PORT", "5001"))   # Railway injects $PORT; 5001 locally
BIND_HOST = "0.0.0.0"
SIGNUP_CODE = os.getenv("SIGNUP_CODE")        # invite gate; unset => signup closed
# Secure cookies in production (Railway serves HTTPS); relaxed locally over http.
_IS_PROD = bool(os.getenv("RAILWAY_ENVIRONMENT"))

app = Flask(__name__)

app.secret_key = os.getenv("FLASK_SECRET_KEY")
if not app.secret_key:
    raise RuntimeError(
        "FLASK_SECRET_KEY is not set. Set it in .env (local) and in Railway's "
        "Variables (production). It signs the session cookie — never hardcode it."
    )

# Behind Railway's TLS-terminating proxy: trust X-Forwarded-* so url_for builds
# https URLs and secure cookies are recognized.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",   # blocks the session cookie on cross-site POSTs
    SESSION_COOKIE_SECURE=_IS_PROD,
)

auth.login_manager.init_app(app)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
app.logger.setLevel(logging.INFO)


@app.errorhandler(Exception)
def handle_exception(e):
    # Let HTTP exceptions (404, login redirects, etc.) behave normally.
    if isinstance(e, HTTPException):
        return e
    # Never leak stack traces to users; log server-side only.
    app.logger.error("Unhandled exception:\n%s", traceback.format_exc())
    return ("<p style='padding:24px;font-family:sans-serif'>Something went wrong.</p>", 500)


URL_FIELDS = [
    ("wooden_cork_url",  "Wooden Cork",      pipeline.get_price_wooden_cork),
    ("bbb_url",          "Bottle Blue Book", pipeline.get_price_bbb),
    ("barrel_tap_url",   "The Barrel Tap",   pipeline.get_price_barrel_tap),
    ("keg_n_bottle_url", "Keg N Bottle",     pipeline.get_price_keg_n_bottle),
    ("flask_fine_wines_url", "Flask Fine Wines",   pipeline.get_price_flask_fine_wines),
    ("seelbachs_url",        "Seelbach's",         pipeline.get_price_seelbachs),
    ("whisky_exchange_url",  "The Whisky Exchange", pipeline.get_price_whisky_exchange),
    ("whiskybase_url",       "Whiskybase",         pipeline.get_price_whiskybase),
    ("wine_searcher_url",    "Wine-Searcher",      pipeline.get_price_wine_searcher),
]
URL_KEYS       = [k for k, _, _ in URL_FIELDS]
URL_LABELS     = [(k, label) for k, label, _ in URL_FIELDS]
SCRAPER_BY_KEY = {k: fn for k, _, fn in URL_FIELDS}


# --------------------------------------------------------------------------- #
# Display helpers (pure)
# --------------------------------------------------------------------------- #

product_groups = dashboard.product_groups


def brand_groups(bottles):
    """DISPLAY-ONLY brand grouping (shared with the dashboard via brands.py)."""
    return brands.brand_sections(product_groups(bottles))


# Display labels for the category column. Order is deliberate, not alphabetical:
# bourbon is the bulk of a collection here, wine the newest and smallest slice.
CATEGORY_LABELS = {
    "bourbon": "Bourbon & American Whiskey",
    "spirit":  "Other Spirits",
    "wine":    "Wine",
}
CATEGORY_ORDER = ("bourbon", "spirit", "wine")


def _category_of(b):
    return (b.get("category") or db.DEFAULT_CATEGORY).strip().lower()


def category_sections(bottles):
    """Bucket bottles by category, then brand within each.

    Returns [{'key','label','count','sections'}] in CATEGORY_ORDER, omitting
    categories the user owns nothing in, so a bourbon-only collection shows no
    category furniture at all."""
    out = []
    for key in CATEGORY_ORDER:
        rows = [b for b in bottles if _category_of(b) == key]
        if rows:
            out.append({
                "key":      key,
                "label":    CATEGORY_LABELS[key],
                "count":    len(rows),
                "sections": brand_groups(rows),
            })
    return out


def _safe_next(nxt):
    """Only allow same-site relative redirect targets (block open redirects)."""
    if nxt and nxt.startswith("/") and not nxt.startswith("//"):
        return nxt
    return None


def _render_collection(error=None, status_code=200, category=None, sort=None, q=""):
    """Render the current user's collection ONLY (scoped by current_user.id).

    `category` narrows the list to one category, `q` searches it and `sort`
    reorders it; unknown values are ignored. The totals, graph and top lists
    always describe the whole collection."""
    try:
        everything = db.get_all_bottles(current_user.id)
        bottles = [b for b in everything if b["status"] == "active"]
        market = db.latest_market_values(current_user.id)
        metrics = dashboard.all_metrics(bottles, market)
        series = dashboard.weekly_series(db.price_history_rows(current_user.id), everything)

        active = category if category in db.CATEGORIES else None
        sort = sort if sort in dashboard.SORT_KEYS else "brand"
        q = (q or "").strip()[:100]
        # Counts come from the FULL collection so the filter tabs keep showing
        # every category's total while one of them is selected.
        present = category_sections(bottles)
        listed = [b for b in bottles
                  if (active is None or _category_of(b) == active) and dashboard.matches(b, q)]
        flat = None
        sections = category_sections(listed)
        if sort != "brand" and listed:
            flat = dashboard.sort_groups(product_groups(listed), sort, metrics)
        html = render_template_string(
            INDEX_TEMPLATE,
            cat_sections=sections,
            flat_groups=flat,
            category_counts=[(c["key"], c["label"], c["count"]) for c in present],
            active_category=active,
            total_count=len(bottles),
            listed_count=len(listed),
            show_categories=len(present) > 1,
            categories=db.CATEGORIES,
            volume_label=db.format_volume,
            standard_volume=db.DEFAULT_VOLUME_ML,
            metrics=metrics,
            group_info=lambda g: dashboard.group_info(g, metrics),
            summary=dashboard.summary(bottles, metrics),
            chart=dashboard.chart(series),
            top_value=dashboard.top_valuable(bottles, metrics),
            top_gain=dashboard.top_gainers(bottles, metrics),
            sort=sort,
            sorts=dashboard.SORTS,
            q=q,
            money=dashboard.money,
            percent=dashboard.percent,
            url_labels=URL_LABELS,
            store_pick_premium=f"{pipeline.STORE_PICK_PREMIUM:g}",
            user_email=current_user.email,
            is_admin=current_user.is_admin,
            error=error,
        )
    except Exception:
        app.logger.error("collection render crashed:\n%s", traceback.format_exc())
        return ("<p style='padding:24px;font-family:sans-serif'>Couldn't load your "
                "collection.</p>", 500)
    return (html, status_code) if status_code != 200 else html


# --------------------------------------------------------------------------- #
# Public + auth routes
# --------------------------------------------------------------------------- #

@app.route("/")
def index():
    """Public landing page — NO bottle data."""
    return render_template_string(
        LANDING_TEMPLATE,
        authenticated=current_user.is_authenticated,
    )


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("collection"))
    error = None
    if request.method == "POST":
        email = request.form.get("email", "")
        password = request.form.get("password", "")
        row = db.get_user_by_email(email)
        if row and auth.verify_password(password, row["password_hash"]):
            login_user(auth.User(row["id"], row["email"], row["is_admin"]))
            return redirect(_safe_next(request.args.get("next")) or url_for("collection"))
        error = "Invalid email or password."
    msgs = get_flashed_messages(with_categories=True)
    return render_template_string(LOGIN_TEMPLATE, error=error, flashes=msgs), \
        (401 if error else 200)


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if current_user.is_authenticated:
        return redirect(url_for("collection"))
    error = None
    prefilled_code = None
    if request.method == "POST":
        code = request.form.get("invite_code", "")
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        # Came from an invite link with a valid code: keep the code hidden on a
        # re-render so a typo in the email doesn't suddenly ask for a code the
        # invitee never saw.
        if request.form.get("via_invite") and SIGNUP_CODE and hmac.compare_digest(code, SIGNUP_CODE):
            prefilled_code = code
        if not SIGNUP_CODE or code != SIGNUP_CODE:
            error = "Invalid invite code."
        elif "@" not in email or "." not in email.split("@")[-1]:
            error = "Enter a valid email address."
        elif len(password) < 8:
            error = "Password must be at least 8 characters."
        else:
            try:
                pw_hash = auth.hash_password(password)
                is_admin = (db.count_users() == 0)  # first account is the owner/admin
                uid = db.create_user(email, pw_hash, is_admin=is_admin)
                login_user(auth.User(uid, email, is_admin))
                # The owner goes straight to the collection; an invitee has no
                # bottles yet and lands on the holding page instead.
                return redirect(url_for("collection" if is_admin else "welcome"))
            except ValueError as e:
                error = str(e)
    return (render_template_string(SIGNUP_TEMPLATE, error=error, prefilled_code=prefilled_code),
            (400 if error else 200))


@app.route("/invite/<code>")
def invite(code):
    """Invite link: the signup page with the access code pre-filled and hidden,
    so an invitee enters only email and password. A wrong or stale code renders
    the public landing (with a 404 status) — it reveals nothing about the code."""
    if current_user.is_authenticated:
        return redirect(url_for("collection"))
    if not SIGNUP_CODE or not hmac.compare_digest(code, SIGNUP_CODE):
        return render_template_string(LANDING_TEMPLATE, authenticated=False), 404
    return render_template_string(SIGNUP_TEMPLATE, error=None, prefilled_code=code)


@app.route("/welcome")
@login_required
def welcome():
    """Holding page for invitees until intake opens. The admin never needs it."""
    if current_user.is_admin:
        return redirect(url_for("collection"))
    return render_template_string(WELCOME_TEMPLATE, user_email=current_user.email)


@app.route("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("index"))


# --------------------------------------------------------------------------- #
# Passwords: change your own, and admin-issued one-time reset links
# --------------------------------------------------------------------------- #

def _private(resp, status=200):
    """A page holding a reset link or token: never cached, never sent as a
    Referer (the token is in the URL path)."""
    r = make_response(resp, status)
    r.headers["Cache-Control"] = "no-store"
    r.headers["Referrer-Policy"] = "no-referrer"
    return r


@app.route("/account/password", methods=["GET", "POST"])
@login_required
def change_password():
    error = None
    if request.method == "POST":
        row = db.get_user_by_id(current_user.id)
        new = request.form.get("new_password", "")
        if not row or not auth.verify_password(request.form.get("current_password", ""),
                                               row["password_hash"]):
            error = "Your current password is not right."
        else:
            error = auth.password_problem(new, request.form.get("confirm_password", ""))
        if not error:
            db.set_password_hash(current_user.id, auth.hash_password(new))
            # Back to the sign-in screen, which proves the new password works.
            logout_user()
            flash("Password changed. Sign in with your new password.", "success")
            return redirect(url_for("login"))
    return render_template_string(PASSWORD_TEMPLATE, error=error,
                                  user_email=current_user.email), (400 if error else 200)


@app.route("/admin/reset-link", methods=["GET", "POST"])
@login_required
def admin_reset_link():
    """Admin only: issue a one-time link that lets one account set a new
    password. The link is shown once; only its token's hash is stored."""
    if not current_user.is_admin:
        abort(404)  # don't advertise that the page exists
    error = link = expires_at = target = None
    users = db.list_users()
    if request.method == "POST":
        try:
            uid = int(request.form.get("user_id", ""))
        except ValueError:
            uid = None
        target = next((u for u in users if u["id"] == uid), None)
        if target is None:
            error = "Pick an account."
        else:
            token, token_hash = auth.new_reset_token()
            expires_at = db.create_password_reset(target["id"], token_hash, current_user.id,
                                                  auth.RESET_TOKEN_TTL_HOURS)
            link = url_for("reset_password", token=token, _external=True)
    return _private(render_template_string(
        ADMIN_RESET_TEMPLATE, users=users, error=error, link=link, target=target,
        expires_at=expires_at, ttl_hours=auth.RESET_TOKEN_TTL_HOURS,
    ), 400 if error else 200)


@app.route("/reset/<token>", methods=["GET", "POST"])
def reset_password(token):
    """Public: set a new password with a one-time link. An unknown, used or
    expired link all look the same, so the page reveals nothing about which."""
    token_hash = auth.hash_reset_token(token)
    reset = db.get_valid_reset(token_hash)
    if reset is None:
        return _private(render_template_string(RESET_TEMPLATE, state="invalid"), 404)
    error = None
    if request.method == "POST":
        new = request.form.get("new_password", "")
        error = auth.password_problem(new, request.form.get("confirm_password", ""))
        if not error:
            if db.consume_password_reset(token_hash, auth.hash_password(new)) is None:
                return _private(render_template_string(RESET_TEMPLATE, state="invalid"), 404)
            return _private(render_template_string(RESET_TEMPLATE, state="done"))
    return _private(render_template_string(RESET_TEMPLATE, state="form", error=error,
                                           email=reset["email"]), 400 if error else 200)


# --------------------------------------------------------------------------- #
# Collection routes — ALL login-gated and scoped to current_user.id
# --------------------------------------------------------------------------- #

@app.route("/collection")
@login_required
def collection():
    return _render_collection(category=request.args.get("category"),
                              sort=request.args.get("sort"),
                              q=request.args.get("q", ""))


@app.route("/paid", methods=["GET", "POST"])
@login_required
def paid_prices():
    """Every bottle with no price paid, on one screen. Nothing is saved unless
    every filled box is a valid price; blank boxes are left for later."""
    bottles = db.get_active_bottles(current_user.id)
    missing = [b for b in bottles if dashboard.num(b["paid"]) is None]
    entered, errors, saved = {}, {}, request.args.get("saved", type=int)
    if request.method == "POST":
        prices = {}
        for b in missing:
            bid = b["bottle_id"]
            raw = request.form.get(f"paid__{bid}", "").strip()
            entered[bid] = raw
            try:
                value = dashboard.parse_paid(raw)
            except ValueError as e:
                errors[bid] = str(e)
                continue
            if value is not None:
                prices[bid] = value
        if not errors:
            n = db.set_paid_prices(current_user.id, prices)
            return redirect(url_for("paid_prices", saved=n))
    return render_template_string(
        PAID_TEMPLATE, missing=missing, entered=entered, errors=errors, saved=saved,
        total=len(bottles), volume_label=db.format_volume,
        standard_volume=db.DEFAULT_VOLUME_ML, is_admin=current_user.is_admin,
    ), (400 if errors else 200)


@app.route("/export.csv")
@login_required
def export_csv():
    """The signed-in user's active bottles, for insurance."""
    bottles = db.get_active_bottles(current_user.id)
    metrics = dashboard.all_metrics(bottles, db.latest_market_values(current_user.id))
    resp = make_response(dashboard.export_csv(bottles, metrics))
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = (
        f'attachment; filename="bottle-collection-{date.today().isoformat()}.csv"')
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/edit/<bottle_id>", methods=["POST"])
@login_required
def edit(bottle_id):
    """Update paid, category, volume_ml and/or the 4 *_url fields for one of the
    user's bottles."""
    target = db.get_bottle(bottle_id, current_user.id)
    if target is None:
        abort(404)  # not found OR not yours — same response either way

    fields = {}
    if "paid" in request.form:
        raw = request.form.get("paid", "").strip()
        if raw != "":
            try:
                float(raw)
            except ValueError:
                return _render_collection(error=f"'{raw}' is not a valid price.", status_code=400)
        fields["paid"] = raw

    if "category" in request.form:
        # Unrecognized values normalize to the default rather than reaching the
        # DB and tripping the CHECK constraint.
        fields["category"] = db.normalize_category(request.form.get("category"))

    if "volume_ml" in request.form:
        raw = request.form.get("volume_ml", "").strip()
        if raw != "":
            try:
                if int(float(raw)) <= 0:
                    raise ValueError
            except ValueError:
                return _render_collection(
                    error=f"'{raw}' is not a valid volume in ml.", status_code=400)
        # Blank -> the column default; volume_ml is NOT NULL.
        fields["volume_ml"] = db.normalize_volume_ml(raw)

    if "pick_premium" in request.form:
        raw = request.form.get("pick_premium", "").strip()
        try:
            db.normalize_pick_premium(raw)
        except ValueError:
            return _render_collection(
                error=f"'{raw}' is not a valid store-pick premium.", status_code=400)
        fields["pick_premium"] = raw

    for key in URL_KEYS:
        if key in request.form:
            fields[key] = request.form.get(key, "").strip()

    db.update_bottle_fields(bottle_id, fields, current_user.id)

    # Keep the category filter the user was looking at across the save.
    back = request.form.get("return_category", "").strip()
    args = {"category": back} if back in db.CATEGORIES else {}
    if request.form.get("return_sort") in dashboard.SORT_KEYS[1:]:
        args["sort"] = request.form["return_sort"]
    if request.form.get("return_q", "").strip():
        args["q"] = request.form["return_q"].strip()[:100]
    return redirect(url_for("collection", **args)
                    + f"#{target.get('product_key') or bottle_id}")


@app.route("/archive/<bottle_id>", methods=["POST"])
@login_required
def archive(bottle_id):
    status     = request.form.get("status", "").strip()
    sale_price = request.form.get("sale_price", "").strip() or None
    try:
        db.set_status(bottle_id, status, current_user.id, sale_price)
    except ValueError as e:
        return _render_collection(error=str(e), status_code=400)
    return redirect(url_for("collection"))


@app.route("/urls")
@login_required
def urls():
    return render_template_string(
        URLS_TEMPLATE,
        bottles=db.get_active_bottles(current_user.id),
        url_labels=URL_LABELS,
        is_admin=current_user.is_admin,
    )


@app.route("/update_urls", methods=["POST"])
@login_required
def update_urls():
    by_bottle = {}
    for form_key, value in request.form.items():
        if "__" not in form_key:
            continue
        bid, field = form_key.rsplit("__", 1)
        if field in URL_KEYS:
            by_bottle.setdefault(bid, {})[field] = value.strip()
    for bid, fields in by_bottle.items():
        try:
            db.update_bottle_fields(bid, fields, current_user.id)
        except ValueError:
            pass  # not this user's bottle (or unknown) — skip silently
    return redirect(url_for("urls"))


@app.route("/verify_url", methods=["POST"])
@login_required
def verify_url():
    source = request.form.get("source", "")
    url    = request.form.get("url", "").strip()
    fn     = SCRAPER_BY_KEY.get(source)
    if not fn or not url:
        return jsonify(ok=False, error="unknown source or empty url"), 400
    try:
        price = fn(url)
    except Exception as e:
        return jsonify(ok=False, error=f"{type(e).__name__}: {e}")
    if price is None:
        return jsonify(ok=False, error="selector found no price on that page")
    return jsonify(ok=True, price=price)


# --------------------------------------------------------------------------- #
# Templates
# --------------------------------------------------------------------------- #

BASE_CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background-color: #0e0906; color: #f7ead0; line-height: 1.5;
  min-height: 100vh; padding-bottom: 40px; -webkit-text-size-adjust: 100%;
}
.container { max-width: 640px; margin: 0 auto; padding: 16px 14px 40px; }
header { text-align: center; padding: 10px 0 4px; }
h1 {
  font-family: Georgia, serif; font-size: 26px; font-weight: 700;
  color: #d4a574; letter-spacing: 1px; text-shadow: 0 2px 8px rgba(0,0,0,.6);
}
.subtitle { color: #c9b299; font-size: 12px; text-transform: uppercase; letter-spacing: 3px; margin-top: 2px; }
.nav { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin: 10px 0 16px; }
.nav a {
  display: flex; align-items: center; justify-content: center; min-height: 44px;
  text-align: center; text-decoration: none; white-space: nowrap;
  color: #f4e4c1; background: rgba(45,26,14,.85);
  border: 1px solid rgba(212,165,116,.3); border-radius: 10px;
  padding: 8px 6px; font-size: 14px; font-weight: 600;
}
.nav a.active { background: #5a3318; border-color: rgba(212,165,116,.6); }
.banner {
  background: rgba(90,30,30,.85); border: 1px solid #e88686; color: #ffd6d6;
  border-radius: 10px; padding: 12px 14px; margin-bottom: 16px; font-size: 14px;
}
.empty { text-align: center; color: #c9b299; font-style: italic; font-size: 15px;
  padding: 48px 20px; border: 1px dashed rgba(160,135,112,.35);
  border-radius: 14px; margin-top: 20px; }
.welcome-head { font-family: Georgia, serif; font-style: normal; font-size: 22px;
  font-weight: 700; color: #d4a574; margin-bottom: 10px; }
.brand-header {
  display: flex; align-items: baseline; gap: 8px;
  font-family: Georgia, serif; font-size: 15px; font-weight: 700;
  color: #d4a574; letter-spacing: .5px; text-transform: uppercase;
  margin: 24px 2px 10px; padding-bottom: 6px;
  border-bottom: 1px solid rgba(212,165,116,.18);
}
.brand-header:first-of-type { margin-top: 6px; }
.cat-filter { display: flex; flex-wrap: wrap; gap: 8px; margin: 0 0 6px; }
.cat-filter a {
  text-decoration: none; color: #c9b896; background: rgba(45,26,14,.6);
  border: 1px solid rgba(212,165,116,.22); border-radius: 999px;
  padding: 7px 13px; font-size: 12.5px; font-weight: 600;
  display: inline-flex; align-items: center; gap: 6px;
}
.cat-filter a.active { background: #5a3318; color: #f4e4c1; border-color: rgba(212,165,116,.6); }
.cat-header {
  display: flex; align-items: baseline; gap: 8px;
  font-family: Georgia, serif; font-size: 12px; font-weight: 700;
  color: #c9b299; letter-spacing: 2px; text-transform: uppercase;
  margin: 30px 2px 2px;
}
.vol-badge {
  display: inline-block; margin-left: 6px; font-size: 12px; font-weight: 700;
  color: #f0d9a8; background: rgba(140,90,30,.5);
  border: 1px solid rgba(212,165,116,.45); border-radius: 5px;
  padding: 1px 6px; letter-spacing: .5px; vertical-align: 1px;
}
.fld-hint { font-size: 12px; color: #ab947e; margin-top: 4px; }
.brand-count {
  font-size: 12px; font-weight: 700; color: #c9b299;
  background: rgba(212,165,116,.12); border: 1px solid rgba(212,165,116,.28);
  border-radius: 5px; padding: 1px 7px; letter-spacing: 0;
}
.card {
  background: linear-gradient(135deg, rgba(30,18,10,.92), rgba(45,26,14,.88));
  border: 1px solid rgba(212,165,116,.18); border-radius: 14px;
  padding: 18px; margin-bottom: 16px; box-shadow: 0 6px 20px rgba(0,0,0,.4);
}
.card-name { font-family: Georgia, serif; font-size: 17px; line-height: 1.35; font-weight: 700; color: #f7ead0; }
.qty-badge {
  font-size: 12px; font-weight: 700; color: #d4a574;
  background: rgba(212,165,116,.15); border: 1px solid rgba(212,165,116,.3);
  border-radius: 5px; padding: 2px 8px; vertical-align: middle; margin-left: 6px;
}
.card-sub { color: #c9b299; font-size: 12px; margin: 2px 0 12px; letter-spacing: .5px; }
.market-row { display: flex; justify-content: space-between; align-items: baseline;
  padding: 10px 0 14px; border-bottom: 1px solid rgba(212,165,116,.12); margin-bottom: 14px; }
.market-val { font-family: Georgia, serif; font-size: 26px; color: #d4a574; font-weight: 700; }
.market-lbl { font-size: 12px; color: #c9b299; text-transform: uppercase; letter-spacing: 1.5px; }
.market-est { font-size: 12px; color: #c9a27a; font-style: italic; margin-top: 2px; }
.market-est-x { color: #c9b299; font-style: normal; }
.action-row { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; margin-bottom: 4px; }
.action-form { display: flex; gap: 4px; align-items: center; }
.btn-action {
  font-size: 13px; font-weight: 600; border-radius: 8px; padding: 10px 14px;
  cursor: pointer; border: none; -webkit-appearance: none; white-space: nowrap;
}
.btn-drank { background: rgba(60,30,10,.8); color: #f4e4c1; border: 1px solid rgba(212,165,116,.35) !important; }
.btn-sold  { background: rgba(20,60,20,.8); color: #b8e986; border: 1px solid rgba(184,233,134,.35) !important; }
.btn-edit  { background: rgba(20,20,60,.7); color: #b8b8f4; border: 1px solid rgba(150,150,220,.35) !important; }
.sale-input {
  width: 70px; background: #1a0f08; color: #f4e4c1;
  border: 1px solid rgba(212,165,116,.3); border-radius: 8px;
  padding: 10px 8px; font-size: 15px; -webkit-appearance: none;
}
.edit-pane { margin-top: 12px; padding-top: 12px; border-top: 1px solid rgba(212,165,116,.12); }
label.fld { display: block; font-size: 12px; color: #c9b299;
  text-transform: uppercase; letter-spacing: 1px; font-weight: 600; margin: 12px 0 4px; }
input[type=text], input[type=number], input[type=email], input[type=password], select, textarea {
  width: 100%; background: #1a0f08; color: #f4e4c1;
  border: 1px solid rgba(212,165,116,.3); border-radius: 10px;
  padding: 13px 12px; font-size: 16px; -webkit-appearance: none;
}
.url-row { display: flex; gap: 8px; align-items: stretch; }
.url-row input { flex: 1; }
button {
  font-size: 15px; font-weight: 600; border: none; border-radius: 10px;
  padding: 14px 16px; cursor: pointer; -webkit-appearance: none;
}
.btn-primary { background: #5a3318; color: #f4e4c1;
  border: 1px solid rgba(212,165,116,.45); width: 100%; margin-top: 14px; }
.btn-verify { background: #2a1a0e; color: #d4a574;
  border: 1px solid rgba(212,165,116,.35); padding: 13px 14px; white-space: nowrap; }
.verify-msg { font-size: 12px; margin-top: 4px; min-height: 14px; }
.verify-ok { color: #b8e986; } .verify-bad { color: #e88686; }
.grp-details { margin-top: 10px; }
.grp-summary {
  color: #c9b299; font-size: 13px; cursor: pointer; list-style: none;
  font-weight: 600; padding: 8px 0; border-top: 1px solid rgba(212,165,116,.1);
}
.grp-summary::-webkit-details-marker { display: none; }
.bottle-unit { padding: 10px 0 4px; border-top: 1px solid rgba(212,165,116,.08); }
.unit-meta { color: #c9b299; font-size: 12px; margin-bottom: 8px; }
footer { text-align: center; color: #ab947e; font-size: 12px; padding: 20px 0; }
.subtitle { overflow-wrap: anywhere; letter-spacing: 1px; text-transform: none; font-size: 13px; }
.card { overflow-wrap: anywhere; }
input[type=search] { width: 100%; background: #1a0f08; color: #f7ead0; border: 1px solid rgba(212,165,116,.45);
  border-radius: 10px; padding: 12px; font-size: 16px; -webkit-appearance: none; }
input::placeholder { color: #ab947e; }
.action-form input.sale-input { width: 88px; }
.btn-action { min-height: 44px; }
a { color: #e6bd8a; }

/* summary, graph, top lists */
.panel { background: #1c120b; border: 1px solid rgba(212,165,116,.3); border-radius: 14px;
  padding: 16px; margin-bottom: 14px; }
.panel h2 { font-size: 13px; letter-spacing: 1.5px; text-transform: uppercase; color: #c9b299; margin-bottom: 8px; }
.hero { font-family: Georgia, serif; font-size: 42px; line-height: 1.1; font-weight: 700; color: #f7ead0; }
.note { font-size: 13px; color: #c9b299; margin-top: 6px; }
.stats { display: grid; grid-template-columns: .7fr 1fr 1.3fr; gap: 8px; margin-top: 14px;
  padding-top: 12px; border-top: 1px solid rgba(212,165,116,.2); }
.stat-lbl { font-size: 12px; color: #c9b299; }
.stat-val { font-size: 19px; font-weight: 700; color: #f7ead0; font-variant-numeric: tabular-nums; }
.stat-sub { font-size: 12px; color: #c9b299; }
.up { color: #9fdc8f; } .down { color: #ffa08c; }
.panel-links { display: flex; gap: 8px; margin-top: 14px; }
.panel-links a { flex: 1; display: flex; align-items: center; justify-content: center; min-height: 44px;
  text-align: center; text-decoration: none; border-radius: 10px; font-size: 14px; font-weight: 600;
  color: #f7ead0; background: #5a3318; border: 1px solid rgba(212,165,116,.55); padding: 8px; }
.chart { display: block; width: 100%; height: auto; }
.chart .grid { stroke: rgba(212,165,116,.18); stroke-width: 1; }
.chart text { fill: #c9b299; font-size: 11px; font-family: inherit; }
.chart text.val { fill: #f7ead0; font-size: 13px; font-weight: 700;
  paint-order: stroke; stroke: #1c120b; stroke-width: 5px; }
.chart .line { fill: none; stroke: #c98500; stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; }
.chart .area { fill: rgba(201,133,0,.14); }
.chart .dot { fill: #c98500; stroke: #1c120b; stroke-width: 2; }
.chart .hit { fill: transparent; cursor: pointer; }
.readout { font-size: 13px; color: #f7ead0; min-height: 20px; text-align: center; }
table.weeks { width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 6px; }
table.weeks td, table.weeks th { text-align: right; padding: 5px 0; border-bottom: 1px solid rgba(212,165,116,.15); }
table.weeks td:first-child, table.weeks th:first-child { text-align: left; }
summary.more { cursor: pointer; font-size: 13px; color: #e6bd8a; padding: 10px 0 4px; }
.grp-details { margin-top: -10px; } .grp-summary { border-top: none; }
ol.top { list-style: none; }
ol.top li { display: flex; gap: 10px; align-items: baseline; padding: 9px 0;
  border-top: 1px solid rgba(212,165,116,.15); }
ol.top .rank { width: 16px; color: #c9b299; font-size: 13px; flex: none; }
ol.top a { flex: 1; min-width: 0; color: #f7ead0; text-decoration: none; font-size: 14px; }
ol.top .amt { font-weight: 700; font-variant-numeric: tabular-nums; white-space: nowrap; text-align: right; }
ol.top small { display: block; font-size: 12px; color: #c9b299; font-weight: 400; }

/* search and sort */
.toolbar { margin: 6px 0 10px; scroll-margin-top: 8px; }
.toolbar .row { display: flex; gap: 8px; margin-bottom: 8px; }
.toolbar .row > input, .toolbar .row > select { flex: 1; min-width: 0; }
.toolbar button { background: #5a3318; color: #f7ead0; border: 1px solid rgba(212,165,116,.55); padding: 10px 16px; }
.result-note { font-size: 13px; color: #c9b299; margin: 0 2px 10px; }

/* bottle card figures */
.figures { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; padding: 8px 0 10px; }
.figures > div:last-child { text-align: right; }
.fig-val { font-family: Georgia, serif; font-size: 26px; font-weight: 700; color: #f7ead0; line-height: 1.2; }
.fig-sub { font-size: 12px; color: #c9b299; }
.tags { display: flex; flex-wrap: wrap; gap: 6px; padding-bottom: 12px; margin-bottom: 12px;
  border-bottom: 1px solid rgba(212,165,116,.18); }
.tag { font-size: 12px; color: #c9b299; border: 1px solid rgba(212,165,116,.3); border-radius: 999px; padding: 2px 9px; }
.tag.warn { color: #ffd479; border-color: #b98a2e; background: rgba(185,138,46,.14); font-weight: 700; }

/* paid prices */
.paid-row { display: grid; grid-template-columns: 1fr 108px; gap: 10px; align-items: center;
  padding: 12px 0; border-top: 1px solid rgba(212,165,116,.18); }
.paid-row label { font-size: 14px; color: #f7ead0; }
.paid-row small { display: block; font-size: 12px; color: #c9b299; }
.paid-row .err { grid-column: 1 / -1; color: #ffa08c; font-size: 13px; }
.paid-row input[aria-invalid=true] { border-color: #ffa08c; }
.save-bar { position: sticky; bottom: 0; padding: 10px 0 calc(10px + env(safe-area-inset-bottom));
  background: #0e0906; }
.save-bar .btn-primary { margin-top: 0; min-height: 48px; }
.ok-banner { background: #1f3a1c; border: 1px solid #7fbf73; color: #dff5d8; border-radius: 10px;
  padding: 12px 14px; margin-bottom: 14px; font-size: 14px; }
"""


# Premium, invitation-only aesthetic for the PUBLIC pages (landing / login / signup).
# Cormorant Garamond (loaded via <link> in each template head) for the display type.
PREMIUM_CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; }
html { background: #0b0705; }
/* The glow is a fixed layer sized to the screen. Painted on the body it was up
   to 1100px wide and stretched with the page's height on a phone. */
body::before { content: ""; position: fixed; inset: 0; z-index: -1; pointer-events: none;
  background: radial-gradient(circle at 50% 0, rgba(201,165,104,.13), transparent 70vmin); }
body {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  color: #e8dcc8; min-height: 100vh; line-height: 1.65;
  display: flex; align-items: center; justify-content: center; padding: 40px 22px;
  -webkit-font-smoothing: antialiased;
}
.frame { width: 100%; max-width: 560px; text-align: center; }
.overline { font-size: 12px; letter-spacing: 6px; text-transform: uppercase; color: #c9a568; font-weight: 600; }
.wordmark {
  font-family: "Cormorant Garamond", Georgia, serif; font-weight: 600;
  font-size: 64px; line-height: 1.04; color: #f4e9d4; letter-spacing: .5px; margin-top: 16px;
  text-shadow: 0 2px 24px rgba(0,0,0,.5);
}
.rule { width: 62px; height: 1px; background: linear-gradient(90deg, transparent, #c9a568, transparent);
  margin: 28px auto; position: relative; }
.rule::after { content: "\\25C6"; position: absolute; top: -9px; left: 50%; transform: translateX(-50%);
  color: #c9a568; font-size: 10px; background: #0b0705; padding: 0 9px; }
.lead { font-family: "Cormorant Garamond", Georgia, serif; font-style: italic; font-size: 23px;
  color: #ddc9a6; margin-bottom: 12px; }
.sub { font-size: 15px; color: #c6b79d; max-width: 430px; margin: 0 auto 34px; }
.cta {
  display: inline-block; text-decoration: none; font-size: 12.5px; letter-spacing: 2.5px;
  text-transform: uppercase; font-weight: 700; color: #0b0705;
  background: linear-gradient(180deg, #e9d3a3, #c9a568);
  padding: 17px 36px; border-radius: 2px; box-shadow: 0 10px 34px rgba(201,165,104,.20);
}
.cta:hover { filter: brightness(1.06); }
.secondary { display: block; margin-top: 22px; font-size: 13px; letter-spacing: .4px; color: #c6b79d; }
.secondary a { color: #c9a568; text-decoration: none; border-bottom: 1px solid rgba(201,165,104,.4); padding-bottom: 1px; }
.footnote { margin-top: 48px; font-size: 12px; letter-spacing: 2.5px; text-transform: uppercase; color: #ab9b7f; }
.card { margin: 28px auto 0; max-width: 400px; text-align: left; background: rgba(20,14,9,.6);
  border: 1px solid rgba(201,165,104,.18); border-radius: 6px; padding: 26px 24px;
  box-shadow: 0 22px 60px rgba(0,0,0,.5); }
.card .fld { display: block; font-size: 12px; letter-spacing: 1.5px; text-transform: uppercase;
  color: #c6b79d; margin: 14px 0 6px; font-weight: 600; }
.card .fld:first-child { margin-top: 0; }
.card input { width: 100%; background: #0b0705; color: #e8dcc8; border: 1px solid rgba(201,165,104,.25);
  border-radius: 4px; padding: 13px 12px; font-size: 16px; -webkit-appearance: none; }
.card input:focus { outline: none; border-color: #c9a568; }
.btn { width: 100%; margin-top: 24px; border: none; cursor: pointer; font-size: 12.5px; letter-spacing: 2px;
  text-transform: uppercase; font-weight: 700; color: #0b0705;
  background: linear-gradient(180deg, #e9d3a3, #c9a568); padding: 16px; border-radius: 3px; }
.btn:hover { filter: brightness(1.06); }
.banner { background: rgba(90,30,30,.55); border: 1px solid rgba(232,134,134,.5); color: #f3c9c9;
  border-radius: 4px; padding: 11px 13px; margin-bottom: 6px; font-size: 13px; }
.alt { text-align: center; margin-top: 18px; font-size: 13px; color: #c6b79d; }
.alt a { color: #c9a568; }
.notice { background: rgba(40,70,40,.55); border: 1px solid rgba(150,210,150,.45); color: #d3ecd3;
  border-radius: 4px; padding: 11px 13px; margin-bottom: 6px; font-size: 13px; }
@media (max-width: 480px) { .wordmark { font-size: 46px; } .lead { font-size: 20px; } }
"""

_ACTION_MACRO = """
{% macro bottle_actions(b) %}
<div class="action-row">
  <form method="post" action="{{ url_for('archive', bottle_id=b.bottle_id) }}" class="action-form">
    <input type="hidden" name="status" value="consumed">
    <button type="submit" class="btn-action btn-drank">Drank</button>
  </form>
  <form method="post" action="{{ url_for('archive', bottle_id=b.bottle_id) }}" class="action-form">
    <input type="hidden" name="status" value="sold">
    <input type="number" step="0.01" inputmode="decimal" name="sale_price"
           placeholder="$" class="sale-input">
    <button type="submit" class="btn-action btn-sold">Sold</button>
  </form>
  <button type="button" class="btn-action btn-edit"
          onclick="toggleEdit('{{ b.bottle_id }}')">Edit &#9660;</button>
</div>
<div id="edit_{{ b.bottle_id }}" class="edit-pane" style="display:none">
  <form method="post" action="{{ url_for('edit', bottle_id=b.bottle_id) }}">
    <input type="hidden" name="return_category" value="{{ active_category or '' }}">
    <input type="hidden" name="return_sort" value="{{ sort or '' }}">
    <input type="hidden" name="return_q" value="{{ q or '' }}">
    <label class="fld" for="paid_{{ b.bottle_id }}">Paid ($)</label>
    <input type="number" step="0.01" inputmode="decimal" id="paid_{{ b.bottle_id }}"
           name="paid" value="{{ b.paid }}" placeholder="what you paid">
    <label class="fld" for="cat_{{ b.bottle_id }}">Category</label>
    <select id="cat_{{ b.bottle_id }}" name="category">
      {% for c in categories %}
      <option value="{{ c }}"{% if b.category == c %} selected{% endif %}>{{ c|capitalize }}</option>
      {% endfor %}
    </select>
    <label class="fld" for="vol_{{ b.bottle_id }}">Volume (ml)</label>
    <input type="number" step="1" min="1" inputmode="numeric" id="vol_{{ b.bottle_id }}"
           name="volume_ml" value="{{ b.volume_ml }}"
           placeholder="{{ standard_volume }}">
    <div class="fld-hint">750 = standard &middot; 1000 = 1L &middot; 1750 = 1.75L</div>
    <label class="fld" for="pp_{{ b.bottle_id }}">Store-pick premium</label>
    <input type="number" step="0.01" min="0.01" inputmode="decimal" id="pp_{{ b.bottle_id }}"
           name="pick_premium" value="{{ b.pick_premium }}" placeholder="auto">
    <div class="fld-hint">blank = auto (x{{ store_pick_premium }} when the name marks a store pick) &middot; 1 = none</div>
    {% for key, label in url_labels %}
    <label class="fld">{{ label }} URL</label>
    <div class="url-row">
      <input type="text" name="{{ key }}" value="{{ b[key] }}"
             id="{{ b.bottle_id }}__{{ key }}" placeholder="paste listing URL"
             autocapitalize="off" autocomplete="off" spellcheck="false">
      <button type="button" class="btn-verify"
              onclick="verifyUrl('{{ key }}', '{{ b.bottle_id }}__{{ key }}')">Test</button>
    </div>
    <div class="verify-msg" id="msg_{{ b.bottle_id }}__{{ key }}"></div>
    {% endfor %}
    <button type="submit" class="btn-primary">Save changes</button>
  </form>
</div>
{% endmacro %}
"""

LANDING_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b0705">
<title>Love My Bourbons</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@500;600;700&display=swap" rel="stylesheet">
<style>""" + PREMIUM_CSS + """</style>
</head>
<body>
  <div class="frame">
    <div class="overline">Coming Soon</div>
    <h1 class="wordmark">Love My Bourbons</h1>
    <div class="rule"></div>
    <p class="lead">An invitation-only experience for a select few collectors.</p>
    <p class="sub">A private cellar for the bottles you treasure &mdash; and a quiet ledger of what they're worth.</p>
    {% if authenticated %}
      <a class="cta" href="{{ url_for('collection') }}">Enter your collection</a>
      <span class="secondary"><a href="{{ url_for('logout') }}">Sign out</a></span>
    {% else %}
      <a class="cta" href="{{ url_for('signup') }}">For the selected few &mdash; enter your access code</a>
      <span class="secondary">Already invited? <a href="{{ url_for('login') }}">Sign in</a></span>
    {% endif %}
    <div class="footnote">By invitation only</div>
  </div>
</body>
</html>"""

LOGIN_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b0705">
<title>Sign in &middot; Love My Bourbons</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@500;600;700&display=swap" rel="stylesheet">
<style>""" + PREMIUM_CSS + """</style>
</head>
<body>
  <div class="frame">
    <div class="overline">Members</div>
    <h1 class="wordmark">Love My Bourbons</h1>
    <div class="rule"></div>
    <div class="card">
      {% for category, m in flashes %}<div class="{{ 'notice' if category == 'success' else 'banner' }}">{{ m }}</div>{% endfor %}
      {% if error %}<div class="banner">{{ error }}</div>{% endif %}
      <form method="post" action="{{ url_for('login') }}">
        <label class="fld">Email</label>
        <input type="email" name="email" autocomplete="username" required autofocus>
        <label class="fld">Password</label>
        <input type="password" name="password" autocomplete="current-password" required>
        <button type="submit" class="btn">Sign in</button>
      </form>
      <div class="alt">Have an access code? <a href="{{ url_for('signup') }}">Claim your invitation</a></div>
    </div>
    <div class="footnote">By invitation only</div>
  </div>
</body>
</html>"""

SIGNUP_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b0705">
<title>You're Invited &middot; Love My Bourbons</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@500;600;700&display=swap" rel="stylesheet">
<style>""" + PREMIUM_CSS + """</style>
</head>
<body>
  <div class="frame">
    <div class="overline">You've Been Selected</div>
    <h1 class="wordmark">Congratulations</h1>
    <div class="rule"></div>
    <p class="lead">You're among the first collectors invited to Love My Bourbons.</p>
    <p class="sub">A private cellar for your collection &mdash; and what it's worth. Claim your place below.</p>
    <div class="card">
      {% if error %}<div class="banner">{{ error }}</div>{% endif %}
      <form method="post" action="{{ url_for('signup') }}">
        {% if prefilled_code %}
        <input type="hidden" name="invite_code" value="{{ prefilled_code }}">
        <input type="hidden" name="via_invite" value="1">
        {% else %}
        <label class="fld">Access code</label>
        <input type="text" name="invite_code" autocomplete="off" required autofocus>
        {% endif %}
        <label class="fld">Email</label>
        <input type="email" name="email" autocomplete="username" required{% if prefilled_code %} autofocus{% endif %}>
        <label class="fld">Password (min 8 characters)</label>
        <input type="password" name="password" autocomplete="new-password" required>
        <button type="submit" class="btn">Claim your place</button>
      </form>
      <div class="alt">Already a member? <a href="{{ url_for('login') }}">Sign in</a></div>
    </div>
    <div class="footnote">Love My Bourbons &middot; By invitation only</div>
  </div>
</body>
</html>"""

WELCOME_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b0705">
<title>Welcome &middot; Love My Bourbons</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@500;600;700&display=swap" rel="stylesheet">
<style>""" + PREMIUM_CSS + """
.wordmark.headline { font-size: 46px; line-height: 1.1; }
@media (max-width: 480px) { .wordmark.headline { font-size: 34px; } }
.signed { display: block; margin-top: 34px; font-size: 13px; color: #c6b79d; letter-spacing: .3px; }
</style>
</head>
<body>
  <div class="frame">
    <div class="overline">Love My Bourbons</div>
    <h1 class="wordmark headline">Stay tuned, my Bourbon friend.</h1>
    <div class="rule"></div>
    <p class="lead">You're on the list. Bottle intake opens soon &mdash; you'll be the first to know.</p>
    <span class="signed">Signed in as {{ user_email }}.</span>
    <span class="secondary"><a href="{{ url_for('change_password') }}">Change password</a> &middot; <a href="{{ url_for('logout') }}">Log out</a></span>
  </div>
</body>
</html>"""

_ACCOUNT_HEAD = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b0705">
<meta name="referrer" content="no-referrer">
<title>{{ page_title }} &middot; Love My Bourbons</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@500;600;700&display=swap" rel="stylesheet">
<style>""" + PREMIUM_CSS + """
.card select { width: 100%; background: #0b0705; color: #e8dcc8; border: 1px solid rgba(201,165,104,.25);
  border-radius: 4px; padding: 13px 12px; font-size: 16px; }
.link-box { word-break: break-all; font-family: ui-monospace, Menlo, Consolas, monospace; font-size: 13px;
  background: #0b0705; border: 1px solid rgba(201,165,104,.35); border-radius: 4px; padding: 12px;
  color: #e9d3a3; user-select: all; }
.hint { font-size: 12.5px; color: #c6b79d; margin-top: 10px; line-height: 1.5; }
</style>
</head>
<body>
  <div class="frame">
    <div class="overline">Members</div>
    <h1 class="wordmark">Love My Bourbons</h1>
    <div class="rule"></div>
    <div class="card">
"""

_ACCOUNT_FOOT = """
    </div>
    <div class="footnote">By invitation only</div>
  </div>
</body>
</html>"""

PASSWORD_TEMPLATE = ("{% set page_title = 'Change password' %}" + _ACCOUNT_HEAD + """
      {% if error %}<div class="banner">{{ error }}</div>{% endif %}
      <form method="post" action="{{ url_for('change_password') }}">
        <input type="email" name="email" value="{{ user_email }}" autocomplete="username" hidden>
        <label class="fld">Current password</label>
        <input type="password" name="current_password" autocomplete="current-password" required autofocus>
        <label class="fld">New password (min 8 characters)</label>
        <input type="password" name="new_password" autocomplete="new-password" minlength="8" required>
        <label class="fld">New password again</label>
        <input type="password" name="confirm_password" autocomplete="new-password" minlength="8" required>
        <button type="submit" class="btn">Change password</button>
      </form>
      <div class="alt"><a href="{{ url_for('collection') }}">Back to your collection</a></div>
""" + _ACCOUNT_FOOT)

ADMIN_RESET_TEMPLATE = ("{% set page_title = 'Reset link' %}" + _ACCOUNT_HEAD + """
      {% if error %}<div class="banner">{{ error }}</div>{% endif %}
      {% if link %}
        <div class="notice">One-time link for {{ target.email }}. It is shown only now.</div>
        <div class="link-box">{{ link }}</div>
        <div class="hint">Works once, until {{ expires_at.strftime('%b %d, %Y %H:%M UTC') }}
          ({{ ttl_hours }} hours). Making another link for this account cancels this one.
          Send it to them yourself; it is not emailed.</div>
      {% endif %}
      <form method="post" action="{{ url_for('admin_reset_link') }}">
        <label class="fld">Account</label>
        <select name="user_id" required>
          {% for u in users %}
          <option value="{{ u.id }}"{% if target and target.id == u.id %} selected{% endif %}>{{ u.email }}{% if u.is_admin %} (admin){% endif %}</option>
          {% endfor %}
        </select>
        <button type="submit" class="btn">Make a reset link</button>
      </form>
      <div class="alt"><a href="{{ url_for('collection') }}">Back to your collection</a></div>
""" + _ACCOUNT_FOOT)

RESET_TEMPLATE = ("{% set page_title = 'Set a new password' %}" + _ACCOUNT_HEAD + """
      {% if state == 'invalid' %}
        <div class="banner">This reset link is not valid. It may have been used already or expired.</div>
        <div class="alt">Ask for a new link, or <a href="{{ url_for('login') }}">sign in</a>.</div>
      {% elif state == 'done' %}
        <div class="notice">Your password is set.</div>
        <div class="alt"><a href="{{ url_for('login') }}">Sign in</a></div>
      {% else %}
        {% if error %}<div class="banner">{{ error }}</div>{% endif %}
        <form method="post">
          <input type="email" name="email" value="{{ email }}" autocomplete="username" hidden>
          <label class="fld">New password for {{ email }} (min 8 characters)</label>
          <input type="password" name="new_password" autocomplete="new-password" minlength="8" required autofocus>
          <label class="fld">New password again</label>
          <input type="password" name="confirm_password" autocomplete="new-password" minlength="8" required>
          <button type="submit" class="btn">Set password</button>
        </form>
      {% endif %}
""" + _ACCOUNT_FOOT)

_NAV_MACRO = """
{% macro nav(here) %}
<nav class="nav">
  <a href="{{ url_for('collection') }}"{% if here == 'bottles' %} class="active"{% endif %}>Bottles</a>
  <a href="{{ url_for('paid_prices') }}"{% if here == 'paid' %} class="active"{% endif %}>Paid prices</a>
  <a href="{{ url_for('urls') }}"{% if here == 'urls' %} class="active"{% endif %}>URL Tool</a>
  <a href="{{ url_for('change_password') }}">Password</a>
  {% if is_admin %}<a href="{{ url_for('admin_reset_link') }}">Reset links</a>{% endif %}
  <a href="{{ url_for('logout') }}">Log out</a>
</nav>
{% endmacro %}
"""

_DASHBOARD = """
{% if summary and summary.count %}
<section class="panel" aria-label="Collection summary">
  <h2>Collection value</h2>
  <div class="hero">{{ money(summary.total_value) }}</div>
  <div class="note">{{ summary.valued }} of {{ summary.count }} bottles priced
    {%- if summary.estimates %}, {{ summary.estimates }} as store-pick estimates{% endif %}
    {%- if summary.limited %}. {{ summary.limited }} rest on a single source{% endif %}.</div>
  <div class="stats">
    <div><div class="stat-lbl">Bottles</div><div class="stat-val">{{ summary.count }}</div></div>
    <div><div class="stat-lbl">Total paid</div><div class="stat-val">{{ money(summary.total_paid) }}</div>
      <div class="stat-sub">{{ summary.paid_count }} bottles</div></div>
    <div><div class="stat-lbl">Gain / loss</div>
      <div class="stat-val {% if summary.gain is not none %}{{ 'down' if summary.gain < 0 else 'up' }}{% endif %}">{{ money(summary.gain, signed=True) }}</div>
      <div class="stat-sub">{{ percent(summary.gain_pct) }}</div></div>
  </div>
  <div class="note">
    {% if summary.compared %}Gain/loss compares only the {{ summary.compared }} bottles with both a paid
    price and a value: paid {{ money(summary.compared_paid) }}, now {{ money(summary.compared_value) }}.
    {% else %}Gain/loss appears once a bottle has both a paid price and a value.{% endif %}
    Values are asking prices, not completed sales.</div>
  <div class="panel-links">
    {% if summary.missing_paid %}<a href="{{ url_for('paid_prices') }}">Add {{ summary.missing_paid }} missing prices</a>{% endif %}
    <a href="{{ url_for('export_csv') }}">Download CSV</a>
  </div>
</section>

<section class="panel" id="history">
  <h2>Value by week</h2>
  {% if chart %}
  <svg class="chart" viewBox="0 0 {{ chart.width }} {{ chart.height }}" role="img"
       aria-label="Collection value by week, {{ chart.last.amount }} in the week of {{ chart.last.label }}">
    {% for t in chart.ticks %}
    <line class="grid" x1="{{ chart.left }}" x2="{{ chart.right }}" y1="{{ t.y }}" y2="{{ t.y }}"></line>
    <text x="{{ chart.left - 6 }}" y="{{ t.y + 4 }}" text-anchor="end">{{ t.label }}</text>
    {% endfor %}
    {% if chart.area %}<path class="area" d="{{ chart.area }}"></path>
    <path class="line" d="{{ chart.line }}"></path>{% endif %}
    {% for p in chart.points %}
    <circle class="dot" cx="{{ p.x }}" cy="{{ p.y }}" r="{{ 6 if chart.single else 4 }}"></circle>
    <circle class="hit" cx="{{ p.x }}" cy="{{ p.y }}" r="14" data-say="Week of {{ p.label }}: {{ p.amount }} from {{ p.bottles }} bottles"><title>Week of {{ p.label }}: {{ p.amount }} from {{ p.bottles }} bottles</title></circle>
    {% endfor %}
    <text class="val" x="{{ chart.last.x }}" y="{{ chart.last.y - 12 }}"
          text-anchor="{{ 'middle' if chart.single else 'end' }}">{{ chart.last.amount }}</text>
    <text x="{{ chart.first.x }}" y="{{ chart.base + 18 }}"
          text-anchor="{{ 'middle' if chart.single else 'start' }}">{{ chart.first.label }}</text>
    {% if not chart.single %}<text x="{{ chart.last.x }}" y="{{ chart.base + 18 }}" text-anchor="end">{{ chart.last.label }}</text>{% endif %}
  </svg>
  <div class="readout" id="readout" aria-live="polite"></div>
  {% if chart.single %}
  <div class="note">First week of tracking. The line starts once prices have been collected in a second week.</div>
  {% else %}
  <div class="note">{{ money(chart.change, signed=True) }} since {{ chart.first.label }}. Bottles priced for the first time also raise the line.</div>
  {% endif %}
  <details>
    <summary class="more">Show the numbers</summary>
    <table class="weeks">
      <tr><th>Week of</th><th>Bottles priced</th><th>Value</th></tr>
      {% for p in chart.points|reverse %}<tr><td>{{ p.label }}, {{ p.week.year }}</td><td>{{ p.bottles }}</td><td>{{ p.amount }}</td></tr>{% endfor %}
    </table>
  </details>
  {% else %}
  <div class="note">No prices collected yet. The graph starts with the first pricing run.</div>
  {% endif %}
</section>

{% if top_value %}
<section class="panel">
  <h2>Most valuable</h2>
  <ol class="top">
    {% for r in top_value %}
    <li><span class="rank">{{ loop.index }}</span>
      <a href="#{{ r.anchor }}">{{ r.name }}<small>{% if r.proof %}{{ r.proof }} proof{% endif %}{% if r.units > 1 %} &middot; you have {{ r.units }}{% endif %}{% if r.limited %} &middot; limited data{% endif %}</small></a>
      <span class="amt">{{ money(r.value) }}{% if r.is_estimate %}<small>estimate</small>{% endif %}</span></li>
    {% endfor %}
  </ol>
</section>
{% endif %}

<section class="panel">
  <h2>Biggest gainers</h2>
  {% if top_gain %}
  <ol class="top">
    {% for r in top_gain %}
    <li><span class="rank">{{ loop.index }}</span>
      <a href="#{{ r.anchor }}">{{ r.name }}<small>paid {{ money(r.paid) }}, now {{ money(r.value) }}{% if r.is_estimate %} (estimate){% endif %}{% if r.limited %} &middot; limited data{% endif %}</small></a>
      <span class="amt up">{{ money(r.gain, signed=True) }}<small>{{ percent(r.gain_pct) }}</small></span></li>
    {% endfor %}
  </ol>
  {% else %}
  <div class="note">Nothing to show yet. Add paid prices to see which bottles have gained.</div>
  {% endif %}
</section>
{% endif %}
"""

_CARD_MACRO = """
{% macro figures(m) %}
<div class="figures">
  <div>
    <div class="fig-sub">{{ 'Estimated value' if m.is_estimate else 'Asking value' }}</div>
    <div class="fig-val">{{ money(m.value) }}</div>
    {% if m.is_estimate %}<div class="fig-sub">Store pick: {{ money(m.market) }} &times; {{ m.premium }}</div>{% endif %}
  </div>
  <div>
    <div class="fig-sub">Gain / loss</div>
    {% if m.gain is not none %}
    <div class="fig-val {{ 'down' if m.gain < 0 else 'up' }}">{{ money(m.gain, signed=True) }}</div>
    <div class="fig-sub">{{ percent(m.gain_pct) }}{% if m.units is defined and m.units > 1 %} &middot; {{ m.gain_units }} of {{ m.units }} bottles{% elif m.paid is not none %} on {{ money(m.paid) }}{% endif %}</div>
    {% else %}
    <div class="fig-val">&mdash;</div>
    <div class="fig-sub">{% if (m.any_paid if m.any_paid is defined else m.paid is not none) %}no value yet{% else %}<a href="{{ url_for('paid_prices') }}">add price paid</a>{% endif %}</div>
    {% endif %}
  </div>
</div>
{% endmacro %}

{% macro bottle_card(grp) %}
{% set b0 = grp[0] %}
{% set count = grp|length %}
{% set info = group_info(grp) %}
<div class="card" id="{{ b0.product_key or b0.bottle_id }}">
  <div class="card-name">
    {{ b0.name }}
    {% if count > 1 %}<span class="qty-badge">&times;{{ count }}</span>{% endif %}
  </div>
  <div class="card-sub">
    {{ b0.proof or '&mdash;' }}{% if b0.proof %} proof{% endif %}
    {%- if b0.batch %} &middot; Batch {{ b0.batch }}{% endif %}
    {#- Volume is shown only when it is NOT the 750ml standard. For a
        multi-bottle group it goes on each unit below instead, since a group
        can mix sizes (product_key ignores volume). #}
    {%- if count == 1 and b0.volume_ml != standard_volume %}
      <span class="vol-badge">{{ volume_label(b0.volume_ml) }}</span>
    {%- endif %}
    {%- if count == 1 and b0.bottle_code %} &middot; {{ b0.bottle_code }}{% endif %}
  </div>
  {{ figures(info) }}
  <div class="tags">
    {% if info.value is none %}<span class="tag">no price yet</span>
    {% elif info.limited %}<span class="tag warn" title="Only one price source, so treat the value with caution.">limited data</span>
    {% else %}<span class="tag">{{ info.sources }} sources</span>{% endif %}
    {% if info.priced_label %}<span class="tag">priced {{ info.priced_label }}</span>{% endif %}
    {% if b0.msrp %}<span class="tag">MSRP {{ money(b0.msrp|float) }}</span>{% endif %}
  </div>

  {% if count == 1 %}
    {{ bottle_actions(b0) }}
  {% else %}
    <details class="grp-details">
      <summary class="grp-summary">{{ count }} bottles &mdash; tap to pick one</summary>
      {% for b in grp %}
      {% set m = metrics[b.bottle_id] %}
      <div class="bottle-unit" id="{{ b.bottle_id }}">
        <div class="unit-meta">
          <strong style="color:#e8d5b0">{% if m.paid is not none %}{{ money(m.paid) }} paid{% else %}no cost logged{% endif %}</strong>
          &middot; {{ money(m.value) }} value
          {%- if m.gain is not none %} &middot; <span class="{{ 'down' if m.gain < 0 else 'up' }}">{{ money(m.gain, signed=True) }}</span>{% endif %}
          {%- if m.limited %} &middot; limited data{% endif %}
          {%- if b.volume_ml != standard_volume %}
            <span class="vol-badge">{{ volume_label(b.volume_ml) }}</span>
          {%- endif %}
          {%- if b.date_acquired %} &middot; {{ b.date_acquired }}{% endif %}
          {%- if b.bottle_code %}<br>{{ b.bottle_code }}{% endif %}
        </div>
        {{ bottle_actions(b) }}
      </div>
      {% endfor %}
    </details>
  {% endif %}
</div>
{% endmacro %}
"""

INDEX_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#1a0f08">
<title>Love My Bourbons · Collection</title>
<style>""" + BASE_CSS + """</style>
</head>
<body>
<div class="container">
  <header>
    <h1>Love My Bourbons</h1>
    <div class="subtitle">{{ user_email }}</div>
  </header>

""" + _NAV_MACRO + """
  {{ nav('bottles') }}
  {% if error %}<div class="banner">{{ error }}</div>{% endif %}
""" + _DASHBOARD + """
  {% if total_count %}
  <form class="toolbar" id="bottles" method="get" action="{{ url_for('collection') }}#bottles" role="search">
    <div class="row">
      <input type="search" name="q" value="{{ q or '' }}" placeholder="Search name, proof, batch" aria-label="Search bottles">
      <button type="submit">Search</button>
    </div>
    <div class="row">
      <select name="sort" aria-label="Sort bottles" onchange="this.form.submit()">
        {% for key, label in sorts %}<option value="{{ key }}"{% if sort == key %} selected{% endif %}>Sort by: {{ label }}</option>{% endfor %}
      </select>
    </div>
    {% if active_category %}<input type="hidden" name="category" value="{{ active_category }}">{% endif %}
  </form>
  {% endif %}

  {% if show_categories %}
  <div class="cat-filter">
    <a href="{{ url_for('collection', sort=sort if sort != 'brand' else none, q=q or none) }}#bottles"
       class="{% if not active_category %}active{% endif %}">All
       <span class="brand-count">{{ total_count }}</span></a>
    {% for key, label, cnt in category_counts %}
    <a href="{{ url_for('collection', category=key, sort=sort if sort != 'brand' else none, q=q or none) }}#bottles"
       class="{% if active_category == key %}active{% endif %}">{{ label }}
       <span class="brand-count">{{ cnt }}</span></a>
    {% endfor %}
  </div>
  {% endif %}

  {% if q %}<div class="result-note">{{ listed_count }} of {{ total_count }} bottles match "{{ q }}".
    <a href="{{ url_for('collection') }}#bottles">Clear search</a></div>{% endif %}

  {% if not cat_sections %}
    {% if total_count == 0 and not is_admin %}
      {# An invitee with nothing yet never sees a blank grid. #}
      <div class="empty">
        <div class="welcome-head">Stay tuned, my Bourbon friend.</div>
        You're on the list. Bottle intake opens soon &mdash; you'll be the first to know.
      </div>
    {% elif q %}
      <div class="empty">No bottles match your search.</div>
    {% elif active_category %}
      <div class="empty">No active bottles in this category.<br>
        <a href="{{ url_for('collection') }}" style="color:#d4a574">Show all bottles</a></div>
    {% else %}
      <div class="empty">No active bottles yet.<br>Add via photo intake, then edit here.</div>
    {% endif %}
  {% endif %}

""" + _ACTION_MACRO + _CARD_MACRO + """

  {% if flat_groups is not none %}
    {% for grp in flat_groups %}{{ bottle_card(grp) }}{% endfor %}
  {% else %}
  {% for cat in cat_sections %}
  {% if show_categories %}
  <div class="cat-header">{{ cat.label }} <span class="brand-count">{{ cat.count }}</span></div>
  {% endif %}
  {% for section in cat.sections %}
  <div class="brand-header">{{ section.brand }} <span class="brand-count">{{ section.groups|length }}</span></div>
  {% for grp in section.groups %}{{ bottle_card(grp) }}{% endfor %}
  {% endfor %}
  {% endfor %}
  {% endif %}

  <footer>Your collection &middot; private to your account</footer>
</div>

<script>
document.querySelectorAll('.chart .hit').forEach(function (c) {
  c.addEventListener('pointerdown', show); c.addEventListener('pointerenter', show);
  function show() { document.getElementById('readout').textContent = c.dataset.say; }
});
function toggleEdit(id) {
  var p = document.getElementById('edit_' + id);
  p.style.display = p.style.display === 'none' ? '' : 'none';
}
async function verifyUrl(source, inputId) {
  var url = document.getElementById(inputId).value.trim();
  var msg = document.getElementById('msg_' + inputId);
  if (!url) { msg.textContent = ''; return; }
  msg.className = 'verify-msg'; msg.textContent = 'Testing…';
  try {
    var body = new URLSearchParams({source, url});
    var r = await fetch('{{ url_for("verify_url") }}', {method: 'POST', body});
    var d = await r.json();
    if (d.ok) { msg.className = 'verify-msg verify-ok'; msg.textContent = '✓ $' + d.price; }
    else { msg.className = 'verify-msg verify-bad'; msg.textContent = '✗ ' + d.error; }
  } catch (e) { msg.className = 'verify-msg verify-bad'; msg.textContent = '✗ ' + e; }
}
</script>
</body>
</html>"""

URLS_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#1a0f08">
<title>Bourbon Hunter · URL Tool</title>
<style>""" + BASE_CSS + """</style>
</head>
<body>
<div class="container">
  <header>
    <h1>Love My Bourbons</h1>
    <div class="subtitle">Bulk URL Tool</div>
  </header>
""" + _NAV_MACRO + """
  {{ nav('urls') }}
  {% if not bottles %}
    <div class="empty">No active bottles yet.</div>
  {% else %}
  <form method="post" action="{{ url_for('update_urls') }}">
    {% for b in bottles %}
    <div class="card">
      <div class="card-name">{{ b.name }}</div>
      <div class="card-sub">{{ b.proof or '&mdash;' }}{% if b.proof %} proof{% endif %}</div>
      {% for key, label in url_labels %}
      <label class="fld">{{ label }}</label>
      <input type="text" name="{{ b.bottle_id }}__{{ key }}" value="{{ b[key] }}"
             placeholder="paste {{ label }} URL" autocapitalize="off"
             autocomplete="off" spellcheck="false">
      {% endfor %}
    </div>
    {% endfor %}
    <button type="submit" class="btn-primary">Save all URLs</button>
  </form>
  {% endif %}
  <footer>Paste a listing URL per source &middot; the pipeline scrapes these directly</footer>
</div>
</body>
</html>"""


PAID_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#1a0f08">
<title>Love My Bourbons · Paid prices</title>
<style>""" + BASE_CSS + """</style>
</head>
<body>
<div class="container">
  <header>
    <h1>Love My Bourbons</h1>
    <div class="subtitle">What you paid</div>
  </header>
""" + _NAV_MACRO + """
  {{ nav('paid') }}
  {% if saved is not none %}<div class="ok-banner" role="status">Saved {{ saved }} price{{ '' if saved == 1 else 's' }}.</div>{% endif %}
  {% if errors %}<div class="banner" role="alert">Nothing was saved. Fix the {{ errors|length }} marked below.</div>{% endif %}
  {% if not missing %}
    <div class="empty">{% if total %}Every bottle has a price paid.{% else %}No active bottles yet.{% endif %}<br>
      <a href="{{ url_for('collection') }}">Back to your collection</a></div>
  {% else %}
  <p class="note">{{ missing|length }} of {{ total }} bottles have no price. Fill in the ones you know and leave
    the rest blank. Enter 0 for a gift.</p>
  <form method="post" action="{{ url_for('paid_prices') }}" novalidate>
    {% for b in missing %}
    <div class="paid-row">
      <label for="p_{{ b.bottle_id }}">{{ b.name }}
        <small>{% if b.proof %}{{ b.proof }} proof{% endif %}{% if b.volume_ml != standard_volume %} &middot; {{ volume_label(b.volume_ml) }}{% endif %}{% if b.bottle_code %} &middot; {{ b.bottle_code }}{% endif %}</small></label>
      <input type="text" inputmode="decimal" id="p_{{ b.bottle_id }}" name="paid__{{ b.bottle_id }}"
             value="{{ entered.get(b.bottle_id, '') }}" placeholder="$" autocomplete="off"
             {% if errors.get(b.bottle_id) %}aria-invalid="true"{% endif %}>
      {% if errors.get(b.bottle_id) %}<div class="err">{{ errors[b.bottle_id] }}</div>{% endif %}
    </div>
    {% endfor %}
    <div class="save-bar"><button type="submit" class="btn-primary">Save prices</button></div>
  </form>
  {% endif %}
  <footer>Private to your account</footer>
</div>
</body>
</html>"""


if __name__ == "__main__":
    print("=" * 56)
    print("  Love My Bourbons — dev server")
    print(f"  http://127.0.0.1:{PORT}  (binding 0.0.0.0)")
    print("=" * 56)
    app.run(host=BIND_HOST, port=PORT, debug=False)
