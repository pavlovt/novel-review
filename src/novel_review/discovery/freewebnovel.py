"""freewebnovel layout (freewebnovel.com and sister sites). Written from the site's HTML."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from ..filters import Candidate


@dataclass
class ListItem:
    url: str
    title: str
    rating: float | None = None
    genres: list[str] | None = None
    origin: str | None = None
    chapters: int | None = None


def _text(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""


def listing_url(base: str, genre: str, page: int) -> str:
    if genre in ("most-popular", "completed-novel", "latest-release"):
        return f"{base}/sort/{genre}" + (f"/{page}" if page > 1 else "")
    return f"{base}/genre/{quote(genre)}/{page}"


def parse_listing(html: str, base: str) -> list[ListItem]:
    soup = BeautifulSoup(html, "lxml")
    items = []
    for row in soup.select("div.li-row"):
        a = row.select_one("h3.tit a")
        if not a or not a.get("href"):
            continue
        core = row.select_one(".core span")
        try:
            rating = float(_text(core))
        except ValueError:
            rating = None
        desc = row.select(".desc .item .right")
        origin = _text(desc[0]) if len(desc) > 0 else None
        genres = [_text(g) for g in desc[1].select("a")] if len(desc) > 1 else None
        m = re.search(r"(\d+)\s+Chapters", _text(desc[2])) if len(desc) > 2 else None
        items.append(ListItem(urljoin(base, a["href"]), _text(a), rating, genres, origin,
                              int(m.group(1)) if m else None))
    return items


def parse_novel(html: str, url: str) -> Candidate:
    soup = BeautifulSoup(html, "lxml")
    fields: dict[str, object] = {}
    for item in soup.select("div.txt div.item"):
        icon = item.select_one("[title]")
        right = item.select_one(".right")
        if icon and right:
            fields[icon["title"].lower()] = right
    author = _text(fields["author"]) if "author" in fields else None
    genres = [t for t in (_text(a) for a in fields["genre"].select("a")) if t] if "genre" in fields else []
    status = _text(fields["status"]).lower() if "status" in fields else None
    rating = votes = None
    m = re.search(r"([\d.]+)\s*/\s*5\s*\(\s*(\d+)\s*votes?", _text(soup.select_one("p.vote")))
    if m:
        rating, votes = float(m.group(1)), int(m.group(2))
    synopsis = "\n".join(_text(p) for p in soup.select("div.inner p"))
    ch = None
    for a in soup.select("a[href*='/chapter-']"):
        mm = re.search(r"Chapter\s+(\d+)", a.get("title") or _text(a))
        if mm:
            ch = max(ch or 0, int(mm.group(1)))
    return Candidate(url=url, title=_text(soup.select_one("h1.tit")), author=author or None,
                     synopsis=synopsis, genres=genres, status=status, chapters=ch,
                     rating=rating, votes=votes, rating_scale=5, last_update=_updated(soup))


def _updated(soup) -> datetime | None:
    """The site's own update time (og:novel:update_time, 'YYYY-MM-DD HH:MM:SS')."""
    meta = soup.select_one('meta[property="og:novel:update_time"]')
    try:
        return datetime.strptime(meta["content"].strip(), "%Y-%m-%d %H:%M:%S") if meta else None
    except (KeyError, ValueError):
        return None
