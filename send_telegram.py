
import os
import re
import json
import html
import subprocess
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

FEED = "docs/brief.xml"

# Telegram enforces two separate caps on a message:
#   * 4096 characters of VISIBLE text - markup and href URLs are free
#   * a ceiling on total ENTITY size, which the long Google News
#     wrapper URLs blow through long before the text cap is reached
#     (the API rejects it with 400 ENTITIES_TOO_LONG)
# So chunking budgets both, and send_chunk() splits and retries if
# Telegram rejects a chunk anyway.
LIMIT = 3800
ENTITY_LIMIT = 3000
LINK_LIMIT = 40

SPLIT_ERRORS = ("ENTITIES_TOO_LONG", "MESSAGE_TOO_LONG", "TEXT_TOO_LONG")


def visible_length(markup):
    """Length of the text Telegram will actually count."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", markup)))


def entity_length(markup):
    """Size of the markup Telegram turns into entities."""
    return len(markup) - visible_length(markup)


def link_count(markup):
    return markup.count("<a href=")


def is_heading(line):
    """Region rules, region names, product and day headings."""
    stripped = line.strip()
    return stripped.startswith("\u2501") or stripped.startswith("<b>") or (
        stripped.startswith("<i>") and stripped.endswith("</i>")
    )


def unorphan(chunks):
    """Move headings stranded at the end of a chunk to the next one."""
    for a in range(len(chunks) - 1):
        lines = chunks[a].splitlines()
        moved = []
        while lines and (is_heading(lines[-1]) or not lines[-1].strip()):
            moved.insert(0, lines.pop())
        if moved and lines:
            chunks[a] = "\n".join(lines) + "\n"
            chunks[a + 1] = "\n".join(moved).strip("\n") + "\n" + chunks[a + 1]
    return [c for c in chunks if c.strip()]


def breadcrumbs(chunks):
    """Repeat the region and product a continued message sits under."""
    region = product = day = None
    for n, chunk in enumerate(chunks):
        lines = chunk.splitlines()
        if n:
            first = next((l for l in lines if l.strip()), "")
            trail = []
            if region and not first.startswith("<b>" + region):
                trail.append(region)
            if product and "<b>" not in first:
                trail.append(product)
            if day and "<i>" not in first:
                trail.append(day)
            if trail:
                crumb = " \u00b7 ".join(trail)
                chunks[n] = f"<b>{crumb}</b> (cont.)\n\n{chunk}"
        for line in lines:
            t = line.strip()
            m = re.match(r"<b>([^<]+)</b>(?: \u00b7 <i>([^<]+)</i>)?$", t)
            if m and m.group(2):
                product, day = m.group(1), m.group(2)
            elif m and t.startswith("<b>") and m.group(1).isupper():
                region, product, day = m.group(1), None, None
            elif re.fullmatch(r"<i>([^<]+)</i>", t):
                day = re.fullmatch(r"<i>([^<]+)</i>", t).group(1)
    return chunks


def too_big(current, line):
    """True if adding line to current would overrun any cap."""
    return (
        visible_length(current) + visible_length(line) + 2 > LIMIT
        or entity_length(current) + entity_length(line) > ENTITY_LIMIT
        or link_count(current) + link_count(line) > LINK_LIMIT
    )


class TelegramHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.anchor = False
        self.caps = False

    def handle_starttag(self, tag, attrs):
        if tag == "h3":
            self.parts.append("<b>")
            self.caps = True
        elif tag in ("strong", "b"):
            self.parts.append("<b>")
        elif tag in ("em", "i"):
            self.parts.append("<i>")
        elif tag == "hr":
            self.parts.append("\u2501" * 13)
        elif tag == "a":
            url = dict(attrs).get("href", "")
            self.anchor = urlparse(url).scheme in ("http", "https")
            if self.anchor:
                self.parts.append(
                    f'<a href="{html.escape(url, quote=True)}">'
                )

    def handle_endtag(self, tag):
        if tag == "h3":
            self.parts.append("</b>")
            self.caps = False
        elif tag in ("strong", "b"):
            self.parts.append("</b>")
        elif tag in ("em", "i"):
            self.parts.append("</i>")
        elif tag == "a" and self.anchor:
            self.parts.append("</a>")
            self.anchor = False

    def handle_data(self, data):
        self.parts.append(html.escape(data.upper() if self.caps else data))


def post(token, payload):
    """POST to sendMessage. Returns None on success, else the API body."""
    request = Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=30) as response:
            if not json.load(response).get("ok"):
                raise SystemExit("Telegram rejected message")
        return None
    except HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", "replace")[:500]
        except Exception:
            detail = ""
        if exc.code == 400 and any(e in detail for e in SPLIT_ERRORS):
            return detail
        raise SystemExit(f"Telegram HTTP error: {exc.code} {detail}")
    except URLError:
        raise SystemExit("Telegram connection failed")


def send_chunk(token, chat_id, title, label, chunk, footer, link="",
               depth=0):
    """Send one chunk, halving it if Telegram says it is still too big."""
    # The title rides on the first message only; later parts are
    # identified by their part label alone.
    header = f"\u26a1 <b>{html.escape(title)}</b>" if title else ""
    if label:
        header = f"{header}\n{label}" if header else f"<b>{label}</b>"
    if title and link:
        header += f" \u00b7 {link}"

    payload = {
        "chat_id": chat_id,
        "text": header + "\n\n" + chunk + footer,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }

    detail = post(token, payload)
    if detail is None:
        return 1

    lines = [l for l in chunk.splitlines() if l.strip()]
    if depth >= 4 or len(lines) < 2:
        raise SystemExit(f"Telegram rejected an unsplittable chunk: {detail}")

    print(f"{detail.strip()} - splitting and retrying")
    half = len(lines) // 2
    return sum(
        send_chunk(
            token, chat_id, title, label,
            "\n".join(part) + "\n", footer, link, depth + 1,
        )
        for part in (lines[:half], lines[half:])
    )


def main():
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]

    item = ET.parse(FEED).find("./channel/item")
    if item is None:
        print("No brief found.")
        return

    guid = item.findtext("guid", "")
    title = item.findtext("title", "Energy Brief")
    link = item.findtext("link", "")
    body = item.findtext("description", "")

    # Skip if the newest brief was already present
    # in the commit checked out before this run.
    before = os.environ.get("BEFORE_SHA")
    if before:
        previous = subprocess.run(
            ["git", "show", f"{before}:{FEED}"],
            capture_output=True,
            text=True,
        )
        if previous.returncode == 0:
            old = ET.fromstring(previous.stdout)
            if old.findtext("./channel/item/guid") == guid:
                print("No new brief. Skipping Telegram.")
                return

    # Convert generated RSS HTML to Telegram-compatible HTML.
    lines = []
    for line in body.splitlines():
        parser = TelegramHTML()
        parser.feed(line)
        text = "".join(parser.parts).strip()

        if text:
            if lines and is_heading(text) and lines[-1].strip():
                lines.append("")
            if visible_length(text) > LIMIT:
                # Unusually long entry: direct reader
                # to the full permanent brief instead.
                text = "[Long entry: see full brief below]"
            lines.append(text)

    chunks = []
    current = ""

    for line in lines:
        if current and too_big(current, line):
            chunks.append(current)
            current = ""
        current += line + "\n"

    if current:
        chunks.append(current)

    chunks = breadcrumbs(unorphan(chunks))

    if not chunks:
        chunks.append("No headlines available.")

    footer = ""
    if len(link) < 300 and urlparse(link).scheme == "https":
        footer = (
            f'\n<a href="{html.escape(link, quote=True)}">'
            "Read full brief</a>"
        )

    sent = 0
    for i, chunk in enumerate(chunks, 1):
        label = f"Part {i}/{len(chunks)}" if len(chunks) > 1 else ""
        # The link rides on the first message's header and is
        # repeated as a footer on the last one only.
        sent += send_chunk(
            token, chat_id,
            title if i == 1 else "",
            label,
            chunk,
            footer if i == len(chunks) else "",
            footer.strip() if i == 1 else "",
        )

    print(f"Sent {sent} message(s) from {len(chunks)} chunk(s)")


if __name__ == "__main__":
    main()
