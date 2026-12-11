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
from urllib.request import Request, urlopen

# ----------------------------------------------------------------------------
# settings you may want to change
# ----------------------------------------------------------------------------

WINDOW_DAYS = 3        # how far back the feed reaches
MAX_ITEMS = 200        # hard ceiling on the main feed
FEED_TITLE = "Energy News"
WHEN = "when:2d"       # Google News recency window per query

SGT = timezone(timedelta(hours=8))
ROOT = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.join(ROOT, "docs")
PDIR = os.path.join(DOCS, "p")
SEEN_PATH = os.path.join(ROOT, "seen.json")
ARCHIVE_PATH = os.path.join(ROOT, "archive.csv")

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

KEYWORDS = """
oil crude brent wti dubai urals opec
diesel gasoil distillate ulsd jet fuel kerosene
gasoline mogas rbob naphtha hsfo vlsfo bunker
lpg propane butane lng natural gas condensate
refiner refining refinery margin crack throughput turnaround
tanker vlcc aframax freight vessel fixture cargo loadings terminal port canal strait
pipeline flows hormuz bab el-mandeb yanbu
upstream offshore shale drilling rig barrel bpd osp
inventor stockpile storage supply export import
sanction embargo price cap
aramco adnoc petronas rosneft lukoil gazprom vitol trafigura exxon chevron shell
totalenergies sinopec petrobras qatarenergy iea eia
""".split()

MACRO = [
    "wall street", "nasdaq", "s&p", "dow jones", "ftse", "nikkei", "sensex",
    "hang seng", "stoxx", "treasury yields", "bond yields", "rate hike",
    "rate cut", "central bank", "gold", "bitcoin", "crypto", "inflation",
    "consumer prices", "cpi", "markets wrap", "morning bid", "daybreak",
    "stock price", "subindex", "decrement", "profile and biography",
    "latest news", "quote",
]

JUNK_PREFIX = ("watch ", "repeat:", "repeat ")

SOURCE_SUFFIXES = [
    " - reuters", " - reuters.com", " - bloomberg", " - bloomberg.com",
    " - kpler.com", " - kpler", " - vortexa.com", " - vortexa",
    " - oilprice.com", " - crude oil prices today | oilprice.com",
]

# product bucket -> (keywords that win it)
PRODUCT_RULES = [
    ("Policy",    ["opec", "sanction", "embargo", "price cap", "tariff", "quota", "export ban"]),
    # a price move is a crude story even when it names a chokepoint
    ("Crude",     ["oil price", "oil prices", "brent", "wti", "crude price",
                   "crude prices", "oil rises", "oil falls", "oil slips",
                   "oil jumps", "oil settles", "oil climbs", "oil steadies"]),
    ("Shipping",  ["tanker", "vlcc", "aframax", "suezmax", "freight", "worldscale",
                   "vessel", "shipping", "voyage", "charter", "pipeline", "hormuz",
                   "red sea", "bab el-mandeb", "canal", "strait", "port ", "terminal"]),
    ("Refining",  ["refinery", "refining", "refiner", "crack", "throughput",
                   "turnaround", "run cuts", "fcc", "hydrocracker"]),
    ("Diesel",    ["diesel", "gasoil", "gas oil", "distillate", "ulsd"]),
    ("Jet",       ["jet fuel", "jet-fuel", "kerosene", " jet "]),
    ("Gasoline",  ["gasoline", "mogas", "rbob", "petrol "]),
    ("Naphtha",   ["naphtha"]),
    ("Fuel oil",  ["fuel oil", "hsfo", "vlsfo", "bunker", "marine fuel"]),
    ("LPG",       ["lpg", "propane", "butane"]),
    ("LNG-Gas",   ["lng", "natural gas", "gas field", "gas export", "gas price"]),
    ("Crude",     ["brent", "wti", "crude", "dubai", "urals", "opec+", "barrel",
                   "bpd", "upstream", "shale", "offshore", "drilling", "rig",
                   "condensate", "osp"]),
]
PRODUCT_ORDER = ["Crude", "Diesel", "Jet", "Gasoline", "Naphtha", "Fuel oil",
                 "LPG", "LNG-Gas", "Refining", "Shipping", "Policy", "General oil"]

REGION_RULES = [
    ("Middle East", ["opec", "saudi", "aramco", "uae", "adnoc", "kuwait", "qatar",
                     "iran", "iraq", "oman", "bahrain", "yemen", "houthi", "hormuz",
                     "red sea", "israel", "gulf producer"]),
    ("Russia",      ["russia", "russian", "urals", "rosneft", "lukoil", "gazprom",
                     "kazakh", "caspian", "cpc", "novorossiysk", "primorsk"]),
    ("Asia",        ["china", "chinese", "india", "indian", "japan", "korea",
                     "singapore", "malaysia", "indonesia", "thailand", "vietnam",
                     "australia", "taiwan", "shandong", "reliance", "sinopec",
                     "petronas", "asia"]),
    ("Europe",      ["europe", "eu ", "european", "germany", "france", "italy",
                     "spain", "uk ", "britain", "north sea", "turkey", "rotterdam",
                     "netherlands", "poland", "norway"]),
    ("Americas",    ["u.s.", "us ", "united states", "american", "texas", "gulf coast",
                     "canada", "mexico", "brazil", "venezuela", "argentina", "colombia",
                     "guyana", "exxon", "chevron", "petrobras", "opec-free"]),
    ("Africa",      ["nigeria", "dangote", "angola", "libya", "algeria", "egypt",
                     "africa", "ghana", "sudan"]),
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


def keyword_pass(n: str) -> bool:
    words = set(n.split())
    for kw in KEYWORDS:
        if " " in kw:
            if kw in n:
                return True
        elif kw in words or any(w.startswith(kw) for w in words):
            return True
    return False


def macro_drop(n: str) -> bool:
    return any(m in n for m in MACRO)


def classify_product(n: str) -> str:
    for name, keys in PRODUCT_RULES:
        if any(k in n for k in keys):
            return name
    return "General oil"


def classify_region(n: str) -> str:
    for name, keys in REGION_RULES:
        if any(k in n for k in keys):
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
        desc = f"{it['product']} · {it['region']} · {it['source']}"
        parts += [
            "    <item>",
            f"      <title>{html.escape(it['title'])}</title>",
            f"      <link>{html.escape(it['link'])}</link>",
            f"      <guid isPermaLink=\"false\">{html.escape(it['key'])}</guid>",
            f"      <pubDate>{it['pub']}</pubDate>",
            f"      <category>{html.escape(it['product'])}</category>",
            f"      <description>{desc}</description>",
            "    </item>",
        ]
    parts += ["  </channel>", "</rss>", ""]
    return "\n".join(parts)


def opml(site_base: str, products) -> str:
    rows = [
        '      <outline type="rss" text="00 ALL (chronological)" '
        f'title="00 ALL (chronological)" xmlUrl="{site_base}/energy.xml" '
        f'htmlUrl="{site_base}/energy.xml"/>'
    ]
    for i, p in enumerate(products, start=1):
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


def landing(site_base: str, products, counts, built) -> str:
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
<p>Import everything at once with <a href="energy.opml">energy.opml</a>.</p>
<ul>{''.join(li)}</ul>
</body></html>
"""


# ----------------------------------------------------------------------------
# main
# ----------------------------------------------------------------------------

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
        if not keyword_pass(key):
            n_kw += 1
            continue
        if macro_drop(key):
            n_macro += 1
            continue
        if any(key.startswith(p.strip()) for p in JUNK_PREFIX):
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

    print(f"dropped - already seen: {n_seen} | no keyword: {n_kw} | macro: {n_macro} | junk: {n_junk}")
    print(f"NEW this run: {len(kept)}")

    # ---- merge with what is already on the board, then trim -----------------
    board = read_board()
    board_keys = {b["key"] for b in board}
    merged = kept + [b for b in board if b["key"] not in {k["key"] for k in kept}]

    cutoff = datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)
    merged = [m for m in merged if m["dt"] >= cutoff]
    merged.sort(key=lambda m: m["dt"], reverse=True)
    merged = merged[:MAX_ITEMS]
    print(f"board now holds: {len(merged)}")

    os.makedirs(PDIR, exist_ok=True)
    counts = {"ALL": len(merged)}

    with open(os.path.join(DOCS, "energy.xml"), "w", encoding="utf-8") as f:
        f.write(rss(f"{FEED_TITLE} - all", merged, f"{site_base}/energy.xml"))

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

    built = datetime.now(SGT).strftime("%Y-%m-%d %H:%M")
    with open(os.path.join(DOCS, "index.html"), "w", encoding="utf-8") as f:
        f.write(landing(site_base, PRODUCT_ORDER, counts, built))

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
    if errors == len(urls):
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
