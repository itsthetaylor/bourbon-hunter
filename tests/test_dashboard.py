"""Collection summary, weekly graph, top lists, search/sort, paid prices and
CSV export. No database: the pure functions are tested directly and the routes
run against an in-memory fake."""
import copy
import csv
import io
import os
import re
from datetime import date

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://unused:unused@127.0.0.1:1/unused")
os.environ.setdefault("FLASK_SECRET_KEY", "test-only-secret")

import dashboard  # noqa: E402
import db  # noqa: E402
import flask_app  # noqa: E402


def bottle(bid, name, paid="", seq=1, **kw):
    b = {"bottle_id": bid, "product_key": kw.pop("product_key", bid), "name": name, "paid": paid,
         "seq": seq, "proof": "", "batch": "", "bottle_code": "", "msrp": "", "status": "active",
         "category": "bourbon", "volume_ml": 750, "date_acquired": "", "date_resolved": "",
         "sale_price": "", "pick_premium": "", **{c: "" for c in db.URL_COLS}}
    b.update(kw)
    return b


def snap(bid, value, sources=3, when="2026-12-21T10:00:00", estimate="", premium=""):
    return {"bottle_id": bid, "timestamp": when, "market_value": f"{value:.2f}",
            "sources_count": str(sources), "estimated_value": estimate, "pick_premium": premium}


# one gainer, one loser, a store pick with no paid price, one never priced
BOTTLES = [
    bottle("up", "Eagle Rare 10", paid="40.00", seq=1),
    bottle("down", "Weller Full Proof", paid="200.00", seq=2),
    bottle("pick", "Blanton's Gold (Store Pick)", seq=3),
    bottle("none", "E.H. Taylor Rye", paid="50.00", seq=4),
]
MARKET = {
    "up": snap("up", 100),
    "down": snap("down", 150, sources=1),
    "pick": snap("pick", 100, estimate="120.00", premium="1.2"),
}


def metrics():
    return dashboard.all_metrics(BOTTLES, MARKET)


# ----- totals --------------------------------------------------------------- #

def test_estimate_is_the_value_when_present():
    m = metrics()
    assert m["pick"]["value"] == 120 and m["pick"]["is_estimate"] and m["pick"]["market"] == 100
    assert m["up"]["value"] == 100 and not m["up"]["is_estimate"]


def test_summary_compares_only_bottles_with_both_numbers():
    s = dashboard.summary(BOTTLES, metrics())
    assert s["count"] == 4 and s["valued"] == 3
    assert s["total_value"] == 370                       # 100 + 150 + 120
    assert s["total_paid"] == 290 and s["paid_count"] == 3
    # "pick" has no paid price and "none" has no value: neither is compared.
    assert s["compared"] == 2 and s["compared_paid"] == 240 and s["compared_value"] == 250
    assert s["gain"] == 10 and s["gain_pct"] == pytest.approx(10 / 240 * 100)
    assert s["estimates"] == 1 and s["limited"] == 1 and s["missing_paid"] == 1


def test_summary_with_nothing_to_compare():
    s = dashboard.summary([bottle("x", "X")], dashboard.all_metrics([bottle("x", "X")], {}))
    assert s["gain"] is None and s["gain_pct"] is None and s["total_value"] is None


def test_gift_counts_as_gain_without_a_percentage():
    b = [bottle("g", "Gift", paid="0.00")]
    s = dashboard.summary(b, dashboard.all_metrics(b, {"g": snap("g", 80)}))
    assert s["gain"] == 80 and s["gain_pct"] is None


def test_money_and_percent_formatting():
    assert dashboard.money(1549.99) == "$1,550"
    assert dashboard.money(None) == "—"
    assert dashboard.money(10, signed=True) == "+$10"
    assert dashboard.money(-50, signed=True) == "−$50"
    assert dashboard.money(0.2, signed=True) == "$0"
    assert dashboard.percent(-25.4) == "−25%" and dashboard.percent(None) == ""


def test_group_gain_sums_the_units_that_have_both():
    two = [bottle("a", "EH Taylor", paid="90.00", product_key="eh"),
           bottle("b", "EH Taylor", product_key="eh")]
    m = dashboard.all_metrics(two, {"a": snap("a", 130), "b": snap("b", 130)})
    info = dashboard.group_info(two, m)
    assert info["units"] == 2 and info["gain_units"] == 1 and info["gain"] == 40


# ----- search, sort, top lists ---------------------------------------------- #

def test_search_ignores_case_apostrophes_and_dots():
    assert dashboard.matches(BOTTLES[2], "BLANTONS gold")
    assert dashboard.matches(BOTTLES[3], "eh taylor")
    assert not dashboard.matches(BOTTLES[0], "weller")
    assert dashboard.matches(BOTTLES[0], "  ")


@pytest.mark.parametrize("sort,order", [
    ("value",  ["down", "pick", "up", "none"]),   # never priced goes last
    ("gain",   ["up", "down", "pick", "none"]),   # no gain figure goes last, A-Z
    ("name",   ["pick", "none", "up", "down"]),
    ("recent", ["none", "pick", "down", "up"]),
])
def test_sorting(sort, order):
    groups = dashboard.product_groups(BOTTLES)
    assert [g[0]["bottle_id"] for g in dashboard.sort_groups(groups, sort, metrics())] == order


def test_top_lists():
    m = metrics()
    assert [r["anchor"] for r in dashboard.top_valuable(BOTTLES, m)] == ["down", "pick", "up"]
    assert [r["anchor"] for r in dashboard.top_gainers(BOTTLES, m)] == ["up"]   # losers aren't gainers


def test_top_list_shows_a_duplicate_product_once_and_caps_at_five():
    many = [bottle(f"b{i}", f"Bottle {i}") for i in range(7)]
    many += [bottle("dup", "Bottle 6", product_key="b6")]
    m = dashboard.all_metrics(many, {b["bottle_id"]: snap(b["bottle_id"], 10 + i)
                                     for i, b in enumerate(many)})
    top = dashboard.top_valuable(many, m)
    assert len(top) == 5 and top[0]["units"] == 2
    assert len({r["anchor"] for r in top}) == 5


# ----- weekly history ------------------------------------------------------- #

def test_no_history_means_no_points():
    assert dashboard.weekly_series([], BOTTLES) == []
    assert dashboard.chart([]) is None


def test_one_week_gives_one_centred_point_and_latest_row_wins():
    rows = [snap("up", 90, when="2026-12-21T09:00:00"), snap("up", 100, when="2026-12-22T09:00:00")]
    series = dashboard.weekly_series(rows, BOTTLES)
    assert series == [{"week": date(2026, 12, 21), "value": 100.0, "bottles": 1}]
    c = dashboard.chart(series)
    assert c["single"] and c["area"] == "" and c["change"] is None
    assert c["points"][0]["x"] == pytest.approx((c["left"] + c["right"]) / 2, abs=0.5)


def test_weeks_carry_the_last_price_forward_without_backfilling():
    rows = [
        snap("up", 100, when="2026-12-07T00:00:00"),
        snap("down", 150, when="2026-12-23T00:00:00"),   # first seen in week 3
        snap("up", 130, when="2026-12-28T00:00:00"),
    ]
    series = dashboard.weekly_series(rows, BOTTLES)
    assert [(p["week"].isoformat(), p["value"], p["bottles"]) for p in series] == [
        ("2026-12-07", 100.0, 1),
        ("2026-12-14", 100.0, 1),        # no run: carried forward
        ("2026-12-21", 250.0, 2),        # "down" is not back-filled earlier
        ("2026-12-28", 280.0, 2),
    ]


def test_a_drunk_bottle_leaves_from_that_week():
    gone = [bottle("up", "A", status="consumed", date_resolved="2026-12-16"), bottle("down", "B")]
    rows = [snap("up", 100, when="2026-12-07T00:00:00"), snap("down", 50, when="2026-12-07T00:00:00"),
            snap("down", 50, when="2026-12-21T00:00:00")]
    assert [p["value"] for p in dashboard.weekly_series(rows, gone)] == [150.0, 50.0, 50.0]


def test_history_uses_the_store_pick_estimate():
    rows = [snap("pick", 100, estimate="120.00")]
    assert dashboard.weekly_series(rows, BOTTLES)[0]["value"] == 120.0


# ----- paid prices and CSV -------------------------------------------------- #

@pytest.mark.parametrize("raw,value", [
    ("59.99", 59.99), ("$1,299", 1299), (" 0 ", 0), ("", None), (".5", 0.5), ("45 USD", 45),
])
def test_parse_paid(raw, value):
    assert dashboard.parse_paid(raw) == value


@pytest.mark.parametrize("raw", ["abc", "-5", "nan", "inf", "1e9", "12.345", "2000000"])
def test_parse_paid_rejects(raw):
    with pytest.raises(ValueError):
        dashboard.parse_paid(raw)


def read_csv(text):
    assert text.startswith("\ufeff")
    return list(csv.DictReader(io.StringIO(text[1:])))


def test_csv_has_one_row_per_bottle_and_labels_estimates():
    rows = read_csv(dashboard.export_csv(BOTTLES, metrics()))
    by = {r["Bottle ID"]: r for r in rows}
    assert len(rows) == 4
    assert by["pick"]["Current value (USD)"] == "120.00"
    assert by["pick"]["How the value was worked out"].startswith("Estimate")
    assert by["up"]["How the value was worked out"] == "Median asking price"
    assert by["none"]["Current value (USD)"] == "" and \
        by["none"]["How the value was worked out"] == "Not priced"


def test_csv_neutralises_spreadsheet_formulas():
    b = [bottle("f", '=HYPERLINK("http://x")', bottle_code="+1234")]
    row = read_csv(dashboard.export_csv(b, dashboard.all_metrics(b, {})))[0]
    assert row["Name"].startswith("'=") and row["Bottle code"] == "'+1234"


# ----- routes --------------------------------------------------------------- #

class FakeDB:
    def __init__(self):
        self.bottles = {1: copy.deepcopy(BOTTLES),
                        2: [bottle("theirs", "Somebody Elses Secret", paid="")]}
        self.history = [dict(v) for v in MARKET.values()]
        self.writes = []

    def get_user_by_id(self, uid):
        return {"id": uid, "email": f"u{uid}@example.com", "is_admin": uid == 1, "password_hash": ""}

    def get_all_bottles(self, uid):
        return self.bottles[uid]

    def get_active_bottles(self, uid):
        return [b for b in self.bottles[uid] if b["status"] == "active"]

    def latest_market_values(self, uid):
        ids = {b["bottle_id"] for b in self.bottles[uid]}
        return {r["bottle_id"]: r for r in self.history if r["bottle_id"] in ids}

    def price_history_rows(self, uid):
        return list(self.latest_market_values(uid).values())

    def set_paid_prices(self, uid, prices):
        self.writes.append((uid, dict(prices)))
        n = 0
        for b in self.bottles[uid]:
            if b["bottle_id"] in prices and not b["paid"]:
                b["paid"] = f"{prices[b['bottle_id']]:.2f}"
                n += 1
        return n


@pytest.fixture
def fake(monkeypatch):
    f = FakeDB()
    for name in ("get_user_by_id", "get_all_bottles", "get_active_bottles",
                 "latest_market_values", "price_history_rows", "set_paid_prices"):
        monkeypatch.setattr(db, name, getattr(f, name))

    def no_database():
        raise AssertionError("a test reached the real database")
    monkeypatch.setattr(db, "connect", no_database)
    return f


def client(user_id=1):
    c = flask_app.app.test_client()
    if user_id:
        with c.session_transaction() as s:
            s["_user_id"] = str(user_id)
    return c


def text(resp):
    return resp.get_data(as_text=True)


def test_home_shows_summary_graph_and_tags(fake):
    r = client().get("/collection")
    html = text(r)
    assert r.status_code == 200
    for needed in ("Collection value", "$370", "compares only the 2 bottles", "Value by week",
                   "First week of tracking", "Most valuable", "Biggest gainers",
                   "limited data", "Add 1 missing prices", "Download CSV"):
        assert needed in html, needed


def test_home_search_and_sort(fake):
    html = text(client().get("/collection?q=weller"))
    cards = re.findall(r'<div class="card" id="([^"]+)"', html)
    assert cards == ["down"] and "1 of 4 bottles match" in html
    assert "$370" in html                                   # totals stay whole-collection
    cards = re.findall(r'<div class="card" id="([^"]+)"', text(client().get("/collection?sort=value")))
    assert cards == ["down", "pick", "up", "none"]
    assert "No bottles match" in text(client().get("/collection?q=zzz"))
    assert client().get("/collection?sort=bogus").status_code == 200


def test_search_text_is_escaped(fake):
    html = text(client().get("/collection?q=%3Cscript%3Ealert(1)%3C/script%3E"))
    assert "<script>alert(1)" not in html


def test_home_with_no_prices_at_all(fake):
    fake.history = []
    html = text(client().get("/collection"))
    assert "No prices collected yet" in html and "0 of 4 bottles priced" in html


@pytest.mark.parametrize("path", ["/paid", "/export.csv", "/collection"])
def test_new_pages_require_login(fake, path):
    r = client(None).get(path)
    assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_paid_page_lists_only_missing_prices(fake):
    html = text(client().get("/paid"))
    assert re.findall(r'name="paid__([^"]+)"', html) == ["pick"]


def test_paid_page_saves(fake):
    r = client().post("/paid", data={"paid__pick": "$110"})
    assert r.status_code == 302 and "saved=1" in r.headers["Location"]
    assert fake.writes == [(1, {"pick": 110.0})]
    assert "Every bottle has a price paid" in text(client().get("/paid?saved=1"))


def test_paid_page_saves_nothing_if_any_box_is_bad(fake):
    fake.bottles[1][0]["paid"] = ""
    r = client().post("/paid", data={"paid__up": "55", "paid__pick": "lots"})
    assert r.status_code == 400 and fake.writes == []
    assert 'value="55"' in text(r) and 'value="lots"' in text(r)    # nothing typed is lost


def test_paid_page_ignores_other_users_and_already_priced_bottles(fake):
    client().post("/paid", data={"paid__theirs": "1", "paid__up": "999", "paid__pick": ""})
    assert fake.writes == [(1, {})]
    assert fake.bottles[1][0]["paid"] == "40.00" and fake.bottles[2][0]["paid"] == ""


def test_csv_download_is_private_to_the_user(fake):
    r = client().get("/export.csv")
    assert r.headers["Content-Type"].startswith("text/csv")
    assert "attachment; filename=" in r.headers["Content-Disposition"]
    assert r.headers["Cache-Control"] == "no-store"
    body = text(r)
    assert "Eagle Rare 10" in body and "Somebody Elses Secret" not in body
    assert "Somebody Elses Secret" in text(client(2).get("/export.csv"))


# ----- phone readability ---------------------------------------------------- #

def _luminance(hex_colour):
    def channel(c):
        c = int(c, 16) / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (channel(hex_colour[i:i + 2]) for i in (1, 3, 5))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


@pytest.mark.parametrize("css", ["BASE_CSS", "PREMIUM_CSS"])
def test_text_colours_are_readable_on_the_dark_background(css):
    """WCAG AA (4.5:1) for every text colour, against the lightest surface."""
    colours = set(re.findall(r"(?<![-\w])color:\s*(#[0-9a-fA-F]{6})", getattr(flask_app, css)))
    colours -= {"#0b0705"}                       # dark text on the gold buttons
    surface = _luminance("#2d1a0e")
    bad = {c: round((_luminance(c) + 0.05) / (surface + 0.05), 2) for c in colours
           if (_luminance(c) + 0.05) / (surface + 0.05) < 4.5}
    assert not bad


def test_every_page_sets_a_phone_viewport():
    for name in dir(flask_app):
        if name.endswith("_TEMPLATE"):
            assert "width=device-width" in getattr(flask_app, name), name


def test_background_glow_is_not_stretched_with_the_page():
    body = flask_app.PREMIUM_CSS.split("\nbody {")[1].split("}")[0]
    assert "gradient" not in body


# ----- preview safety ------------------------------------------------------- #

def test_preview_server_cannot_reach_a_database():
    """The local preview must disable the real database, whatever .env says."""
    src = open(os.path.join(os.path.dirname(__file__), "..", "preview", "serve.py"),
               encoding="utf-8").read()
    assert '@127.0.0.1:1/preview' in src and "db.connect = refuse" in src
    assert 'host="127.0.0.1"' in src
    snap_src = open(os.path.join(os.path.dirname(__file__), "..", "preview", "snapshot.py"),
                    encoding="utf-8").read()
    assert "default_transaction_read_only=on" in snap_src
