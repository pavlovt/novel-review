"""lixnov.com layout (English web novels). Written from the site's HTML.

The site has ten genres, addressed by number, and four lists. The book's status stands only on
the listing cards, so a ``ListItem`` carries it and ``discover`` gives it to the candidate.
Chapters are downloaded by the lncrawl crawler in ``lncrawl_sources/lixnov.py``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from ..filters import Candidate

GENRES = {
    "Fantasy": 1,
    "Romance": 2,
    "Urban": 3,
    "Action & Martial": 4, "Action": 4, "Martial Arts": 4,
    "Historical": 5,
    "Sci-fi & Game": 6, "Sci-fi": 6, "Game": 6,
    "Mystery & Horror": 7, "Mystery": 7, "Horror": 7,
    "Slice & Comedy": 8, "Slice of Life": 8, "Comedy": 8,
    "Adult": 9,
    "Other": 10,
}
LISTS = {"most-popular": "popular", "popular": "popular", "hot": "hot", "hot-novel": "hot",
         "completed": "completed", "completed-novel": "completed", "latest": "latest",
         "latest-release-novel": "latest"}
_BY_CASE = {k.casefold(): v for k, v in GENRES.items()}
KNOWN = frozenset(_BY_CASE) | frozenset(LISTS)      # what `listing_url` has a list for
_BOOK_RE = re.compile(r"^/book/(\d+)/(?:index\.html)?$")


@dataclass
class ListItem:
    url: str
    title: str
    author: str | None = None
    status: str | None = None


def _text(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""


def _status(text: str) -> str | None:
    low = (text or "").casefold()
    return "completed" if "complet" in low else "ongoing" if "ongoing" in low else None


def listing_url(base: str, genre: str, page: int) -> str:
    tail = f"?page={page}" if page > 1 else ""
    if genre in LISTS:
        return f"{base}/list/{LISTS[genre]}.html{tail}"
    num = _BY_CASE.get(genre.casefold())
    if num is None:
        raise ValueError(f"lixnov.com has no genre {genre!r}")
    return f"{base}/genre/{num}/{tail}"


def search_url(base: str, title: str) -> str:
    return f"{base}/search/?q={quote(title)}"


def parse_listing(html: str, base: str) -> list[ListItem]:
    soup = BeautifulSoup(html, "lxml")
    items: list[ListItem] = []
    seen: set[str] = set()
    for card in soup.select("article.book-card"):
        a = card.select_one("h2 a[href]")   # the cover is a link to the book too, without its name
        if not a or not _BOOK_RE.match(a["href"].split("?", 1)[0]):
            continue
        url = urljoin(base, a["href"].split("?", 1)[0])
        title = _text(a) or (a.get("title") or "").strip()
        if url in seen or not title:
            continue
        seen.add(url)
        author = card.select_one(".book-card-author")
        if author is None:               # a search result: the line under the title is the author alone
            line = card.select_one("p.meta")
            author = line if line is not None and not line.find("span") else None
        items.append(ListItem(url, title, _text(author) or None,
                              _status(_text(card.select_one(".book-card-status")))))
    return items


def parse_novel(html: str, url: str) -> Candidate:
    soup = BeautifulSoup(html, "lxml")
    meta: dict[str, object] = {}
    for li in soup.select(".nf-meta-compact li"):
        label = li.find("span")
        if label:
            meta[_text(label).rstrip(":").casefold()] = li

    def value(key: str) -> str:
        li = meta.get(key)
        return _text(li).split(":", 1)[-1].strip() if li else ""

    genres = [_text(a) for a in meta["genre"].select("a")] if "genre" in meta else []
    rating = votes = None
    box = soup.select_one("#rating-widget")
    if box:
        try:
            count = int(box.get("data-count") or 0)
            if count > 0:                # "0" with no votes is not a rating of zero
                rating, votes = float(box.get("data-avg") or 0), count
        except ValueError:
            pass
    chapters = None
    latest = soup.select_one(".latest-bar a")   # "Chapter 4611": the site numbers every chapter
    m = re.search(r"Chapter\s+(\d+)", _text(latest)) if latest else None
    if m:
        chapters = int(m.group(1))
    updated = None
    m = re.search(r"\d{4}-\d{2}-\d{2}", value("updated"))
    if m:
        try:
            updated = datetime.strptime(m.group(0), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return Candidate(url=url, title=_text(soup.select_one("h1.novel-title")),
                     author=value("author") or None,
                     synopsis=_text(soup.select_one("#tab-desc .prose")), genres=genres,
                     tags=[_text(t) for t in soup.select(".nf-tags-footer .tag") if _text(t)],
                     chapters=chapters, rating=rating, votes=votes, rating_scale=10,
                     last_update=updated)
