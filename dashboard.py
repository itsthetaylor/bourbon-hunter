"""
dashboard.py — the collection page's numbers: totals, gain/loss, the weekly
value history, top lists, search/sort and the CSV export.

Pure functions over the dicts db.py returns (CSV-shaped: strings, "" for
blank). No database and no Flask here, so everything is directly testable.

"Value" everywhere means the store-pick estimate where one exists, otherwise
the median asking price.
"""

import csv
import io
import math
import re
from datetime import date, timedelta

SORTS = (
    ("brand",  "Brand"),
    ("value",  "Value"),
    ("gain",   "Gain"),
    ("name",   "Name"),
    ("recent", "Recently added"),
)
SORT_KEYS = tuple(k for k, _ in SORTS)
MAX_PAID = 1_000_000


def num(v):
    """"1549.99" -> 1549.99; blank or unparseable -> None."""
    try:
        n = float(str(v).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def money(v, signed=False):
    """1549.99 -> "$1,550"; signed=True adds + / − for gains and losses."""
    if v is None:
        return "—"
    whole = int(math.floor(abs(v) + 0.5))
    text = f"${whole:,}"
    if signed and whole:
        return ("+" if v > 0 else "−") + text
    return "−" + text if v < 0 and whole else text


def percent(v):
    if v is None:
        return ""
    r = int(math.floor(abs(v) + 0.5))
    if not r:
        return "0%"
    return ("+" if v > 0 else "−") + f"{r:,}%"


# --------------------------------------------------------------------------- #
# Per bottle, per card, whole collection
# --------------------------------------------------------------------------- #

def bottle_metrics(bottle, snap):
    """Value, gain and data quality for one bottle and its latest snapshot."""
    snap = snap or {}
    market = num(snap.get("market_value"))
    estimate = num(snap.get("estimated_value"))
    value = estimate if estimate is not None else market
    paid = num(bottle.get("paid"))
    gain = value - paid if value is not None and paid is not None else None
    sources = int(num(snap.get("sources_count")) or 0) if value is not None else 0
    return {
        "value":       value,
        "market":      market,
        "is_estimate": estimate is not None,
        "premium":     snap.get("pick_premium") or "",
        "paid":        paid,
        "gain":        gain,
        "gain_pct":    (gain / paid * 100) if gain is not None and paid else None,
        "sources":     sources,
        "limited":     sources == 1,
        "priced_on":   (snap.get("timestamp") or "")[:10] if value is not None else "",
        "priced_label": _pretty_date(snap.get("timestamp")) if value is not None else "",
    }


def _pretty_date(s):
    day = _day(s)
    return f"{day:%b} {day.day}, {day.year}" if day else ""


def all_metrics(bottles, market):
    return {b["bottle_id"]: bottle_metrics(b, market.get(b["bottle_id"])) for b in bottles}


def summary(bottles, metrics):
    """Totals for the summary box. Gain/loss compares only bottles that have
    BOTH a paid price and a value, so a missing price never reads as profit."""
    ms = [metrics[b["bottle_id"]] for b in bottles]
    valued = [m for m in ms if m["value"] is not None]
    paid = [m for m in ms if m["paid"] is not None]
    both = [m for m in ms if m["gain"] is not None]
    both_paid = sum(m["paid"] for m in both)
    gain = sum(m["gain"] for m in both) if both else None
    return {
        "count":        len(ms),
        "valued":       len(valued),
        "total_value":  sum(m["value"] for m in valued) if valued else None,
        "paid_count":   len(paid),
        "total_paid":   sum(m["paid"] for m in paid) if paid else None,
        "missing_paid": len(ms) - len(paid),
        "compared":     len(both),
        "compared_paid":  both_paid if both else None,
        "compared_value": sum(m["value"] for m in both) if both else None,
        "gain":         gain,
        "gain_pct":     (gain / both_paid * 100) if both and both_paid else None,
        "estimates":    sum(1 for m in valued if m["is_estimate"]),
        "limited":      sum(1 for m in valued if m["limited"]),
        "priced_on":    max((m["priced_on"] for m in valued), default=""),
    }


def product_groups(bottles):
    """Bottles of the same product share a card. Preserves order."""
    groups = {}
    for b in bottles:
        groups.setdefault(b.get("product_key") or b.get("bottle_id"), []).append(b)
    return list(groups.values())


def group_info(group, metrics):
    """Card headline for a product group: the first unit that has a value, and
    gain summed over the units that have both numbers."""
    ms = [metrics[b["bottle_id"]] for b in group]
    head = next((m for m in ms if m["value"] is not None), ms[0])
    both = [m for m in ms if m["gain"] is not None]
    paid = sum(m["paid"] for m in both)
    gain = sum(m["gain"] for m in both) if both else None
    return dict(
        head,
        units=len(ms),
        gain=gain,
        gain_pct=(gain / paid * 100) if both and paid else None,
        gain_units=len(both),
        paid_total=paid if both else None,
        best_value=max((m["value"] for m in ms if m["value"] is not None), default=None),
        any_paid=any(m["paid"] is not None for m in ms),
        seq=max((b.get("seq") or 0) for b in group),
    )


# --------------------------------------------------------------------------- #
# Search and sort
# --------------------------------------------------------------------------- #

def _fold(s):
    """Case, apostrophes and dots don't matter: "blantons" finds "Blanton's",
    "eh taylor" finds "E.H. Taylor"."""
    return re.sub(r"['’.]", "", (s or "").casefold())


def matches(bottle, query):
    words = _fold(query).split()
    if not words:
        return True
    hay = _fold(" ".join(str(bottle.get(k) or "") for k in
                         ("name", "proof", "batch", "bottle_code")))
    return all(w in hay for w in words)


def sort_groups(groups, sort, metrics):
    """Flat card order for a non-default sort. Cards without the number being
    sorted on go last, alphabetically."""
    def name(g):
        return (g[0].get("name") or "").casefold()

    if sort == "name":
        return sorted(groups, key=name)
    if sort == "recent":
        return sorted(groups, key=lambda g: -group_info(g, metrics)["seq"])
    if sort in ("value", "gain"):
        field = "best_value" if sort == "value" else "gain"

        def key(g):
            v = group_info(g, metrics)[field]
            return (v is None, -(v or 0), name(g))
        return sorted(groups, key=key)
    return list(groups)


# --------------------------------------------------------------------------- #
# Top lists
# --------------------------------------------------------------------------- #

def short_name(name):
    return re.sub(r"\s*\([^)]*\)", "", name or "").strip() or (name or "")


def _top(bottles, metrics, field, n, keep=lambda v: True):
    """Best bottle of each product by `field`, so two of the same bottle don't
    take two places."""
    out = []
    for g in product_groups(bottles):
        scored = [(metrics[b["bottle_id"]], b) for b in g]
        scored = [(m, b) for m, b in scored if m[field] is not None and keep(m[field])]
        if not scored:
            continue
        m, b = max(scored, key=lambda x: x[0][field])
        out.append(dict(m, name=short_name(b["name"]), proof=b.get("proof") or "",
                        units=len(g), anchor=b.get("product_key") or b["bottle_id"]))
    out.sort(key=lambda r: (-r[field], r["name"].casefold()))
    return out[:n]


def top_valuable(bottles, metrics, n=5):
    return _top(bottles, metrics, "value", n)


def top_gainers(bottles, metrics, n=5):
    return _top(bottles, metrics, "gain", n, keep=lambda v: v > 0)


# --------------------------------------------------------------------------- #
# Weekly value history
# --------------------------------------------------------------------------- #

def _day(s):
    try:
        return date.fromisoformat((s or "")[:10])
    except ValueError:
        return None


def _monday(d):
    return d - timedelta(days=d.weekday())


def weekly_series(history, bottles):
    """[{'week': monday, 'value': total, 'bottles': n}] from the first week
    with a price to the last week with one.

    A bottle counts from its first recorded price (nothing is back-filled),
    carries its last known price forward, and stops counting from the week it
    was drunk or sold. There are no points after the latest pricing run."""
    priced = {}
    for row in history:
        day = _day(row.get("timestamp"))
        value = num(row.get("estimated_value"))
        if value is None:
            value = num(row.get("market_value"))
        if day is None or value is None:
            continue
        priced.setdefault(row["bottle_id"], []).append((row["timestamp"], day, value))
    held = {b["bottle_id"]: b for b in bottles}
    priced = {bid: sorted(v, key=lambda x: x[0]) for bid, v in priced.items() if bid in held}
    if not priced:
        return []

    week = _monday(min(v[0][1] for v in priced.values()))
    last = _monday(max(v[-1][1] for v in priced.values()))
    out = []
    while week <= last:
        end = week + timedelta(days=6)
        total, n = 0.0, 0
        for bid, points in priced.items():
            b = held[bid]
            if (b.get("status") or "active") != "active":
                gone = _day(b.get("date_resolved"))
                if gone is None or gone <= end:
                    continue
            known = [value for _, day, value in points if day <= end]
            if known:
                total += known[-1]
                n += 1
        if n:
            out.append({"week": week, "value": round(total, 2), "bottles": n})
        week += timedelta(days=7)
    return out


def _nice_ceiling(v):
    if v <= 0:
        return 100
    step = 10 ** math.floor(math.log10(v))
    for m in (1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
        if v <= m * step:
            return m * step
    return 10 * step


def chart(series, width=340, height=170):
    """SVG geometry for the value line. The axis starts at zero so a small
    move never looks like a big one. One point sits in the middle."""
    if not series:
        return None
    left, right, top, bottom = 46, 14, 26, 26
    w, h = width - left - right, height - top - bottom
    ceiling = _nice_ceiling(max(p["value"] for p in series) * 1.2)   # room for the label
    n = len(series)
    points = []
    for i, p in enumerate(series):
        x = left + (w / 2 if n == 1 else w * i / (n - 1))
        y = top + h * (1 - p["value"] / ceiling)
        points.append(dict(p, x=round(x, 1), y=round(y, 1),
                           label=f"{p['week']:%b} {p['week'].day}", amount=money(p["value"])))

    def short(v):
        return "$0" if not v else (f"${v / 1000:g}k" if v >= 1000 else f"${v:g}")

    line = " ".join(f"{'M' if i == 0 else 'L'}{p['x']},{p['y']}" for i, p in enumerate(points))
    base = top + h
    return {
        "width": width, "height": height, "left": left, "right": width - right, "base": base,
        "points": points,
        "line": line,
        "area": f"{line} L{points[-1]['x']},{base} L{points[0]['x']},{base} Z" if n > 1 else "",
        "ticks": [{"y": round(top + h * (1 - f), 1), "label": short(ceiling * f)}
                  for f in (0, 0.5, 1)],
        "first": points[0], "last": points[-1], "single": n == 1,
        "change": points[-1]["value"] - points[0]["value"] if n > 1 else None,
    }


# --------------------------------------------------------------------------- #
# Paid prices and CSV export
# --------------------------------------------------------------------------- #

def parse_paid(raw):
    """A typed price -> float, None when blank. Raises ValueError otherwise."""
    s = re.sub(r"(?i)usd|[$,\s]", "", raw or "")
    if not s:
        return None
    if not re.fullmatch(r"\d+(\.\d{1,2})?|\.\d{1,2}", s):
        raise ValueError("enter a number like 59.99")
    v = float(s)
    if v > MAX_PAID:
        raise ValueError("that is more than $1,000,000")
    return v


CSV_COLUMNS = (
    "Name", "Category", "Proof", "Batch", "Bottle code", "Volume (ml)", "Paid (USD)",
    "MSRP (USD)", "Current value (USD)", "How the value was worked out",
    "Price sources", "Priced on", "Date acquired", "Bottle ID",
)


def _cell(v):
    """Stop a spreadsheet running a bottle name or code as a formula."""
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def export_csv(bottles, metrics):
    """The collection for an insurer: one row per physical bottle. Starts with
    a byte-order mark so Excel reads the accents and symbols correctly."""
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\r\n")
    w.writerow(CSV_COLUMNS)
    for b in bottles:
        m = metrics[b["bottle_id"]]
        if m["value"] is None:
            basis = "Not priced"
        elif m["is_estimate"]:
            basis = f"Estimate: standard release asking price x{m['premium']} (store pick)"
        else:
            basis = "Median asking price"
        w.writerow([_cell(x) for x in (
            b.get("name"), b.get("category"), b.get("proof"), b.get("batch"),
            b.get("bottle_code"), b.get("volume_ml"), b.get("paid"), b.get("msrp"),
            "" if m["value"] is None else f"{m['value']:.2f}", basis,
            m["sources"] or "", m["priced_on"], b.get("date_acquired"), b.get("bottle_id"),
        )])
    return "\ufeff" + out.getvalue()
