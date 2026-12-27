"""The Madara WordPress theme, which many translation sites use. Written from the sites' HTML. Its
search page lists by genre at the same address on every site, wherever a site keeps its novels."""
from __future__ import annotations

import re
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from ..filters import Candidate
from .novelfull import ListItem, _text


def listing_url(base: str, genre: str, page: int) -> str:
    where = f"/page/{page}/" if page > 1 else "/"
    if genre == "most-popular":            # what discover() asks for when a category lists no genre
        return f"{base}{where}?s=&post_type=wp-manga&m_orderby=views"
    slug = re.sub(r"[^a-z0-9]+", "-", genre.lower()).strip("-")
    return f"{base}{where}?s=&post_type=wp-manga&genre%5B%5D={quote(slug)}&m_orderby=rating"


def search_url(base: str, title: str) -> str:
    return f"{base}/?s={quote(title)}&post_type=wp-manga"


def parse_listing(html: str, base: str) -> list[ListItem]:
    items = []
    for row in BeautifulSoup(html, "lxml").select("div.c-tabs-item__content"):
        a = row.select_one(".post-title a[href]")
        if a:
            items.append(ListItem(urljoin(base, a["href"]), _text(a),
                                  _text(row.select_one(".mg_author .summary-content")) or None))
    return items


def parse_novel(html: str, url: str) -> Candidate:
    soup = BeautifulSoup(html, "lxml")
    info = {}
    for item in soup.select("div.post-content_item"):
        head, value = item.select_one(".summary-heading"), item.select_one(".summary-content")
        if head and value:
            info[re.sub(r"[^a-z]", "", _text(head).lower())] = value

    def names(*keys) -> list[str]:
        el = next((info[k] for k in keys if k in info), None)
        return [t for t in (_text(a) for a in el.select("a")) if t] if el else []

    def number(selector: str) -> float | None:
        m = re.search(r"\d+(?:\.\d+)?", _text(soup.select_one(selector)))
        return float(m.group()) if m else None

    alt = _text(info.get("alternative"))
    chapters = [int(m.group(1)) for a in soup.select("li.wp-manga-chapter a")
                if (m := re.search(r"(?:chapter|ch\.?)\s*(\d+)", _text(a), re.IGNORECASE))]
    rating, votes = number("#averagerate"), number("#countrate")
    title = soup.select_one(".post-title h1") or soup.select_one(".post-title h3")
    for badge in title.select("span") if title else []:
        badge.decompose()
    synopsis = soup.select_one(".description-summary .summary__content") or soup.select_one(".summary__content")
    return Candidate(url=url, title=_text(title), author=", ".join(names("authors", "author")) or None,
                     alt_names=[] if alt.upper() in ("", "N/A") else [n.strip() for n in re.split(r"[;,/]", alt) if n.strip()],
                     synopsis=_text(synopsis), genres=names("genres", "genre"), tags=names("tags", "tag"),
                     status=_text(info.get("status")).lower() or None, chapters=max(chapters, default=None),
                     rating=rating or None, votes=int(votes) if votes else None, rating_scale=5)
