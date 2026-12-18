"""novelfull layout (novelfull.com and sister sites). Written from the site's HTML."""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from ..filters import Candidate


@dataclass
class ListItem:
    url: str
    title: str
    author: str | None = None
    latest_chapter: int | None = None


def _text(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""


def listing_url(base: str, genre: str, page: int) -> str:
    if genre in ("most-popular", "hot-novel", "completed-novel", "latest-release-novel"):
        return f"{base}/{genre}?page={page}"
    return f"{base}/genre/{quote(genre)}?page={page}"


def parse_listing(html: str, base: str) -> list[ListItem]:
    soup = BeautifulSoup(html, "lxml")
    items = []
    for row in soup.select("div.list-truyen div.row"):
        a = row.select_one("h3.truyen-title a")
        if not a or not a.get("href"):
            continue
        ch = row.select_one(".chapter-text")
        m = re.search(r"(\d+)", _text(ch)) if ch else None
        items.append(ListItem(urljoin(base, a["href"]), _text(a), _text(row.select_one(".author")) or None,
                              int(m.group(1)) if m else None))
    return items


def parse_novel(html: str, url: str) -> Candidate:
    soup = BeautifulSoup(html, "lxml")
    info: dict[str, object] = {}
    for div in soup.select("div.info > div"):
        h = div.find("h3")
        if h:
            info[_text(h).rstrip(":").lower()] = div
    def value(key):
        div = info.get(key)
        return _text(div).split(":", 1)[-1].strip() if div else ""
    genres = [_text(a) for a in info["genre"].select("a")] if "genre" in info else []
    alt = [n.strip() for n in re.split(r"[;,]", value("alternative names")) if n.strip()]
    rating = votes = None
    small = soup.select_one("div.small")
    if small:
        nums = [_text(s) for s in small.select("span") if s.get("class") != ["text-muted"]]
        try:
            rating, votes = float(nums[0]), int(nums[1])
        except (IndexError, ValueError):
            pass
    if rating is None:
        v = soup.select_one("#rateVal")
        rating = float(v["value"]) if v and v.get("value") else None
    status = value("status").lower() or None
    synopsis = "\n".join(_text(p) for p in soup.select("div.desc-text p")) or _text(
        soup.select_one("div.desc-text"))
    chapters = None
    last = soup.select_one("ul.l-chapters a, .l-chapter a")
    if last:
        m = re.search(r"Chapter\s+(\d+)", last.get("title") or _text(last))
        chapters = int(m.group(1)) if m else None
    return Candidate(url=url, title=_text(soup.select_one("h3.title")), author=value("author") or None,
                     alt_names=alt, synopsis=synopsis, genres=genres, status=status,
                     chapters=chapters, rating=rating, votes=votes, rating_scale=10)
