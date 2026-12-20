"""novelcool layout (novelcool.com). Written from the site's HTML. The site also holds manga
under /novel/ urls, so a listing keeps only the items badged "Novel". Its ratings are out of 5."""
from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from ..filters import Candidate
from .novelfull import ListItem, _text

SORTS = ("popular", "latest", "completed", "original", "new_list")
# Genre pages the site really has (checked 2026-12-19). It answers any other name with one and
# the same generic list, which would only cost page fetches, so those are refused up front.
GENRES = frozenset(g.lower() for g in (
    "Action", "Adventure", "Comedy", "Drama", "Eastern", "Fan-fiction", "Fantasy", "Game",
    "Gender Bender", "Historical", "History", "Horror", "Isekai", "Josei", "Magical Realism",
    "Martial Arts", "Mature", "Mecha", "Mystery", "Psychological", "Reincarnation", "Romance",
    "School Life", "Sci-fi", "Seinen", "Shoujo", "Shounen", "Slice of Life", "Sports",
    "Supernatural", "System", "Tragedy", "Wuxia", "Xianxia", "Xuanhuan"))


def listing_url(base: str, genre: str, page: int) -> str:
    if genre.lower() == "most-popular":    # what discover() asks for when a category lists no genre
        genre = "popular"
    if genre.lower() in SORTS:
        name = genre.lower()
    elif genre.lower() in GENRES:
        name = quote(genre)
    else:
        raise ValueError(f"novelcool has no genre page {genre!r}")
    return f"{base}/category/{name}{f'_{page}' if page > 1 else ''}.html"


def parse_listing(html: str, base: str) -> list[ListItem]:
    soup = BeautifulSoup(html, "lxml")
    items = []
    for row in soup.select("div.book-item"):
        badge = row.select_one(".book-type")
        a = row.select_one("a[href*='/novel/']")
        if not a or not badge or _text(badge).lower() != "novel":
            continue
        title = _text(row.select_one(".book-info .book-name")) or a.get("title") or ""
        items.append(ListItem(urljoin(base, a["href"]), title))
    return items


def parse_novel(html: str, url: str) -> Candidate:
    soup = BeautifulSoup(html, "lxml")
    author = _text(soup.select_one(".bookinfo-author")).split(":", 1)[-1].strip() or None
    status = _text(soup.select_one(".bk-cate-type1")).lower() or None
    # the page carries a desktop and a mobile copy of one list, which mixes genres with the
    # site's own tags (Cultivation, Regression, Dungeons ...); the known genres are told apart
    labels = list(dict.fromkeys(
        _text(a) for a in soup.select(".bookinfo-category-list .bk-cate-item a[href*='/category/']")
        if "bk-cate-type1" not in (a.parent.get("class") or [])
        and _text(a).lower() not in ("ongoing", "completed", "updated")))
    genres = [x for x in labels if x.lower() in GENRES]
    tags = [x for x in labels if x.lower() not in GENRES]
    rating = votes = None
    rate = soup.select_one(".bookinfo-rate")
    if rate:
        m = re.search(r"([\d.]+)\s*\(\s*([\d,]+)\s*votes?", _text(rate), re.IGNORECASE)
        if m:
            rating, votes = float(m.group(1)), int(m.group(2).replace(",", ""))
    synopsis = _text(soup.select_one(".bk-summary-txt"))
    if synopsis.upper() == "N/A":
        synopsis = ""
    chapters, last_update = None, None
    for item in soup.select(".chapter-item-list .chp-item"):
        m = re.search(r"Chapter\s+(\d+)", _text(item.select_one(".chapter-item-headtitle")))
        if m:
            chapters = max(chapters or 0, int(m.group(1)))
        when = _date(_text(item.select_one(".chapter-item-time")))
        if when and (last_update is None or when > last_update):
            last_update = when
    return Candidate(url=url, title=_text(soup.select_one("h1.bookinfo-title")), author=author,
                     synopsis=synopsis, genres=genres, tags=tags, status=status, chapters=chapters,
                     rating=rating, votes=votes, rating_scale=5, last_update=last_update)


def _date(text: str) -> datetime | None:
    try:
        return datetime.strptime(text, "%b %d, %Y")
    except ValueError:
        return None
