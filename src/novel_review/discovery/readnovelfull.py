"""readnovelfull layout (readnovelfull.com). Written from the site's HTML. The novel page shares
the novelfull one (title, rating, synopsis, last chapter), but its facts sit in `ul.info li`."""
from __future__ import annotations

import re
from urllib.parse import quote_plus, urljoin

from bs4 import BeautifulSoup

from ..filters import Candidate
from . import novelfull
from .novelfull import ListItem, _text

SORTS = ("most-popular-novel", "hot-novel", "completed-novel", "latest-release-novel")


def listing_url(base: str, genre: str, page: int) -> str:
    if genre == "most-popular":            # what discover() asks for when a category lists no genre
        genre = "most-popular-novel"
    if genre in SORTS:
        return f"{base}/novel-list/{genre}?page={page}"
    return f"{base}/genres/{quote_plus(genre.lower())}?page={page}"


def parse_listing(html: str, base: str) -> list[ListItem]:
    soup = BeautifulSoup(html, "lxml")
    items = []
    # the sidebar's "popular" and genre lists use the same class names; only the main column counts
    for row in soup.select("div.col-novel-main div.list-novel div.row"):
        a = row.select_one("h3.novel-title a")
        if not a or not a.get("href"):
            continue
        m = re.search(r"(\d+)", _text(row.select_one(".chr-text")))
        items.append(ListItem(urljoin(base, a["href"]), _text(a), _text(row.select_one(".author")) or None,
                              int(m.group(1)) if m else None))
    return items


def parse_novel(html: str, url: str) -> Candidate:
    c = novelfull.parse_novel(html, url)
    soup = BeautifulSoup(html, "lxml")
    facts = {}
    for li in soup.select("ul.info li"):
        h = li.find("h3")
        if h:
            facts[_text(h).rstrip(":").lower()] = li
    def value(key):
        li = facts.get(key)
        return _text(li).split(":", 1)[-1].strip() if li else ""
    if "genre" in facts:
        c.genres = [_text(a) for a in facts["genre"].select("a")]
    if "author" in facts:
        c.author = ", ".join(_text(a) for a in facts["author"].select("a")) or value("author") or None
    c.status = value("status").lower() or c.status
    c.alt_names = [n.strip() for n in re.split(r"[;,]", value("alternative names")) if n.strip()]
    return c
