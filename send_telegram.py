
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

# Telegram caps a message at 4096 characters of VISIBLE text.
# Markup (tags, href URLs) and HTML entities do not count toward
# it, so chunking is measured with visible_length(), not len().
LIMIT = 3800


def visible_length(markup):
    """Length of the text Telegram will actually count."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", markup)))


class TelegramHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.anchor = False

    def handle_starttag(self, tag, attrs):
        if tag in ("h3", "strong", "b"):
            self.parts.append("<b>")
        elif tag in ("em", "i"):
            self.parts.append("<i>")
        elif tag == "li":
            self.parts.append("• ")
        elif tag == "a":
            url = dict(attrs).get("href", "")
            self.anchor = urlparse(url).scheme in ("http", "https")
            if self.anchor:
                self.parts.append(
                    f'<a href="{html.escape(url, quote=True)}">'
                )

    def handle_endtag(self, tag):
        if tag in ("h3", "strong", "b"):
            self.parts.append("</b>")
        elif tag in ("em", "i"):
            self.parts.append("</i>")
        elif tag == "a" and self.anchor:
            self.parts.append("</a>")
            self.anchor = False

    def handle_data(self, data):
        self.parts.append(html.escape(data))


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
            if visible_length(text) > LIMIT:
                # Unusually long entry: direct reader
                # to the full permanent brief instead.
                text = "[Long entry: see full brief below]"
            lines.append(text)

    chunks = []
    current = ""

    for line in lines:
        if current and (
            visible_length(current) + visible_length(line) + 2 > LIMIT
        ):
            chunks.append(current)
            current = ""
        current += line + "\n"

    if current:
        chunks.append(current)

    if not chunks:
        chunks.append("No headlines available.")

    for i, chunk in enumerate(chunks, 1):
        header = f"⚡ <b>{html.escape(title)}</b>"

        if len(chunks) > 1:
            header += f"\nPart {i}/{len(chunks)}"

        message = header + "\n\n" + chunk

        if len(link) < 300 and urlparse(link).scheme == "https":
            message += (
                f'\n<a href="{html.escape(link, quote=True)}">'
                "Read full brief</a>"
            )

        data = json.dumps({
            "chat_id": chat_id,
            "text": message,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }).encode()

        request = Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=data,
            headers={"Content-Type": "application/json"},
        )

        try:
            with urlopen(request, timeout=30) as response:
                result = json.load(response)
                if not result.get("ok"):
                    raise RuntimeError("Telegram rejected message")
        except HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:500]
            except Exception:
                pass
            raise SystemExit(
                f"Telegram HTTP error: {exc.code} {detail}"
            )
        except URLError:
            raise SystemExit("Telegram connection failed")

        print(f"Sent part {i}/{len(chunks)}")


if __name__ == "__main__":
    main()
