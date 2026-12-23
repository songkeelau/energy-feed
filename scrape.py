#!/usr/bin/env python3
"""
Energy news robot.

Fetches Google News RSS, filters it, writes:
  docs/energy.xml          - one chronological feed, everything that survived
  docs/p/<product>.xml     - one feed per product bucket
  docs/energy.opml         - OPML listing all of the above (import once on the Boox)
  docs/index.html          - plain landing page with the links
  seen.json                - titles already published, so nothing repeats
  archive.csv              - permanent catalogue (only written when ARCHIVE=1)

No third-party packages. Python 3.9+ standard library only.
"""

import csv
import html
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime, format_datetime
from urllib.error import URLError, HTTPError
from urllib.parse import quote
from urllib.request import (HTTPRedirectHandler, Request, build_opener,
                            urlopen)

# ----------------------------------------------------------------------------
# settings you may want to change
# ----------------------------------------------------------------------------

WINDOW_DAYS = 3        # how far back the feed reaches
MAX_ITEMS = 200        # hard ceiling on the main feed
FEED_TITLE = "Energy News"
WHEN = "when:2d"       # Google News recency window per query
# How the brief is identified to a reader:
#   "day"    one item a day, rewritten by each run   (default)
#   "run"    a new item every run
#   "latest" a single item, updated forever
BRIEF_ID = os.environ.get("BRIEF_ID", "day").strip().lower()
# how many briefs brief.xml carries, newest first. Each one also gets its own
# permanent page under docs/b/, so the feed can stay small without losing history.
BRIEF_KEEP = int(os.environ.get("BRIEF_KEEP", "10"))

SGT = timezone(timedelta(hours=8))
ROOT = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.join(ROOT, "docs")
PDIR = os.path.join(DOCS, "p")
BDIR = os.path.join(DOCS, "b")
SEEN_PATH = os.path.join(ROOT, "seen.json")
ARCHIVE_PATH = os.path.join(ROOT, "archive.csv")
# scratch files for the two-phase run; they live outside the repo
STATE_PATH = os.environ.get("STATE_PATH", "/tmp/energy_state.json")
PROMPT_PATH = os.environ.get("PROMPT_PATH", "/tmp/energy_prompt.txt")
BRIEF_TEXT_PATH = os.environ.get("BRIEF_TEXT_PATH", "/tmp/energy_brief.txt")

BASE = "https://news.google.com/rss/search?q={q}&hl=en-SG&gl=SG&ceid=SG:en"

# ----------------------------------------------------------------------------
# the 21 feeds (same shape as the desk routine: 9 groups x 2 sites + 3 vendors)
# ----------------------------------------------------------------------------

GROUPS = [
    '"BRENT" OR "WTI"',
    '"CRUDE" OR "DUBAI" OR "URALS"',
    '"DIESEL" OR "GASOIL" OR "DISTILLATES"',
    '"JET" OR "KEROSENE"',
    '"GASOLINE" OR "NAPHTHA" OR "FUEL OIL" OR "BUNKER" OR "LPG" OR "LNG"',
    '"REFINERY" OR "REFINING"',
    '"TANKER" OR "FREIGHT"',
    '"OPEC" OR "SANCTIONS"',
    '"OIL"',
]
SITES = ["reuters.com", "bloomberg.com"]
VENDORS = ["vortexa.com", "kpler.com", "oilprice.com"]


def feed_urls():
    urls = []
    for site in SITES:
        for g in GROUPS:
            urls.append(BASE.format(q=quote(f"site:{site} ({g}) {WHEN}", safe="")))
    for v in VENDORS:
        urls.append(BASE.format(q=quote(f"site:{v} {WHEN}", safe="")))
    return urls


# ----------------------------------------------------------------------------
# filters
# ----------------------------------------------------------------------------

# STRONG words are enough on their own: they only appear in energy stories.
STRONG = """
oil crude brent wti urals opec opec+ petroleum
diesel gasoil distillate ulsd kerosene
gasoline mogas rbob naphtha hsfo vlsfo bunker
lpg propane butane lng condensate
refiner refining refinery refineries
tanker tankers vlcc aframax suezmax worldscale
hormuz bab el-mandeb yanbu
upstream offshore shale oilfield drilling bpd osp
aramco adnoc petronas rosneft lukoil gazprom vitol trafigura
exxon chevron totalenergies sinopec petrobras qatarenergy pemex
""".split()

# STRONG phrases: multi-word, matched as substrings.
STRONG_PHRASES = [
    "jet fuel", "fuel oil", "natural gas", "crude oil", "gas pipeline",
    "oil price", "oil prices", "price cap", "shadow fleet", "crack spread",
    "teapot", "fuel shortage", "fuel import", "fuel export", "jet supplies",
]

# WEAK words only count when a STRONG word or phrase is also present. These are
# the ones that used to drag in ICC sanctions, Airbus jets and olive oil.
WEAK = """
sanction sanctions embargo quota
freight vessel fixture cargo cargoes loadings terminal port canal strait
pipeline flows margin crack throughput turnaround rig barrel
inventor inventories stockpile stockpiling storage supply supplies
export exports import imports fuel gas dubai jet iea eia shell
""".split()

# Phrases that mean the headline is not about this market at all, whatever
# else it contains.
NOT_ENERGY = [
    "olive oil", "cooking oil", "palm oil", "essential oil", "oil painting",
    "snake oil", "big rigs", "solar", "battery", "batteries",
    "electric vehicle", "wind farm", "nuclear", "hydrogen",
    "bloomberg media", "icc", "nobel",
]

# Headlines that are a bare company or reference page, not a story.
COMPANY_PAGE = re.compile(
    r"^.{0,70}\b(holdings?|inc|ltd|plc|corp|corporation|s a|n v)$")

MACRO = [
    "wall street", "nasdaq", "s&p", "dow jones", "ftse", "nikkei", "sensex",
    "hang seng", "stoxx", "treasury yields", "bond yields", "bond rally",
    "rate hike", "rate cut", "rates after", "holds rates", "central bank",
    "ecb", "federal reserve", "gold", "bitcoin", "crypto", "inflation",
    "consumer prices", "cpi", "markets wrap", "morning bid", "daybreak",
    "stock price", "stocks to watch", "shares muted", "shares rise",
    "shares fall", "equities", "rupee", "forecasts after rally",
    "trade surplus", "subindex", "decrement", "profile and biography",
    "latest news", "ai boom", "ai unwind",
]

JUNK_PREFIX = ("watch ", "repeat:", "repeat ")

# Reference pages, event listings and other non-stories that carry an
# energy keyword and so clear the keyword filter.
JUNK_PATTERNS = [
    r"\bmarket forum\b", r"\bwebinar\b", r"\bconference 20\d\d\b",
    r"\bdownload the\b", r"\bscanning the code\b",
    r"\bpress and media\b", r"\bpage \d+$",
    r"\biron ore\b", r"\bcta max exposure\b",
    r"^[a-z' ]+ oil and gas (?:group|company|corp|corporation)$",
]

# A macro story is one whose SUBJECT is another asset; oil appearing as
# the cause does not make it one. Anchored at the start of the headline,
# where the subject sits, so "Oil rises as stocks fall" is kept while
# "Indian shares subdued as oil rise dents sentiment" is dropped.
MACRO_SUBJECT_TERMS = (
    r"wall street|nasdaq|s&p|dow|ftse|nikkei|sensex|hang seng|stoxx|"
    r"dollar|euro|yen|rupee|rupiah|ringgit|won|yuan|peso|lira|"
    r"gold|bitcoin|treasury yields|bond yields|inflation|cpi|financials"
)
MACRO_SUBJECT = re.compile(
    r"^(?:(?:[a-z]+ ){0,2}(?:" + MACRO_SUBJECT_TERMS + r")\b"
    r"|[a-z]+ (?:shares|stocks|equities|futures|bonds|markets)\b)",
    re.I,
)

SOURCE_SUFFIXES = [
    " - reuters", " - reuters.com", " - bloomberg", " - bloomberg.com",
    " - kpler.com", " - kpler", " - vortexa.com", " - vortexa",
    " - oilprice.com", " - crude oil prices today | oilprice.com",
]

# product bucket -> (keywords that win it)
PRODUCT_RULES = [
    # Strong policy terms outrank a named product: "Sanctions hit Russian
    # diesel exports" is Policy. Weaker ones (tariff, quota) do not, so
    # "Asian diesel cracks firm on export quotas" stays Diesel; they are
    # tried again further down.
    ("Policy",    ["opec", "sanction", "embargo", "price cap", "export ban"]),
    # a price move is a crude story even when it names a chokepoint
    # a price move is a crude story even when it names a chokepoint
    ("Crude",     ["oil price", "oil prices", "brent", "wti", "crude price",
                   "crude prices", "oil rises", "oil falls", "oil slips",
                   "oil jumps", "oil settles", "oil climbs", "oil steadies",
                   "oil rebounds", "oil surges", "oil sinks", "oil gains",
                   "oil eases", "oil tumbles", "oil extends", "oil holds",
                   "oil edges", "oil advances", "oil retreats", "oil drops",
                   "oil plunges", "oil stable", "oil up", "oil down"]),
    ("Shipping",  ["tanker", "vlcc", "aframax", "suezmax", "freight", "worldscale",
                   "vessel", "shipping", "voyage", "charter", "pipeline", "hormuz",
                   # "port" as a whole word: as a phrase with a trailing
                   # space it also fired inside export, import and report.
                   "red sea", "bab el-mandeb", "canal", "strait", "port",
                   "terminal"]),
    # "crack" is deliberately absent: a crack is named by its product,
    # so "Asian diesel cracks firm on export quotas" belongs to Diesel,
    # while "Refinery cuts runs as diesel margins slump" is caught here
    # by "refinery".
    ("Refining",  ["refinery", "refining", "refiner", "throughput",
                   "turnaround", "run cuts", "fcc", "hydrocracker"]),
    ("Diesel",    ["diesel", "gasoil", "gas oil", "distillate", "ulsd"]),
    ("Jet",       ["jet fuel", "jet-fuel", "kerosene", "jet"]),
    ("Gasoline",  ["gasoline", "mogas", "rbob", "petrol"]),
    ("Naphtha",   ["naphtha"]),
    ("Fuel oil",  ["fuel oil", "hsfo", "vlsfo", "bunker", "marine fuel"]),
    ("LPG",       ["lpg", "propane", "butane"]),
    ("LNG-Gas",   ["lng", "natural gas", "gas field", "gas export", "gas price"]),
    ("Policy",    ["tariff", "quota", "import ban", "windfall tax"]),
    # last call: supply, output and inventory stories are crude stories.
    # Anything still unmatched here is corporate, legal or political and
    # keeps General oil.
    ("Crude",     ["brent", "wti", "crude", "dubai", "urals", "opec+", "barrel",
                   "bpd", "upstream", "shale", "offshore", "drilling", "rig",
                   "condensate", "osp",
                   "oil output", "oil production", "oil supply", "oil glut",
                   "oil field", "oil fields", "oil exports", "oil export",
                   "oil imports", "oil import", "oil demand", "oil reserve",
                   "oil reserves", "oil stocks", "oil inventor", "oil well",
                   "oil wells", "oil rig", "oil major", "oil producer",
                   "oil producers", "stockpile", "spr", "oil trade",
                   "oil flows", "oil sales", "oil revenue"]),
]
PRODUCT_ORDER = ["Crude", "Diesel", "Jet", "Gasoline", "Naphtha", "Fuel oil",
                 "LPG", "LNG-Gas", "Refining", "Shipping", "Policy", "General oil"]

# ---- the daily digest -------------------------------------------------------
# Region order and product order for the grouped summary.
REGION_ORDER = ["Asia", "Middle East", "Russia", "Europe", "Americas",
                "Africa", "Global"]
# Every row reaches one of these. "Other" catches anything with no clear
# product, so nothing is silently dropped from the digest.
SHOW_LNG = os.environ.get("SHOW_LNG", "1") == "1"
SUMMARY_PRODUCTS = ["Crude", "Diesel", "Jet", "Gasoline", "Fuel oil",
                    "Naphtha", "LPG"]
if SHOW_LNG:
    SUMMARY_PRODUCTS = SUMMARY_PRODUCTS + ["LNG-Gas"]

# Refining / Shipping / Policy / General oil rows sit under the product they
# mainly affect. Default Crude. LNG-Gas is left out of the digest entirely.
SUMMARY_HINTS = [
    ("Diesel",   ["diesel", "gasoil", "gas oil", "distillate", "ulsd"]),
    ("Jet",      ["jet fuel", "jet-fuel", "kerosene", "jet"]),
    ("Gasoline", ["gasoline", "mogas", "rbob", "dangote"]),
    ("Naphtha",  ["naphtha"]),
    ("Fuel oil", ["fuel oil", "hsfo", "vlsfo", "bunker"]),
    ("LPG",      ["lpg", "propane", "butane"]),
]


def summary_bucket(item):
    """which digest section a row belongs under; never None when SHOW_LNG"""
    p = item["product"]
    if p == "LNG-Gas":
        return "LNG-Gas" if SHOW_LNG else None
    if p in SUMMARY_PRODUCTS:
        return p
    # Refining, Shipping and Policy sit under the product they affect; a hint
    # in the headline decides, and crude is the fallback for all three.
    for name, keys in SUMMARY_HINTS:
        if any(_kw_in(item["key"], k) for k in keys):
            return name
    # Refining, Shipping, Policy and General oil all sit under the
    # product they mainly affect, and Crude is the default. There is no
    # Other bucket: every row reaches a real product heading.
    return "Crude"

# Places decide the region. A longer, more specific match wins, so "africa"
# beats "us" and "venezuelan" beats a company that happens to be Asian.
REGION_PLACES = [
    ("Middle East", ["saudi", "uae", "emirat", "kuwait", "qatar", "iran", "iraq",
                     "oman", "bahrain", "yemen", "houthi", "hormuz", "red sea",
                     "fujairah", "basra", "israel", "mideast", "middle east",
                     "gulf producer", "opec"]),
    ("Russia",      ["russia", "russian", "urals", "kazakh", "caspian", "cpc",
                     "novorossiysk", "primorsk", "vostok", "ukraine", "baltic",
                     "central asia"]),
    ("Asia",        ["china", "chinese", "india", "indian", "japan", "japanese",
                     "korea", "korean", "singapore", "malaysia", "indonesia",
                     "thailand", "vietnam", "australia", "australian", "taiwan",
                     "shandong", "teapot", "bangkok", "asia", "asian"]),
    ("Europe",      ["europe", "european", "germany", "german", "france",
                     "french", "italy", "spain", "britain", "british", "uk",
                     "north sea", "turkey", "rotterdam", "netherlands", "poland",
                     "norway", "sweden", "serbia", "portugal"]),
    ("Americas",    ["united states", "u.s.", "us", "usa", "american", "texas",
                     "louisiana", "gulf coast", "canada", "canadian", "mexico",
                     "brazil", "venezuela", "venezuelan", "argentina",
                     "colombia", "guyana", "california"]),
    ("Africa",      ["nigeria", "nigerian", "dangote", "angola", "libya",
                     "algeria", "egypt", "africa", "african", "ghana", "sudan",
                     "kenya", "tunisia"]),
]

# Only consulted when no place matched.
REGION_COMPANIES = [
    ("Middle East", ["aramco", "adnoc", "qatarenergy", "kpc"]),
    ("Russia",      ["rosneft", "lukoil", "gazprom", "novatek", "transneft"]),
    ("Asia",        ["sinopec", "petronas", "reliance", "ongc", "ioc", "cnooc",
                     "petrochina", "sk innovation", "woodside"]),
    ("Europe",      ["totalenergies", "repsol", "eni", "equinor", "vestas"]),
    ("Americas",    ["exxon", "chevron", "petrobras", "pemex", "pdvsa",
                     "conocophillips", "occidental", "slb"]),
    ("Africa",      ["sonatrach", "sonangol", "nnpc"]),
]


def norm(title: str) -> str:
    """lowercase, drop source suffix, strip punctuation - for dedupe + filters"""
    t = html.unescape(title or "").strip().lower()
    for suf in SOURCE_SUFFIXES:
        if t.endswith(suf):
            t = t[: -len(suf)]
            break
    t = re.sub(r"^(exclusive|update \d+|repeat|refile)\s*[:\-]\s*", "", t)
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def clean_title(title: str) -> str:
    """display title: unescape and drop the trailing source suffix"""
    t = html.unescape(title or "").strip()
    low = t.lower()
    for suf in SOURCE_SUFFIXES:
        if low.endswith(suf):
            return t[: -len(suf)].strip(" -|")
    return t


def keyword_pass(n: str, source: str = "") -> bool:
    """two tiers: a STRONG word passes alone, a WEAK one needs a strong partner"""
    if any(p in n for p in NOT_ENERGY):
        return False
    if COMPANY_PAGE.match(n.strip()):
        return False
    # Kpler and Vortexa publish nothing but energy analysis, so they skip the gate
    if source in ("Kpler", "Vortexa"):
        return True
    words = set(n.split())
    strong = any(w in words or any(x.startswith(w) for x in words) for w in STRONG) \
        or any(p in n for p in STRONG_PHRASES)
    if strong:
        return True
    # weak-only headlines are dropped: that is the whole point of the tiers
    return False


def macro_drop(n: str) -> bool:
    return any(m in n for m in MACRO) or MACRO_SUBJECT.match(n) is not None


def junk_drop(n: str) -> bool:
    return (any(n.startswith(p.strip()) for p in JUNK_PREFIX)
            or any(re.search(pat, n) for pat in JUNK_PATTERNS))


def _kw_in(n: str, k: str) -> bool:
    """a one-word key matches whole words only; a phrase matches as a substring

    A one-word key also matches its plural: "tanker" has to catch
    "tankers", or a headline about several of them falls through the
    Shipping rules and lands somewhere else entirely.
    """
    if " " in k or "-" in k:
        return k in n
    return re.search(r"\b" + re.escape(k) + r"(?:s|es)?\b", n) is not None


def classify_product(n: str) -> str:
    for name, keys in PRODUCT_RULES:
        if any(_kw_in(n, k) for k in keys):
            return name
    return "General oil"


def classify_region(n: str) -> str:
    best, best_len, best_rank = None, 0, 99
    for rank, (name, keys) in enumerate(REGION_PLACES):
        for k in keys:
            # a prefix match, so "venezuela" also catches "venezuelan"
            if re.search(r"\b" + re.escape(k), n):
                if len(k) > best_len or (len(k) == best_len and rank < best_rank):
                    best, best_len, best_rank = name, len(k), rank
    if best:
        return best
    for name, keys in REGION_COMPANIES:
        if any(_kw_in(n, k) for k in keys):
            return name
    return "Global"


# ----------------------------------------------------------------------------
# fetching
# ----------------------------------------------------------------------------

ITEM_RE = re.compile(r"<item>[\s\S]*?</item>")


def fetch(url: str):
    req = Request(url, headers={"User-Agent": "Mozilla/5.0 (energy-feed robot)"})
    try:
        with urlopen(req, timeout=40) as r:
            return url, r.read().decode("utf-8", "replace"), None
    except (URLError, HTTPError, OSError) as e:
        return url, "", str(e)


def parse_items(xml_text: str):
    out = []
    for chunk in ITEM_RE.findall(xml_text):
        try:
            el = ET.fromstring(chunk)
        except ET.ParseError:
            continue
        title = (el.findtext("title") or "").strip()
        link = (el.findtext("link") or "").strip()
        pub = (el.findtext("pubDate") or "").strip()
        src_el = el.find("source")
        source = (src_el.text or "").strip() if src_el is not None else ""
        if not title or not link:
            continue
        out.append({"title": title, "link": link, "pub": pub, "source": source})
    return out


SOURCE_MAP = {
    "reuters": "Reuters", "bloomberg": "Bloomberg", "kpler": "Kpler",
    "vortexa": "Vortexa", "oilprice": "OilPrice",
}


def tidy_source(raw: str, link: str) -> str:
    blob = f"{raw} {link}".lower()
    for key, val in SOURCE_MAP.items():
        if key in blob:
            return val
    return raw or "Unknown"


# ----------------------------------------------------------------------------
# output
# ----------------------------------------------------------------------------

def rss(title: str, items, self_url: str) -> str:
    now = format_datetime(datetime.now(timezone.utc))
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">',
        "  <channel>",
        f"    <title>{html.escape(title)}</title>",
        f"    <link>{html.escape(self_url)}</link>",
        f'    <atom:link href="{html.escape(self_url)}" rel="self" type="application/rss+xml"/>',
        "    <description>Filtered energy headlines</description>",
        "    <language>en</language>",
        f"    <lastBuildDate>{now}</lastBuildDate>",
    ]
    for it in items:
        if it.get("html"):
            body = "<![CDATA[" + it["html"].replace("]]>", "]]&gt;") + "]]>"
        else:
            body = html.escape(
                f"{it['product']} · {it['region']} · {it['source']}")
        parts += [
            "    <item>",
            f"      <title>{html.escape(it['title'])}</title>",
            f"      <link>{html.escape(it['link'])}</link>",
            f"      <guid isPermaLink=\"false\">{html.escape(it['key'])}</guid>",
            f"      <pubDate>{it['pub']}</pubDate>",
            f"      <category>{html.escape(it['product'])}</category>",
            f"      <description>{body}</description>",
            "    </item>",
        ]
    parts += ["  </channel>", "</rss>", ""]
    return "\n".join(parts)


def opml(site_base: str, products) -> str:
    rows = [
        '      <outline type="rss" text="00 Energy Brief" '
        f'title="00 Energy Brief" xmlUrl="{site_base}/brief.xml" '
        f'htmlUrl="{site_base}/brief.xml"/>',
        '      <outline type="rss" text="01 ALL (chronological)" '
        f'title="01 ALL (chronological)" xmlUrl="{site_base}/energy.xml" '
        f'htmlUrl="{site_base}/energy.xml"/>'
    ]
    for i, p in enumerate(products, start=2):
        slug = slugify(p)
        label = f"{i:02d} {p}"
        rows.append(
            f'      <outline type="rss" text="{label}" title="{label}" '
            f'xmlUrl="{site_base}/p/{slug}.xml" htmlUrl="{site_base}/p/{slug}.xml"/>'
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<opml version="2.0">\n'
        "  <head>\n    <title>Energy News by product</title>\n  </head>\n  <body>\n"
        '    <outline text="Energy News" title="Energy News">\n'
        + "\n".join(rows)
        + "\n    </outline>\n  </body>\n</opml>\n"
    )


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


# ----------------------------------------------------------------------------
# the Energy Brief
# ----------------------------------------------------------------------------

def summary_window(now_sgt):
    """24 hours normally; 72 hours on a Monday run before noon SGT"""
    hours = 72 if (now_sgt.weekday() == 0 and now_sgt.hour < 12) else 24
    return now_sgt - timedelta(hours=hours), now_sgt


TWIN_OVERLAP = 0.55


def drop_retitled(kept):
    """Drop a story the same source republished under a new headline.

    Publishers reissue a wire story with the headline reworded, same
    minute. A shared timestamp alone is not evidence - OilPrice posts
    unrelated pieces on the hour - so the words have to overlap too.
    The earliest headline of a pair is the one kept.
    """
    out, dropped = [], 0
    for item in sorted(kept, key=lambda i: i["dt"]):
        words = set(re.sub(r"[^a-z0-9 ]", "", item["key"]).split())
        twin = False
        for earlier in out:
            if earlier["source"] != item["source"]:
                continue
            if earlier["sgt"].strftime("%Y-%m-%d %H:%M") != \
                    item["sgt"].strftime("%Y-%m-%d %H:%M"):
                continue
            prior = set(re.sub(r"[^a-z0-9 ]", "", earlier["key"]).split())
            if not (words and prior):
                continue
            if len(words & prior) / len(words | prior) >= TWIN_OVERLAP:
                twin = True
                break
        if twin:
            dropped += 1
        else:
            out.append(item)
    return out, dropped


def digest_html(items) -> str:
    """the grouped read: Region, then product, oldest first, with links"""
    rows, left_out = [], 0
    for it in items:
        b = summary_bucket(it)
        if b:
            rows.append((it, b))
        else:
            left_out += 1
    if not rows:
        return "<p>No headlines in this window.</p>", 0, left_out
    out = []
    for region in REGION_ORDER:
        here = [(i, b) for i, b in rows if i["region"] == region]
        out.append("<hr>")
        out.append(f"<h3>{html.escape(region)}</h3>")
        if not here:
            out.append("<p><em>No entries available.</em></p>")
            continue
        for prod in SUMMARY_PRODUCTS:
            sub = [i for i, b in here if b == prod]
            if not sub:
                continue
            sub.sort(key=lambda m: m["dt"])
            # The first day rides on the product heading; later days
            # get a heading of their own, so a product covering one
            # day costs no extra line. Entries are plain rows rather
            # than list items: the leading clock time is the marker,
            # so a bullet and its indent would only add noise.
            day = None
            for i in sub:
                today = i["sgt"].strftime("%d %b")
                if today != day:
                    label = (
                        f"<strong>{html.escape(prod)}</strong> &middot; "
                        f"<em>{html.escape(today)}</em>"
                        if day is None
                        else f"<em>{html.escape(today)}</em>"
                    )
                    out.append(f"<p>{label}</p>")
                    day = today
                out.append(
                    f'<div class="e">{i["sgt"].strftime("%H:%M")} | '
                    f'<a href="{html.escape(i["link"])}">'
                    f'{html.escape(i["title"])}</a> - '
                    f'{html.escape(i["source"])}</div>'
                )
    return "\n".join(out), len(rows), left_out


BRIEF_CSS = ("body{font:16px/1.5 system-ui,sans-serif;max-width:40rem;"
             "margin:3rem auto;padding:0 1rem}li{margin:.3rem 0}"
             ".e{margin:.3rem 0}")


def brief_key_label(key: str) -> str:
    """brief-2026-12-13-0902 -> '13 Dec 2026 09:02 SGT'"""
    m = re.match(r"brief-(\d{4})-(\d{2})-(\d{2})(?:-(\d{2})(\d{2}))?$", key)
    if not m:
        return key
    y, mo, d, hh, mm = m.groups()
    try:
        stamp = datetime(int(y), int(mo), int(d))
    except ValueError:
        return key
    out = stamp.strftime("%d %b %Y")
    return f"{out} {hh}:{mm} SGT" if hh else out


def brief_page(title: str, body_html: str) -> str:
    """one brief, on its own permanent URL"""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<style>{BRIEF_CSS}</style></head>
<body>
<h1>{html.escape(title)}</h1>
{body_html}
<hr>
<p><a href="index.html">All briefs</a> &middot; <a href="../">Latest</a></p>
</body></html>
"""


def brief_index(keys) -> str:
    """docs/b/index.html - every brief ever written, newest first"""
    li = "".join(
        f'<li><a href="{html.escape(k)}.html">{html.escape(brief_key_label(k))}</a></li>'
        for k in keys)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Energy Brief archive</title>
<style>{BRIEF_CSS}</style></head>
<body>
<h1>Energy Brief archive</h1>
<p>{len(list(keys))} briefs. <a href="../">Latest</a></p>
<ul>{li}</ul>
</body></html>
"""


def past_briefs():
    """the brief items already in docs/brief.xml, so the feed keeps a history"""
    path = os.path.join(DOCS, "brief.xml")
    out = []
    if not os.path.exists(path):
        return out
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return out
    for item in root.findall(".//item"):
        pub = item.findtext("pubDate") or ""
        try:
            dt = parsedate_to_datetime(pub)
        except (TypeError, ValueError):
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        out.append({
            "key": item.findtext("guid") or "",
            "title": item.findtext("title") or "",
            "link": item.findtext("link") or "",
            "pub": pub, "dt": dt, "sgt": dt.astimezone(SGT),
            "product": "Brief", "region": "Global", "source": "energy-feed",
            "html": item.findtext("description") or "",
        })
    return out


def landing(site_base: str, products, counts, built, brief_html="") -> str:
    li = [f'<li><a href="energy.xml">ALL (chronological)</a> &mdash; {counts.get("ALL",0)} items</li>']
    for p in products:
        li.append(f'<li><a href="p/{slugify(p)}.xml">{html.escape(p)}</a> &mdash; {counts.get(p,0)}</li>')
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Energy News feeds</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:40rem;margin:3rem auto;padding:0 1rem}}
li{{margin:.3rem 0}} code{{background:#eee;padding:.1rem .3rem}}</style></head>
<body>
<h1>Energy News feeds</h1>
<p>Built {html.escape(built)} SGT.</p>
<p>Import everything at once with <a href="energy.opml">energy.opml</a>,
or subscribe to the brief alone: <a href="brief.xml">brief.xml</a>.
Past briefs: <a href="b/index.html">archive</a>.</p>
<ul>{''.join(li)}</ul>
<hr>
{brief_html}
</body></html>
"""


# ----------------------------------------------------------------------------
# main
# ----------------------------------------------------------------------------

def _enc(o):
    if isinstance(o, datetime):
        return {"__dt__": o.isoformat()}
    raise TypeError(repr(o))


def _dec(d):
    return datetime.fromisoformat(d["__dt__"]) if "__dt__" in d else d


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, default=_enc, ensure_ascii=False)


def load_state():
    with open(STATE_PATH, encoding="utf-8") as f:
        return json.load(f, object_hook=_dec)


def load_seen():
    try:
        with open(SEEN_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def main():
    archive_mode = os.environ.get("ARCHIVE", "0") == "1"
    site_base = os.environ.get("SITE_BASE", "").rstrip("/")
    # "all": fetch, write the brief and publish in one pass (the HTTP model call).
    # "prepare": fetch and filter, then stop and leave PROMPT_PATH for the
    #   workflow's own inference step. "publish": pick the answer up and write
    #   the files. The two-phase route lets GitHub's own action do the call.
    phase = os.environ.get("PHASE", "all").strip().lower()

    if phase == "publish":
        if not os.path.exists(STATE_PATH):
            print(f"ERROR: {STATE_PATH} is missing - the gather step did not finish")
            return 1
        return publish(load_state(), site_base, archive_mode)

    urls = feed_urls()
    print(f"fetching {len(urls)} feeds ...")
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(fetch, urls))

    raw, errors, capped = [], 0, 0
    for url, text, err in results:
        if err:
            errors += 1
            print(f"  feed error: {err}")
            continue
        items = parse_items(text)
        if len(items) >= 100:
            capped += 1
        raw.extend(items)
    print(f"raw items: {len(raw)} | feed errors: {errors} | feeds at 100-cap: {capped}")

    # dedupe within this run
    uniq = {}
    for it in raw:
        k = norm(it["title"])
        if k and k not in uniq:
            uniq[k] = it
    print(f"after dedupe: {len(uniq)}")

    seen = load_seen()
    seen_set = set(seen)

    kept = []
    n_seen = n_kw = n_macro = n_junk = 0
    for key, it in uniq.items():
        if key in seen_set:
            n_seen += 1
            continue
        if not keyword_pass(key, tidy_source(it['source'], it['link'])):
            n_kw += 1
            continue
        if macro_drop(key):
            n_macro += 1
            continue
        if junk_drop(key):
            n_junk += 1
            continue
        try:
            dt = parsedate_to_datetime(it["pub"])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            dt = datetime.now(timezone.utc)
        kept.append({
            "key": key,
            "title": clean_title(it["title"]),
            "link": re.sub(r"\?oc=5$", "", it["link"]),
            "pub": format_datetime(dt),
            "dt": dt,
            "sgt": dt.astimezone(SGT),
            "product": classify_product(key),
            "region": classify_region(key),
            "source": tidy_source(it["source"], it["link"]),
        })

    kept, n_twin = drop_retitled(kept)

    print(f"dropped - already seen: {n_seen} | no keyword: {n_kw} | "
          f"macro: {n_macro} | junk: {n_junk} | retitled: {n_twin}")
    print(f"NEW this run: {len(kept)}")

    # ---- merge with what is already on the board, then trim -----------------
    # Items already on the board are re-filtered with TODAY's rules, so an
    # improvement to the keyword or macro lists also cleans what is already up
    # instead of leaving it to age out over WINDOW_DAYS.
    board = read_board()
    before = len(board)
    board = [b for b in board
             if keyword_pass(b["key"], b.get("source", "")) and not macro_drop(b["key"])]
    if before != len(board):
        print(f"board re-filtered with current rules: dropped {before - len(board)} of {before}")

    new_keys = {k["key"] for k in kept}
    merged = kept + [b for b in board if b["key"] not in new_keys]

    cutoff = datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)
    merged = [m for m in merged if m["dt"] >= cutoff]
    merged.sort(key=lambda m: m["dt"], reverse=True)
    merged = merged[:MAX_ITEMS]
    print(f"board now holds: {len(merged)}")

    now_sgt = datetime.now(SGT)
    w_start, w_end = summary_window(now_sgt)
    in_window = [m for m in merged if m["sgt"] >= w_start]
    print(f"summary window: {w_start:%Y-%m-%d %H:%M} to {w_end:%Y-%m-%d %H:%M} SGT"
          f" | {len(in_window)} headlines")

    state = {"merged": merged, "kept": kept, "seen": seen,
             "now_sgt": now_sgt.isoformat(), "w_start": w_start.isoformat(),
             "w_end": w_end.isoformat(), "errors": errors, "feeds": len(urls)}

    if phase == "prepare":
        save_state(state)
        print(f"prepare: wrote {STATE_PATH}")
        return 0

    return publish(state, site_base, archive_mode)


def publish(state, site_base, archive_mode):
    """write every output file"""
    merged = state["merged"]
    kept = state["kept"]
    seen = state["seen"]
    now_sgt = datetime.fromisoformat(state["now_sgt"])
    w_start = datetime.fromisoformat(state["w_start"])
    w_end = datetime.fromisoformat(state["w_end"])
    errors, feeds = state["errors"], state["feeds"]
    in_window = [m for m in merged if m["sgt"] >= w_start]

    os.makedirs(PDIR, exist_ok=True)
    os.makedirs(BDIR, exist_ok=True)
    # read before anything rewrites brief.xml
    prior = past_briefs()
    counts = {"ALL": len(merged)}

    body = []
    digest, shown, left_out = digest_html(in_window)
    tally = f"{len(in_window)} in window &middot; {shown} listed"
    if left_out:
        tally += f" &middot; {left_out} not shown"
    body.append(f"<p><small>Window {w_start:%d %b %H:%M} to {w_end:%d %b %H:%M}"
                f" SGT &middot; {tally}</small></p>")
    body.append(digest)

    if BRIEF_ID == "run":
        brief_key = f"brief-{now_sgt:%Y-%m-%d-%H%M}"
    elif BRIEF_ID == "latest":
        brief_key = "brief-latest"
    else:
        brief_key = f"brief-{now_sgt:%Y-%m-%d}"

    brief = {
        "key": brief_key,
        "title": f"Energy Brief — {now_sgt:%d %b %H:%M} SGT",
        "link": f"{site_base}/b/{brief_key}.html",
        "pub": format_datetime(now_sgt),
        "dt": now_sgt.astimezone(timezone.utc),
        "sgt": now_sgt,
        "product": "Brief",
        "region": "Global",
        "source": "energy-feed",
        "html": "\n".join(body),
    }

    # the brief gets a permanent page, so an old feed entry never redirects
    # a reader to whatever the landing page happens to show today
    with open(os.path.join(BDIR, f"{brief_key}.html"), "w", encoding="utf-8") as f:
        f.write(brief_page(brief["title"], brief["html"]))

    feed_briefs = [brief] + [b for b in prior if b["key"] != brief_key]
    feed_briefs.sort(key=lambda b: b["dt"], reverse=True)
    feed_briefs = feed_briefs[:BRIEF_KEEP]

    with open(os.path.join(DOCS, "brief.xml"), "w", encoding="utf-8") as f:
        f.write(rss(f"{FEED_TITLE} - Energy Brief", feed_briefs,
                    f"{site_base}/brief.xml"))

    keys = sorted((n[:-5] for n in os.listdir(BDIR)
                   if n.endswith(".html") and n != "index.html"), reverse=True)
    with open(os.path.join(BDIR, "index.html"), "w", encoding="utf-8") as f:
        f.write(brief_index(keys))

    with open(os.path.join(DOCS, "energy.xml"), "w", encoding="utf-8") as f:
        f.write(rss(f"{FEED_TITLE} - all", [brief] + merged,
                    f"{site_base}/energy.xml"))

    present = []
    for p in PRODUCT_ORDER:
        sub = [m for m in merged if m["product"] == p]
        counts[p] = len(sub)
        if not sub:
            continue
        present.append(p)
        with open(os.path.join(PDIR, f"{slugify(p)}.xml"), "w", encoding="utf-8") as f:
            f.write(rss(f"{FEED_TITLE} - {p}", sub, f"{site_base}/p/{slugify(p)}.xml"))

    # OPML lists every bucket, so the Boox keeps them even on a quiet day
    with open(os.path.join(DOCS, "energy.opml"), "w", encoding="utf-8") as f:
        f.write(opml(site_base, PRODUCT_ORDER))

    built = now_sgt.strftime("%Y-%m-%d %H:%M")
    with open(os.path.join(DOCS, "index.html"), "w", encoding="utf-8") as f:
        f.write(landing(site_base, PRODUCT_ORDER, counts, built,
                        brief["html"]))

    with open(os.path.join(DOCS, ".nojekyll"), "w") as f:
        f.write("")

    # ---- memory -------------------------------------------------------------
    seen.extend(k["key"] for k in kept)
    seen = seen[-5000:]
    with open(SEEN_PATH, "w", encoding="utf-8") as f:
        json.dump(seen, f, ensure_ascii=False)

    # ---- archive, evening run only -----------------------------------------
    if archive_mode and kept:
        new_file = not os.path.exists(ARCHIVE_PATH)
        with open(ARCHIVE_PATH, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(["Date scrapped", "Date", "Time", "Headline",
                            "Source", "Website link", "Product", "Region"])
            today = datetime.now(SGT).strftime("%Y-%m-%d")
            for k in sorted(kept, key=lambda m: m["dt"]):
                w.writerow([today, k["sgt"].strftime("%Y-%m-%d"),
                            k["sgt"].strftime("%H:%M"), k["title"], k["source"],
                            k["link"], k["product"], k["region"]])
        print(f"archive: appended {len(kept)} rows")
    else:
        print("archive: skipped this run")

    print("counts by product: " + ", ".join(f"{p}={counts[p]}" for p in PRODUCT_ORDER if counts.get(p)))
    if errors == feeds:
        print("ERROR: every feed failed")
        return 1
    return 0


def read_board():
    """read back the previous docs/energy.xml so items survive between runs"""
    path = os.path.join(DOCS, "energy.xml")
    if not os.path.exists(path):
        return []
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return []
    out = []
    for item in root.findall(".//item"):
        title = item.findtext("title") or ""
        link = item.findtext("link") or ""
        pub = item.findtext("pubDate") or ""
        guid = item.findtext("guid") or norm(title)
        if guid.startswith("brief-"):
            continue
        desc = item.findtext("description") or ""
        bits = [b.strip() for b in desc.replace("&middot;", "·").split("·")]
        try:
            dt = parsedate_to_datetime(pub)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        out.append({
            "key": guid, "title": title, "link": link, "pub": pub, "dt": dt,
            "sgt": dt.astimezone(SGT),
            "product": bits[0] if bits else "General oil",
            "region": bits[1] if len(bits) > 1 else "Global",
            "source": bits[2] if len(bits) > 2 else "Unknown",
        })
    return out


if __name__ == "__main__":
    sys.exit(main())
