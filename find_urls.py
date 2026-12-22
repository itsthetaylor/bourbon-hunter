"""
find_urls.py — fill in price-source URLs for active bottles via SerpApi.

For each active bourbon/spirit bottle owned by OWNER_ID, Google (through
SerpApi) is searched for the bottle on each of the nine pipeline sources, and
the best CONFIDENT match per site is written to bottles.<source>_url. When a
match is uncertain the site is left blank: a missing URL costs one price
source, a wrong URL silently corrupts the median.

A candidate is accepted only when:
  * its URL is a product page for that site (pattern per site below);
  * every number in the bottle's core name (ages, "107", chapter numbers) is in
    the candidate, and most of the core words are;
  * it carries no variant marker the bottle lacks ("gold", "jr", "rye",
    "single", an age the bottle isn't, a different Van Winkle lot, ...);
  * volume: a stated volume must equal the bottle's, and with no stated
    volume only a 750ml bottle on a US site is accepted -- a 1L bottle needs
    an explicit 1L listing, and the UK/EU sites default to 70cl;
  * proof: a stated proof must match, except on batch-variable releases
    (barrel proof / cask strength / batch codes), where another batch of the
    same release is accepted.

Shopify /products/ candidates are checked against the store's own product JSON
(title + variant names), so a dead or mis-titled Google result is caught.

SerpApi's free plan is 250 searches/month and 50/hour, so each bottle gets ONE
query with all nine sites OR'd together, and per-site matches are picked from
its results. Only sites with no hit get a single-site fallback query, and only
sites we can actually price (the three Cloudflare/PerimeterX-walled sites are
never followed up). Every response is cached in data/.serpapi_cache.json and
every cached result for a bottle is considered, so a rerun costs nothing and
spends new searches only on what is still unmatched. --budget caps NEW
searches per run (default 45, under the hourly limit).

Only EMPTY url columns are written; a URL already on a bottle is never replaced.

url_blocklist.json lists, per bottle_id, URLs that must never be matched to
it again (a page that passed the matcher but prices the wrong thing). Add one
with --block, which also clears it from the bottle if it is the current URL.

Usage:  python find_urls.py [--dry-run] [--budget N] [--bottles ID ...]
        python find_urls.py --block BOTTLE_ID URL
"""

import argparse
import json
import os
import re
import sys
from urllib.parse import urlsplit, parse_qs, unquote

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

import db
import pipeline

load_dotenv()

OWNER_ID = 1
CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", ".serpapi_cache.json")
BLOCKLIST_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "url_blocklist.json")

# (stem, short label, domain, product-path regex). Stems are db.SOURCE_KEYS.
SITES = [
    ("wooden_cork",      "WCork",  "woodencork.com",        r"^/products/[^/]+$"),
    ("bbb",              "BBB",    "bottlebluebook.com",    r"^/(bottle|group)/\d+"),
    ("barrel_tap",       "BTap",   "thebarreltap.com",      r"^/products/[^/]+$"),
    ("keg_n_bottle",     "KegNB",  "kegnbottle.com",        r"^/products/[^/]+$"),
    ("flask_fine_wines", "Flask",  "flaskfinewines.com",    r"^/products/[^/]+$"),
    ("seelbachs",        "Seelb",  "seelbachs.com",         r"^/products/[^/]+$"),
    ("whisky_exchange",  "TWE",    "thewhiskyexchange.com", r"^/p/\d+"),
    ("whiskybase",       "WBase",  "whiskybase.com",        r"^/whiskies/whisky/\d+"),
    ("wine_searcher",    "WSrch",  "wine-searcher.com",     r"^/find/[^/]+"),
]
assert tuple(s[0] for s in SITES) == db.SOURCE_KEYS
SITE_BY_KEY = {s[0]: s for s in SITES}

ALL_SITES = tuple(s[0] for s in SITES)
# Single-site fallback order. The walled sites are left out: their pages
# can't be priced, so a follow-up search for them is wasted budget.
FOLLOW_UP_SITES = ("keg_n_bottle", "bbb", "wooden_cork", "flask_fine_wines",
                   "seelbachs", "barrel_tap")
# Sites whose listings default to 70cl: no stated volume means no match.
METRIC_DEFAULT_SITES = {"whisky_exchange", "whiskybase"}

# Words that say nothing about WHICH bottle it is.
GENERIC = {
    "kentucky", "straight", "bourbon", "whiskey", "whisky", "the", "of", "and",
    "a", "an", "by", "year", "years", "yr", "yrs", "old", "aged", "proof", "pf",
    "ml", "l", "cl", "liter", "litre", "bottle", "bottled", "rip", "w", "wl",
    "original", "wheated", "blend", "blended", "whiskeys", "whiskies", "american",
    "distillery", "co", "company", "spirits", "spirit", "s",
}
# Shop / page furniture in titles.
NOISE = {
    "buy", "online", "shop", "price", "prices", "delivery", "shipping", "sale",
    "store", "stores", "find", "best", "deals", "reviews", "review", "rating",
    "ratings", "keg", "n", "wooden", "cork", "barrel", "tap", "flask", "fine",
    "wines", "wine", "searcher", "seelbach", "seelbachs", "whiskybase",
    "exchange", "blue", "book", "market", "value", "values", "estimate", "com",
    "usa", "us", "in", "for", "with", "from", "at", "on", "to", "abv", "alc",
    "vol", "750", "750ml", "1l", "70cl", "75cl", "proof", "edition",
}
# Tokens that make it a DIFFERENT product when the bottle lacks them.
VARIANT_MARKERS = {
    "gold", "black", "red", "green", "sftb", "special", "reserve", "full",
    "antique", "cask", "strength", "private", "rye", "toasted", "double",
    "oaked", "port", "finish", "finished", "cognac", "sherry", "gift", "set",
    "pack", "glass", "glasses", "mini", "miniature", "sample", "jr", "junior",
    "bib", "bonded", "decanter", "cypb", "single", "family", "estate",
    "infinite", "chapter", "george", "thomas", "handy", "william", "larue",
    "eh", "taylor", "pappy", "stagg", "weller", "blanton", "blantons", "eagle",
    "rare", "booker", "bookers", "little", "willett", "penelope", "evan",
    "williams", "foursquare", "fitzgerald", "japanese", "takara", "export",
    "lot", "straight-from-the-barrel", "craft", "perfect", "magnum", "kosher",
    "pick", "bundle", "collection", "trio", "duo", "ii", "iii", "iv", "pk",
    "case", "squat", "dusty", "vintage", "embossed",
}
# More unexplained words than this on a candidate means it is some other
# listing (a festival bottling, a horse-stopper collection, ...): skip it.
MAX_EXTRA_WORDS = 2
# Aliases: a candidate token on the left is the bottle token on the right.
ALIASES = {"pappy": "winkle"}
# Label descriptors retailers routinely drop ("Stagg ... Barrel Proof
# Unfiltered" is listed as "Stagg Bourbon Batch 25A"). Not required to match;
# a candidate that has one the bottle lacks is still caught by VARIANT_MARKERS.
DESCRIPTORS = {
    "barrel", "unfiltered", "uncut", "cask", "strength", "limited", "edition",
    "small", "batch", "select", "single", "release", "vintage", "nation",
    "collegiate", "non", "chill", "filtered",
}


def norm_text(s):
    s = (s or "").lower()
    s = s.replace("’", "'").replace("'s", "s").replace("'", "")
    s = s.replace("c.y.p.b.", "cypb").replace("w.l.", "wl")
    s = re.sub(r"\bc[\s.+-]*y[\s.+-]*p[\s.+-]*b\b", "cypb", s)
    s = s.replace("e.h.", "eh").replace("b.i.b.", "bib")
    s = re.sub(r"\be[\s.+-]+h\b", "eh", s)          # slug "colonel-e-h-taylor"
    s = re.sub(r"bottled[\s-]+in[\s-]+bond", "bib", s)
    s = re.sub(r"straight[\s-]+from[\s-]+the[\s-]+barrel", "sftb", s)
    s = re.sub(r"\bf\W*c?k\b", "fck", s)
    return s


def tokens(s):
    toks = re.findall(r"[a-z]+|\d+(?:\.\d+)?", norm_text(s))
    out = []
    for t in toks:
        if t == "s" and out and out[-1].isalpha():   # slug "booker-s" -> "bookers"
            out[-1] += "s"
            continue
        # "08" -> "8" so "Chapter 08" matches "Chapter 8"
        out.append(t.lstrip("0") or "0" if t.isdigit() else t)
    return out


def split_name(name):
    """(core name, parenthetical extras). Store-pick / descriptor text lives in
    parentheses and is not required to match."""
    extras = " ".join(re.findall(r"\(([^)]*)\)", name or ""))
    core = re.sub(r"\([^)]*\)", " ", name or "")
    return core.strip(), extras


# ----- volume / proof extraction -------------------------------------------- #

def _slug_to_text(url):
    path = unquote(unquote(urlsplit(url).path))
    # Site path furniture is not product vocabulary.
    path = re.sub(r"^/(?:collections/[^/]+/)?(?:products|p/\d+|whiskies/whisky/\d+|find|"
                  r"bottle/\d+|group/\d+)/?", "/", path)
    path = re.sub(r"(\d)-(\d{1,2})-?(l|lt|liter|litre)\b", r"\1.\2\3", path)   # 1-75l -> 1.75l
    path = re.sub(r"(\d{2,3})-(\d)-?(proof|pf)\b", r"\1.\2 \3", path)         # 126-5-proof
    return re.sub(r"[-_/+]", " ", path)


def volumes_in(text):
    out = set()
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(ml|cl|lt|liter|litre|l)\b", text.lower()):
        v = float(num)
        ml = v if unit == "ml" else v * 10 if unit == "cl" else v * 1000
        if 40 <= ml <= 6000:
            out.add(int(round(ml)))
    return out


def proofs_in(text):
    out = set()
    t = text.lower()
    for num in re.findall(r"(\d{2,3}(?:\.\d{1,2})?)\s*(?:°\s*)?(?:proof|pf)\b", t):
        p = float(num)
        if 60 <= p <= 160:
            out.add(p)
    for num in re.findall(r"(\d{2}(?:\.\d{1,2})?)\s*%\s*(?:abv|alc|vol)", t):
        p = float(num) * 2
        if 60 <= p <= 160:
            out.add(round(p, 1))
    return out


def batch_variable(bottle):
    name = (bottle["name"] or "").lower()
    proof = _float(bottle.get("proof"))
    return bool(bottle.get("batch")) or any(k in name for k in (
        "barrel proof", "cask strength", "uncut", "little book", "booker",
        "store pick", "barrel #")) or (
        proof is not None and proof % 1 != 0)


def _float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ----- SerpApi with cache ---------------------------------------------------- #

class Searcher:
    def __init__(self, key, budget):
        self.key = key
        self.budget = budget
        self.spent = 0
        self.exhausted = False
        try:
            with open(CACHE_PATH, encoding="utf-8") as f:
                self.cache = json.load(f)
        except (OSError, ValueError):
            self.cache = {}

    def save(self):
        os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
        with open(CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(self.cache, f, indent=1)

    def cached_for(self, base):
        """Every cached result list from a query built on this bottle's base
        query text (the all-sites query, single-site fallbacks, or older runs)."""
        out = []
        for q, results in self.cache.items():
            if q.startswith(base + " ") or q == base:
                out.extend(results)
        return out

    def can_spend(self):
        return not self.exhausted and self.spent < self.budget

    def search(self, q):
        """Organic results for q, or None when out of budget / SerpApi failed."""
        if q in self.cache:
            return self.cache[q]
        if not self.can_spend():
            return None
        r = requests.get("https://serpapi.com/search.json", timeout=60, params={
            "engine": "google", "q": q, "api_key": self.key,
            "gl": "us", "hl": "en", "num": 10,
        })
        self.spent += 1
        try:
            data = r.json()
        except ValueError:
            data = {"error": f"HTTP {r.status_code}"}
        if data.get("error") and "hasn't returned any results" not in data["error"]:
            print(f"  SerpApi error: {data['error']}")
            if r.status_code in (401, 429) or "run out" in data["error"].lower():
                self.exhausted = True
            return None
        results = [{"link": o.get("link", ""), "title": o.get("title", ""),
                    "snippet": o.get("snippet", "")}
                   for o in data.get("organic_results", [])]
        self.cache[q] = results
        self.save()
        return results


# ----- candidate evaluation -------------------------------------------------- #

_shopify_cache = {}


_bbb_cache = {}


def bbb_title(url):
    """Bottle Blue Book's own name for a /bottle/ page ("Weller 12 Year
    Embossed Wheat"). Google truncates these titles, which hid the dusty
    bottling behind "Weller 12 Year"."""
    if url in _bbb_cache:
        return _bbb_cache[url]
    title = None
    try:
        r = requests.get(url, headers=pipeline.headers, timeout=pipeline.REQUEST_TIMEOUT)
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            t = soup.title.get_text(strip=True) if soup.title else ""
            title = re.sub(r"\s*Value\s*\|\s*Bottle Blue Book\s*$", "", t) or None
            # The title omits the bottling year and proof ("Cured Oak" is the
            # 2015 17-year, "Barrel Proof Batch 1" is 134.5): append them from
            # the Bottle Information block so the year/proof checks see them.
            info = " ".join(soup.get_text(" ", strip=True).split())
            year = re.search(r"Bottled\s+((?:19|20)\d\d)\b", info)
            proof = re.search(r"\bProof\s+(\d{2,3}(?:\.\d+)?)\b", info)
            if title and year:
                title += f" {year.group(1)}"
            if title and proof:
                title += f" {proof.group(1)} proof"
    except requests.RequestException:
        title = None
    _bbb_cache[url] = title
    return title


def shopify_product(url):
    """(title, [(variant id, variant title)]) from a Shopify store's product
    JSON; None if the store isn't Shopify-shaped; False when the product is
    gone (404)."""
    if url in _shopify_cache:
        return _shopify_cache[url]
    parts = urlsplit(url)
    result = None
    try:
        r = requests.get(f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}.js",
                         headers=pipeline.headers, timeout=pipeline.REQUEST_TIMEOUT)
        if r.status_code == 404:
            result = False
        elif r.status_code == 200:
            j = r.json()          # served as text/javascript, but it is JSON
            result = (j.get("title", ""),
                      [(v.get("id"), v.get("title", "")) for v in j.get("variants", [])])
    except (requests.RequestException, ValueError):
        result = None
    _shopify_cache[url] = result
    return result


def canonical_url(key, link):
    """Site product URL for a Google result link, or None if it isn't one."""
    _, _, domain, pattern = SITE_BY_KEY[key]
    parts = urlsplit(link)
    host = parts.netloc.lower()
    if not (host == domain or host.endswith("." + domain)):
        return None
    path = parts.path
    m = re.search(r"/products/[^/?#]+", path)
    if m and "/products/" in pattern:
        path = m.group(0)                      # /collections/x/products/y -> /products/y
    path = path.rstrip("/") if key != "bbb" else path
    if key == "wine_searcher":
        path = "/".join(path.split("/")[:3])   # /find/<slug> -- no vintage/region/currency
    if not re.search(pattern, path):
        return None
    query = ""
    variant = parse_qs(parts.query).get("variant")
    if variant and "/products/" in path:
        query = f"?variant={variant[0]}"
    return f"https://{host}{path}{query}"


def evaluate(bottle, key, result):
    """(score tuple, url, note) for an acceptable candidate, else (None, url, reason)."""
    url = canonical_url(key, result["link"])
    if not url:
        return None, result["link"], "not a product page"

    title = result["title"]
    extra_text = ""
    variants = []
    slug_text = _slug_to_text(url)
    year_source = None
    if "/products/" in url:
        shop = shopify_product(url.split("?")[0])
        if shop is False:
            return None, url, "product 404"
        if shop:
            title = shop[0]
            variants = [v for v in shop[1] if v[1] and v[1] != "Default Title"]
            extra_text = " ".join(v[1] for v in variants)
            # A handle can be stale ("...-spring-2020-release-copy" is titled
            # "Spring 2025 Release"), so release years come from the store's
            # own title. Everything else still reads the handle too: pack
            # sizes and proofs are often only there.
            year_source = shop[0]
    elif key == "bbb" and "/bottle/" in url:
        own = bbb_title(url)
        if own:
            title = own
    # Drop " - Keg N Bottle" / " | Wine-Searcher" style suffixes from Google titles.
    title_core = re.sub(r"\s[|–-]\s[^|–-]{0,40}$", "", title)
    ident_text = f"{title_core} {slug_text}"
    full_text = f"{title} {slug_text} {result.get('snippet', '')} {extra_text}"

    core, extras = split_name(bottle["name"])
    core_toks = [t for t in tokens(core) if t not in GENERIC]
    all_bottle_toks = set(tokens(bottle["name"])) | set(tokens(bottle.get("batch") or ""))
    # Sazerac / Buffalo Trace lot codes start L<yy><ddd> ("L26086" = 2026, day
    # 86): that bottling year is known, so a "2026" release listing is ours.
    lot_year = re.match(r"\s*L(\d{2})\d{3}", bottle.get("bottle_code") or "")
    if lot_year:
        all_bottle_toks.add(f"20{lot_year.group(1)}")
    cand_toks = set(tokens(ident_text))
    # Map aliases onto the bottle's vocabulary.
    for t in list(cand_toks):
        if t in ALIASES and ALIASES[t]:
            cand_toks.add(ALIASES[t])

    nums = [t for t in core_toks if t[0].isdigit()]
    words = [t for t in core_toks if not t[0].isdigit() and t not in DESCRIPTORS]
    if any(n not in cand_toks for n in nums):
        return None, url, f"missing number {[n for n in nums if n not in cand_toks]}"
    hit = sum(1 for w in words if w in cand_toks)
    coverage = hit / len(words) if words else 1.0
    if coverage < 0.75:
        return None, url, f"word coverage {coverage:.0%}"
    # Rye vs bourbon is a different product, never a word a listing may drop
    # (E.H. Taylor Barrel Proof Rye vs the bourbon Barrel Proof).
    if "rye" in words and "rye" not in cand_toks:
        return None, url, "missing 'rye'"

    # Stagg (formerly Stagg Jr.) is the one place "jr" is the same product.
    allowed = set(all_bottle_toks)
    if "stagg" in all_bottle_toks and "george" not in all_bottle_toks:
        allowed |= {"jr", "junior"}
    # Colonel E.H. Taylor, Jr. -- retailers usually keep the "Jr."
    if "taylor" in all_bottle_toks and "eh" in all_bottle_toks:
        allowed |= {"jr", "junior"}
    if "winkle" in all_bottle_toks:
        allowed |= {"pappy"}
    if "weller" in all_bottle_toks:
        allowed |= {"wl"}
    markers = sorted(t for t in cand_toks if t in VARIANT_MARKERS and t not in allowed
                     and not (t in ALIASES and ALIASES[t] in allowed))
    if markers:
        return None, url, f"variant marker {markers}"
    # Ages: "N year" in the candidate must be one of the bottle's numbers.
    for age in re.findall(r"\b(\d{1,2})\s*(?:-|\s)?(?:year|yr)s?\b", norm_text(ident_text)):
        if age.lstrip("0") not in all_bottle_toks:
            return None, url, f"age {age} != bottle"
    # Van Winkle lots / batch letters.
    lot = re.search(r"\blot\s+([a-z])\b", norm_text(ident_text))
    if lot and lot.group(1) not in all_bottle_toks:
        return None, url, f"lot {lot.group(1).upper()}"

    # Volume.
    vol = bottle["volume_ml"]
    sized = [(vid, volumes_in(vt)) for vid, vt in variants]
    sized = [(vid, v) for vid, v in sized if v]
    if len(sized) > 1 or (sized and not volumes_in(f"{title} {slug_text}")):
        # Multi-size listing: the URL must pin our size, or the pipeline would
        # price whichever variant happens to be first.
        pick = next((vid for vid, v in sized if vol in v), None)
        if pick is None:
            return None, url, f"no {vol}ml variant"
        url = f"{url.split('?')[0]}?variant={pick}"
        full_text = f"{db.format_volume(vol)} {result.get('snippet', '')}"
    vols = volumes_in(f"{title} {slug_text} {extra_text}") or volumes_in(full_text)
    if vols and vol not in vols:
        return None, url, f"volume {sorted(vols)} != {vol}"
    if not vols and (vol != 750 or key in METRIC_DEFAULT_SITES):
        return None, url, f"volume not stated (bottle {vol}ml)"

    # Proof.
    note = ""
    proof = _float(bottle.get("proof"))
    found = proofs_in(f"{title} {slug_text} {result.get('snippet', '')}")
    # Exact: a stated proof is exact, and ABV x 2 is exact to 0.1. Batch
    # releases sit a few tenths apart (E.H. Taylor BP 127.3 / 127.4 / 127.9).
    proof_exact = 1 if (proof and any(abs(p - proof) <= 0.05 for p in found)) else 0
    if proof and found and not proof_exact:
        return None, url, f"proof {sorted(found)} != {proof:g}"
    if bottle.get("_proof_disambiguates") and not proof_exact:
        return None, url, "proof not stated (owner has this bottle at another proof)"
    # A year the bottle doesn't carry is another release, or a dusty: only a
    # matching proof on a batch release (Handy 2025 129.8) ties it to ours.
    year_toks = set(tokens(year_source)) if year_source is not None else cand_toks
    years = [t for t in year_toks if re.fullmatch(r"(19|20)\d\d", t) and t not in all_bottle_toks]
    # When the lot code dates the bottle, any other release year is wrong, even
    # at a matching proof (E.H. Taylor BP 127.3 exists as 2021 and 2024 batches).
    if years and (lot_year or not (proof_exact and batch_variable(bottle))):
        return None, url, f"year {sorted(years)}"
    edition = re.search(r"\b(?:edition|ed|chapter)\s+(iv|i{1,3}|\d+)\b", norm_text(ident_text))
    if edition and not proof_exact:
        ed = {"i": "1", "ii": "2", "iii": "3", "iv": "4"}.get(edition.group(1), edition.group(1).lstrip("0"))
        if ed not in all_bottle_toks and edition.group(1) not in all_bottle_toks:
            return None, url, f"edition {edition.group(1)}"
    # A batch release (Stagg, Little Book, WLW...) whose listing names a year or
    # edition the bottle doesn't, with no matching proof to tie it to ours, is
    # another release -- they price differently.

    extra_words = {t for t in cand_toks if t not in GENERIC and t not in NOISE
                   and t not in DESCRIPTORS and t not in all_bottle_toks
                   and not t[0].isdigit()}
    if len(extra_words) > MAX_EXTRA_WORDS:
        return None, url, f"extra words {sorted(extra_words)}"
    extras_count = len(extra_words)
    page_kind = 0 if "/group/" in url else 1          # BBB: a bottle page beats a brand group
    score = (page_kind, coverage, proof_exact, -extras_count)
    return score, url, note or "ok"


# ----- per-bottle URL blocklist ---------------------------------------------- #

def _url_key(url):
    """Comparison form of a URL: host lowercased without www, path decoded and
    without a trailing slash, query dropped (a blocked page stays blocked
    whichever ?variant= it is reached by)."""
    parts = urlsplit((url or "").strip())
    host = parts.netloc.lower()
    host = host[4:] if host.startswith("www.") else host
    path = unquote(unquote(parts.path)).rstrip("/").lower()
    return f"{host}{path}"


def load_blocklist():
    """{bottle_id: set of _url_key}. A missing file means nothing is blocked."""
    try:
        with open(BLOCKLIST_PATH, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return {}
    return {bid: {_url_key(u) for u in urls} for bid, urls in raw.items()}


def block_url(bottle_id, url):
    """Add url to bottle_id's blocklist; clear it from the bottle if it is the
    URL currently stored in any source column."""
    try:
        with open(BLOCKLIST_PATH, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        raw = {}
    urls = raw.setdefault(bottle_id, [])
    if _url_key(url) not in {_url_key(u) for u in urls}:
        urls.append(url)
    with open(BLOCKLIST_PATH, "w", encoding="utf-8", newline="\n") as f:
        json.dump(raw, f, indent=2, sort_keys=True)
        f.write("\n")
    bottle = db.get_bottle(bottle_id, OWNER_ID)
    if bottle is None:
        print(f"Blocked for {bottle_id} (no such bottle for user {OWNER_ID}; nothing cleared)")
        return
    cleared = {c: "" for c in db.URL_COLS if bottle.get(c) and _url_key(bottle[c]) == _url_key(url)}
    if cleared:
        db.update_bottle_fields(bottle_id, cleared, OWNER_ID)
    print(f"Blocked {url} for {bottle_id}" + (f"; cleared {', '.join(cleared)}" if cleared else ""))


def best_for_site(bottle, key, results, rejected, blocked=frozenset()):
    best = None
    for rank, res in enumerate(results or []):
        if canonical_url(key, res["link"]) is None:
            continue
        if _url_key(canonical_url(key, res["link"])) in blocked:
            rejected.append((key, res["link"], "blocklisted"))
            continue
        score, url, note = evaluate(bottle, key, res)
        if score is None:
            rejected.append((key, url, note))
            continue
        cand = (score + (-rank,), url, note)
        if best is None or cand[0] > best[0]:
            best = cand
    return best


def base_query(bottle):
    """name + proof + volume. Parenthetical text (store-pick details, label
    descriptors) is left out: it is rarely on a retailer listing and narrows
    Google's results to nothing."""
    core, _ = split_name(bottle["name"])
    core = re.sub(r"\s+", " ", core.replace('"', "")).strip()
    parts = [core]
    proof = _float(bottle.get("proof"))
    if proof:
        parts.append(f"{proof:g} proof")
    parts.append(db.format_volume(bottle["volume_ml"]))
    return " ".join(parts)


def query_for(bottle, keys):
    sites = " OR ".join(f"site:{SITE_BY_KEY[k][2]}" for k in keys)
    base = base_query(bottle)
    return f"{base} ({sites})" if len(keys) > 1 else f"{base} {sites}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="search and match, write nothing")
    ap.add_argument("--budget", type=int, default=45, help="max NEW SerpApi searches this run")
    ap.add_argument("--bottles", nargs="+", metavar="BOTTLE_ID",
                    help="search only these bottles (default: every active bourbon/spirit)")
    ap.add_argument("--block", nargs=2, metavar=("BOTTLE_ID", "URL"),
                    help="never match URL to BOTTLE_ID again (and clear it if set), then exit")
    args = ap.parse_args()

    if args.block:
        block_url(*args.block)
        return

    key = os.getenv("SERPAPI_KEY")
    if not key:
        sys.exit("SERPAPI_KEY is not set in .env")

    db.init_db()
    bottles = [b for b in db.get_active_bottles(OWNER_ID) if b["category"] in ("bourbon", "spirit")]
    print(f"{len(bottles)} active bourbon/spirit bottles for user {OWNER_ID}")
    searcher = Searcher(key, args.budget)
    blocklist = load_blocklist()

    # Same bottle owned at two proofs (Blanton's 93 and 80): only a listing that
    # states the proof can tell them apart.
    by_core = {}
    for b in bottles:
        if not b.get("batch"):
            by_core.setdefault(" ".join(tokens(split_name(b["name"])[0])), set()).add(b.get("proof"))
    for b in bottles:
        if not b.get("batch") and len(by_core.get(" ".join(tokens(split_name(b["name"])[0])), ())) > 1:
            b["_proof_disambiguates"] = True

    # Narrow AFTER the proof check above, which has to see the whole collection.
    if args.bottles:
        wanted = set(args.bottles)
        missing = wanted - {b["bottle_id"] for b in bottles}
        if missing:
            sys.exit(f"not active bourbon/spirit bottles: {', '.join(sorted(missing))}")
        bottles = [b for b in bottles if b["bottle_id"] in wanted]
        print(f"searching {len(bottles)} of them (--bottles)")

    matches = {b["bottle_id"]: {} for b in bottles}   # bottle_id -> {site: (url, note)}
    rejected = {b["bottle_id"]: [] for b in bottles}
    searched = {b["bottle_id"]: set() for b in bottles}

    def run(bottle, keys):
        """Search (cached or new), then re-match every unmatched site against
        ALL cached results for this bottle."""
        results = searcher.search(query_for(bottle, keys))
        if results is None:
            return
        bid = bottle["bottle_id"]
        searched[bid].update(keys)
        pool = searcher.cached_for(base_query(bottle))
        for k in ALL_SITES:
            if k in matches[bid]:
                continue
            best = best_for_site(bottle, k, pool, rejected[bid], blocklist.get(bid, frozenset()))
            if best:
                matches[bid][k] = (best[1], best[2])

    # Pass 1: one all-sites query per bottle.
    for b in bottles:
        print(f"searching: {b['name']}")
        run(b, ALL_SITES)

    # Pass 2: single-site fallbacks for sites with no hit, thinnest bottles first.
    tasks = [(b, k) for b in bottles for k in FOLLOW_UP_SITES if k not in matches[b["bottle_id"]]]
    tasks.sort(key=lambda t: (len(matches[t[0]["bottle_id"]]), FOLLOW_UP_SITES.index(t[1])))
    for b, k in tasks:
        if k in matches[b["bottle_id"]]:
            continue
        if query_for(b, (k,)) not in searcher.cache and not searcher.can_spend():
            continue
        run(b, (k,))

    # Write (empty columns only).
    written = 0
    if not args.dry_run:
        for b in bottles:
            fields = {f"{k}_url": url for k, (url, _) in matches[b["bottle_id"]].items()
                      if not b.get(f"{k}_url")}
            if fields:
                db.update_bottle_fields(b["bottle_id"], fields, OWNER_ID)
                written += len(fields)

    # Report.
    print("\n" + "=" * 100)
    head = f"{'bottle':44}" + "".join(f"{s[1]:>7}" for s in SITES) + "  hits"
    print(head)
    print("-" * len(head))
    per_site = {s[0]: 0 for s in SITES}
    for b in bottles:
        bid = b["bottle_id"]
        label = f"{b['name'][:36]} {b.get('proof') or ''}".strip()[:43]
        row = f"{label:44}"
        for s in SITES:
            if s[0] in matches[bid] or b.get(f"{s[0]}_url"):
                row += f"{'Y':>7}"
                per_site[s[0]] += 1
            else:
                row += f"{'-' if s[0] in searched[bid] else '?':>7}"
        print(row + f"{len(matches[bid]):>6}")
    print("-" * len(head))
    print(f"{'hit rate':44}" + "".join(f"{per_site[s[0]]:>4}/{len(bottles):<2}" for s in SITES))
    print("Y = URL matched   - = searched, no confident match   ? = not searched (budget)")
    print(f"\nNew SerpApi searches this run: {searcher.spent}  (cached queries: {len(searcher.cache)})")
    print("Dry run: nothing written." if args.dry_run else f"URL columns written: {written}")

    print("\nMatches:")
    for b in bottles:
        for k, (url, note) in matches[b["bottle_id"]].items():
            print(f"  {b['bottle_id'][:40]:40} {k:17} {url}" + ("" if note == "ok" else f"  [{note}]"))
    print("\nRejected candidates (first 3 per bottle):")
    for b in bottles:
        for k, url, why in list(dict.fromkeys(rejected[b["bottle_id"]]))[:3]:
            print(f"  {b['bottle_id'][:40]:40} {k:17} {why:28} {url}")
    searcher.save()


if __name__ == "__main__":
    main()
