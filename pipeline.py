import argparse
import json
import statistics
import requests
from bs4 import BeautifulSoup
import re
from datetime import datetime
from urllib.parse import urlsplit, parse_qs

import db

headers = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

# eBay sold-price scraping skipped: eBay actively blocks scrapers and reliable
# extraction isn't solvable without a paid API. All market_value figures here
# are asking-price based (retail + auction listings), not realized sale prices.
# Hook for sold-price data: add an "ebay_sold_price" column here when solved.

REQUEST_TIMEOUT = 25


class SourceBlocked(Exception):
    """The site answered with a bot wall (Cloudflare / PerimeterX / 403 / 429).
    We log it and skip the source; we never try to get around it."""


def _fetch(url):
    """GET with the shared headers. Raises SourceBlocked on a bot wall, returns
    None on any other non-200, else the response."""
    response = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
    head = response.text[:4000]
    challenge = ("Just a moment..." in head or "px-captcha" in head
                 or "Attention Required! | Cloudflare" in head)
    if response.status_code in (403, 429) or challenge:
        if "px-captcha" in head:
            kind = "PerimeterX"
        elif "cf-ray" in response.headers or "cloudflare" in head.lower():
            kind = "Cloudflare"
        else:
            kind = "bot wall"
        raise SourceBlocked(f"{kind} {response.status_code}")
    if response.status_code != 200:
        return None
    return response


# --------------------------------------------------------------------------- #
# FX: non-USD sources are converted to USD with rates fetched ONCE per run.
# --------------------------------------------------------------------------- #

_FX_ENDPOINTS = (
    "https://api.frankfurter.app/latest?from=USD",  # ECB reference rates, no key
    "https://open.er-api.com/v6/latest/USD",        # fallback, no key
)
_fx_rates = None  # {currency: units per 1 USD}; {} once every endpoint failed


def fx_rates():
    global _fx_rates
    if _fx_rates is not None:
        return _fx_rates
    for url in _FX_ENDPOINTS:
        host = urlsplit(url).netloc
        try:
            r = requests.get(url, timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            rates = {k.upper(): float(v) for k, v in r.json()["rates"].items()}
        except Exception as e:
            print(f"FX fetch failed ({host}): {type(e).__name__}: {e}")
            continue
        rates["USD"] = 1.0
        _fx_rates = rates
        print(f"FX rates from {host}: 1 USD = {rates.get('GBP')} GBP, {rates.get('EUR')} EUR")
        return _fx_rates
    _fx_rates = {}
    return _fx_rates


def to_usd(amount, currency):
    """USD value of amount in currency, or None when no rate is available
    (a price we can't convert is dropped, never treated as dollars)."""
    currency = (currency or "USD").upper()
    if currency == "USD":
        return amount
    rate = fx_rates().get(currency)
    if not rate:
        return None
    return amount / rate


_CURRENCY_SYMBOLS = {"$": "USD", "£": "GBP", "€": "EUR"}


def _parse_amount(text):
    """'£1,234.56' / '1.234,56 €' / 'USD 99' -> (amount, currency or None)."""
    if not text:
        return None
    currency = next((c for sym, c in _CURRENCY_SYMBOLS.items() if sym in text), None)
    if currency is None:
        currency = next((c for c in ("USD", "GBP", "EUR") if c in text.upper()), None)
    m = re.search(r"\d[\d.,]*", text)
    if not m:
        return None
    num = m.group(0).rstrip(".,")
    if re.search(r",\d{2}$", num):  # European decimal comma
        num = num.replace(".", "").replace(",", ".")
    else:
        num = num.replace(",", "")
    try:
        return float(num), currency
    except ValueError:
        return None


def _jsonld_offer_price(soup):
    """First (price, currency) from a schema.org Offer in the page's JSON-LD."""
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except (ValueError, TypeError):
            continue
        stack = [data]
        while stack:
            node = stack.pop(0)
            if isinstance(node, list):
                stack.extend(node)
                continue
            if not isinstance(node, dict):
                continue
            for k in ("@graph", "offers", "mainEntity"):
                if k in node:
                    stack.append(node[k])
            price = node.get("price", node.get("lowPrice"))
            if price not in (None, "") and "priceCurrency" in node:
                try:
                    return float(str(price).replace(",", "")), node.get("priceCurrency")
                except ValueError:
                    continue
    return None


def get_price_wooden_cork(url):
    if not url:
        return None
    response = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
    if response.status_code != 200:
        return None
    soup = BeautifulSoup(response.text, "html.parser")
    sale_div = soup.find("div", class_="block-price__sale")
    if not sale_div:
        return None
    matches = re.findall(r"\$[\d,]+\.\d{2}", sale_div.get_text())
    if not matches:
        return None
    return float(matches[-1].replace("$", "").replace(",", ""))


def get_price_bbb(url, target_proof=None):
    """Scrape a market estimate from Bottle Blue Book.

    Handles two URL patterns:
      /bottle/NNN/  — individual bottle page; price is in the "Market Data"
                      box-enclosure as a plain h3 ("$215 - $245").
      /group/NN/    — group page listing multiple bottles as card anchors;
                      optionally filtered by proof to pick the right card.
    Returns the midpoint of the price range, or None if nothing is found.
    """
    if not url:
        return None
    response = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
    if response.status_code != 200:
        return None
    soup = BeautifulSoup(response.text, "html.parser")

    # --- Individual bottle page (/bottle/NNN/) ---
    if "/bottle/" in url:
        for box in soup.select("div.box-enclosure"):
            hdr = box.find("h2", class_="box-header")
            if hdr and "Market Data" in hdr.get_text():
                h3 = box.select_one("div.text-center h3.no_margin")
                if h3:
                    matches = re.findall(r"\$[\d,]+", h3.get_text())
                    if len(matches) >= 2:
                        low = float(matches[0].replace("$", "").replace(",", ""))
                        high = float(matches[1].replace("$", "").replace(",", ""))
                        return (low + high) / 2
                    elif len(matches) == 1:
                        return float(matches[0].replace("$", "").replace(",", ""))
        return None

    # --- Group page (/group/NN/) — iterate cards, optionally filter by proof ---
    bottle_boxes = soup.find_all("a", class_="bottle_listings_box")
    for box in bottle_boxes:
        text = box.get_text()
        if target_proof:
            # Numeric, not substring: the DB stores "126.0" while a card reads
            # "Proof: 126", and "Proof: 112.5" must not match a target of "12".
            m = re.search(r"Proof:\s*([\d.]+)", text)
            try:
                if not m or abs(float(m.group(1)) - float(target_proof)) > 0.05:
                    continue
            except ValueError:
                continue
        info_divs = box.find_all("div", class_="listings_box_data_info_subject")
        for div in info_divs:
            if "Market Estimate" in div.get_text():
                matches = re.findall(r"\$[\d,]+", div.get_text())
                if len(matches) >= 2:
                    low = float(matches[0].replace("$", "").replace(",", ""))
                    high = float(matches[1].replace("$", "").replace(",", ""))
                    return (low + high) / 2
                elif len(matches) == 1:
                    return float(matches[0].replace("$", "").replace(",", ""))
    return None


def get_price_barrel_tap(url):
    if not url:
        return None
    response = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
    if response.status_code != 200:
        return None
    soup = BeautifulSoup(response.text, "html.parser")
    price_span = soup.find("span", class_="product__price")
    if not price_span:
        return None
    matches = re.findall(r"\$[\d,]+\.\d{2}", price_span.get_text())
    if not matches:
        return None
    return float(matches[0].replace("$", "").replace(",", ""))


def get_price_keg_n_bottle(url):
    if not url:
        return None
    response = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
    if response.status_code != 200:
        return None
    soup = BeautifulSoup(response.text, "html.parser")
    price_span = soup.find("span", class_="price--highlight")
    if not price_span:
        # price--highlight only exists on a marked-down item; a regular-priced
        # one has a plain span.price. Keg N Bottle is Shopify, so read the
        # product JSON instead of chasing theme markup.
        found = _fetch_shopify(url)
        return found[0] if found else None
    matches = re.findall(r"\$[\d,]+\.\d{2}", price_span.get_text())
    if not matches:
        return None
    return float(matches[0].replace("$", "").replace(",", ""))


# --------------------------------------------------------------------------- #
# Sources 5-9. Each fetch_* returns (amount, currency) or None, and raises
# SourceBlocked on a bot wall. The get_price_* wrappers return USD for callers
# that want one number (the Flask "test URL" button).
# --------------------------------------------------------------------------- #

def _fetch_shopify(url):
    """Flask Fine Wines and Seelbach's are Shopify stores: the product's .js
    endpoint gives prices in cents. Honors ?variant= when the URL pins one,
    else takes the first available variant."""
    if not url:
        return None
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    if "/products/" not in path:
        return None
    response = _fetch(f"{parts.scheme}://{parts.netloc}{path}.js")
    if response is None:
        return None
    product = response.json()
    variants = product.get("variants") or []
    wanted = parse_qs(parts.query).get("variant", [None])[0]
    chosen = next((v for v in variants if str(v.get("id")) == wanted), None) if wanted else None
    if chosen is None:
        chosen = next((v for v in variants if v.get("available")), None) or (
            variants[0] if variants else None)
    cents = chosen.get("price") if chosen else product.get("price")
    if not cents:
        return None
    return float(cents) / 100.0, "USD"


def fetch_flask_fine_wines(url):
    return _fetch_shopify(url)


def fetch_seelbachs(url):
    return _fetch_shopify(url)


def _fetch_html_price(url, default_currency, label_pattern=None):
    """Shared path for the HTML sources: JSON-LD Offer first, then the text
    next to a label like 'Avg Price' / 'Average price'."""
    if not url:
        return None
    response = _fetch(url)
    if response is None:
        return None
    soup = BeautifulSoup(response.text, "html.parser")
    found = _jsonld_offer_price(soup)
    if not found and label_pattern:
        for label in soup.find_all(string=re.compile(label_pattern, re.I)):
            block = label.find_parent(["dt", "div", "li", "tr", "span"])
            if not block:
                continue
            text = block.get_text(" ", strip=True)
            nxt = block.find_next_sibling()
            if nxt is not None:
                text += " " + nxt.get_text(" ", strip=True)
            found = _parse_amount(re.split(label_pattern, text, flags=re.I)[-1])
            if found:
                break
    if not found:
        return None
    amount, currency = found
    return amount, currency or default_currency


def fetch_whisky_exchange(url):
    """The Whisky Exchange (UK, GBP). Product pages carry schema.org JSON-LD."""
    return _fetch_html_price(url, "GBP", r"£")


def fetch_whiskybase(url):
    """Whiskybase (EUR): the community 'Average price' figure on a whisky page."""
    return _fetch_html_price(url, "EUR", r"(?:Average|Shop) price")


def fetch_wine_searcher(url):
    """Wine-Searcher's 'Avg Price (ex-tax)', in the currency the page states."""
    return _fetch_html_price(url, "USD", r"Avg\.? Price(?: \(ex-tax\))?")


def _usd_wrapper(fetch):
    def get_price(url):
        found = fetch(url)
        return to_usd(*found) if found else None
    return get_price


get_price_flask_fine_wines = _usd_wrapper(fetch_flask_fine_wines)
get_price_seelbachs = _usd_wrapper(fetch_seelbachs)
get_price_whisky_exchange = _usd_wrapper(fetch_whisky_exchange)
get_price_whiskybase = _usd_wrapper(fetch_whiskybase)
get_price_wine_searcher = _usd_wrapper(fetch_wine_searcher)


def _usd_source(get_price):
    """Adapt one of the original USD-only scrapers to the (amount, currency) shape."""
    def fetch(url, **kw):
        price = get_price(url, **kw)
        return (price, "USD") if price else None
    return fetch


# (column stem, label, fetch). Stems are db.SOURCE_KEYS: bottles.<stem>_url and
# price_history.<stem>_price.
SOURCES = [
    ("wooden_cork",      "Wooden Cork (retail)",        _usd_source(get_price_wooden_cork)),
    ("bbb",              "Bottle Blue Book (auction)",  _usd_source(get_price_bbb)),
    ("barrel_tap",       "The Barrel Tap (retail)",     _usd_source(get_price_barrel_tap)),
    ("keg_n_bottle",     "Keg N Bottle (retail)",       _usd_source(get_price_keg_n_bottle)),
    ("flask_fine_wines", "Flask Fine Wines (retail)",   fetch_flask_fine_wines),
    ("seelbachs",        "Seelbach's (retail)",         fetch_seelbachs),
    ("whisky_exchange",  "Whisky Exchange (UK retail)", fetch_whisky_exchange),
    ("whiskybase",       "Whiskybase (EU market)",      fetch_whiskybase),
    ("wine_searcher",    "Wine-Searcher (avg)",         fetch_wine_searcher),
]
assert tuple(k for k, _, _ in SOURCES) == db.SOURCE_KEYS


# --------------------------------------------------------------------------- #
# Store-pick premium. Sources list the standard release, not the pick, so a
# store pick's value is ESTIMATED as the standard median x a premium. Kept as
# price_history.estimated_value; market_value stays the plain median.
# --------------------------------------------------------------------------- #

STORE_PICK_PREMIUM = 1.20
_STORE_PICK_RE = re.compile(
    r"store pick|barrel select|private (?:barrel|selection|select)|"
    r"hand[- ]?picked|selected by|barrel #\s*\d+",
    re.I,
)


def is_store_pick(name):
    return bool(_STORE_PICK_RE.search(name or ""))


def pick_premium(bottle):
    """(multiplier, reason) to apply to this bottle's market value, or
    (None, reason) for no premium. A per-bottle pick_premium overrides the
    name-based detection: 1.0 switches it off, any other value applies (also
    to a pick the name doesn't reveal)."""
    raw = str(bottle.get("pick_premium") or "").strip()
    if raw:
        mult = float(raw)
        return (None, "override 1.0 (off)") if mult == 1.0 else (mult, "override")
    if is_store_pick(bottle.get("name")):
        return STORE_PICK_PREMIUM, "store pick (name)"
    return None, "not a store pick"


def process_bottle(bottle, timestamp, dry_run=False):
    """Price one bottle. Returns {'market_value', 'paid', 'sources', 'errors'}
    (market_value None when no source produced a price), or None for a
    skipped (wine) bottle."""
    name = bottle["name"]
    proof = bottle.get("proof") or None

    print(f"\n{name}")
    print("=" * 60)

    # Wine is out of scope for market value for now: the scrapers target
    # whiskey retailers/auction listings, so a wine lookup returns either
    # nothing or an unrelated match. Skip before any HTTP call and write no
    # price_history row, so a wine bottle has no misleading valuation rather
    # than a wrong one.
    if (bottle.get("category") or "bourbon").strip().lower() == "wine":
        print("  Skipped: category 'wine' -- market-value sources are whiskey-only for now.")
        return None

    prices = []
    usd_by_col = {}
    errors = []
    for key, label, fetch in SOURCES:
        url = bottle.get(f"{key}_url")
        if not url:
            continue
        kwargs = {"target_proof": proof} if key == "bbb" else {}
        try:
            found = fetch(url, **kwargs)
        except SourceBlocked as e:
            print(f"  {label:30} BLOCKED ({e}) -- skipped")
            errors.append(f"{key}: blocked ({e})")
            continue
        except Exception as e:
            print(f"  {label:30} ERROR {type(e).__name__}: {e}")
            errors.append(f"{key}: {type(e).__name__}")
            continue
        if not found:
            print(f"  {label:30} FAILED")
            errors.append(f"{key}: no price")
            continue
        amount, currency = found
        currency = (currency or "USD").upper()
        usd = to_usd(amount, currency)
        if usd is None:
            print(f"  {label:30} {amount:,.2f} {currency} -- no FX rate, dropped")
            errors.append(f"{key}: no FX rate for {currency}")
            continue
        if currency == "USD":
            print(f"  {label:30} ${usd:,.2f} [USD]")
        else:
            print(f"  {label:30} ${usd:,.2f} [{currency} {amount:,.2f}]")
        prices.append(usd)
        usd_by_col[f"{key}_price"] = usd

    if not prices:
        print("  No prices available")
        return {"market_value": None, "paid": None, "sources": 0, "errors": errors}

    market_value = statistics.median(prices)
    print("-" * 60)
    print(f"  Market Value (asking, median): ${market_value:,.2f}  (median of {len(prices)})")
    premium, premium_reason = pick_premium(bottle)
    estimated_value = market_value * premium if premium else None
    if estimated_value is not None:
        print(f"  Store-pick estimate:           ${estimated_value:,.2f}  "
              f"(x{premium:g}, {premium_reason}; ESTIMATE)")

    msrp = float(bottle["msrp"]) if bottle.get("msrp") else None
    paid = float(bottle["paid"]) if bottle.get("paid") else None

    if msrp:
        print(f"  MSRP:                          ${msrp:,.2f}")
    if paid:
        print(f"  You Paid:                      ${paid:,.2f}")

    delta_dollar = None
    delta_pct = None
    if paid:
        delta_dollar = market_value - paid
        delta_pct = (delta_dollar / paid) * 100
        sign = "+" if delta_dollar >= 0 else ""
        print(f"  Gain/Loss vs. Paid:            {sign}${delta_dollar:,.2f}  ({sign}{delta_pct:.1f}%)")

    if dry_run:
        print("  (dry run: not saved)")
        return {"market_value": market_value, "paid": paid,
                "sources": len(prices), "errors": errors,
                "estimated_value": estimated_value, "pick_premium": premium}

    # Insert as native types — db wraps it in a single transaction.
    db.append_price_history(
        timestamp=timestamp,
        bottle_id=bottle["bottle_id"],
        prices=usd_by_col,
        market_value=market_value,
        sources_count=len(prices),
        estimated_value=estimated_value,
        pick_premium=premium,
        msrp=msrp,
        paid=paid,
        gain_loss_dollar=delta_dollar,
        gain_loss_pct=delta_pct,
    )

    return {"market_value": market_value, "paid": paid,
            "sources": len(prices), "errors": errors,
            "estimated_value": estimated_value, "pick_premium": premium}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bottles", nargs="+", metavar="BOTTLE_ID",
                    help="price only these bottles (default: every active bottle)")
    ap.add_argument("--dry-run", action="store_true",
                    help="look prices up and print them; write nothing to the database")
    args = ap.parse_args()

    # Idempotent: adds the source 5-9 / store-pick columns on an older DB.
    if not args.dry_run:
        db.init_db()
    # Pricing is owner-agnostic: price EVERY user's active bottles (unscoped).
    bottles = db.get_all_active_for_pricing()
    if args.bottles:
        wanted = set(args.bottles)
        missing = wanted - {b["bottle_id"] for b in bottles}
        if missing:
            raise SystemExit(f"not active bottles: {', '.join(sorted(missing))}")
        bottles = [b for b in bottles if b["bottle_id"] in wanted]

    timestamp = datetime.now().isoformat(timespec="seconds")
    print(f"Loaded {len(bottles)} active bottles from the database")
    print(f"Run timestamp: {timestamp}")

    total_value = 0
    total_paid = 0

    priced, attempted, failed = 0, 0, []
    for bottle in bottles:
        # One bottle failing (a dropped database connection, an odd value) must
        # not cost every bottle after it its weekly price.
        try:
            result = process_bottle(bottle, timestamp, dry_run=args.dry_run)
        except Exception as e:  # noqa: BLE001 -- unattended run: log and go on
            print(f"  BOTTLE FAILED {bottle['bottle_id']}: {type(e).__name__}: {e}")
            failed.append(bottle["bottle_id"])
            attempted += 1
            continue
        if result is not None:
            attempted += 1
            priced += result["market_value"] is not None
        if result and result["market_value"] is not None and result["paid"]:
            total_value += result["market_value"]
            total_paid += result["paid"]

    if total_paid > 0:
        print("\n" + "=" * 60)
        print("COLLECTION SUMMARY")
        print("=" * 60)
        print(f"  Total Paid:        ${total_paid:,.2f}")
        print(f"  Current Value:     ${total_value:,.2f}")
        delta = total_value - total_paid
        pct = (delta / total_paid) * 100
        sign = "+" if delta >= 0 else ""
        print(f"  Total Gain/Loss:   {sign}${delta:,.2f}  ({sign}{pct:.1f}%)")
        if not args.dry_run:
            print("\nHistory logged to: price_history")

    print(f"\nPriced {priced} of {attempted} bottles; {len(failed)} failed.")
    # A non-zero exit shows as a failed run in the scheduler.
    if failed or (attempted and not priced):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
