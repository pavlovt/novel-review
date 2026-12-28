"""ficbook.net Originals layout (Russian). Written from the site's HTML.

When Cloudflare returns its managed security challenge ("Проверка безопасности"), parsers
fail cleanly by returning no candidates / empty title without attempting any bypass.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..filters import Candidate


@dataclass
class ListItem:
    url: str
    title: str
    author: str | None = None
    candidate: Candidate | None = None


def is_cloudflare_challenge(html: str) -> bool:
    low = (html or "").casefold()
    return (
        "проверка безопасности" in low
        and ("cloudflare" in low or "ray id" in low or "cf-" in low)
    ) or "cf-challenge" in low


def _text(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""


def _int(text: str) -> int | None:
    digits = re.sub(r"\D", "", text or "")
    return int(digits) if digits else None


def listing_url(base: str, genre: str, page: int) -> str:
    # Genre mapping is not implemented: only a numeric ficbook tag id selects a tag listing, and
    # every genre label of the config (none is numeric) maps to the same Originals listing
    # (``discover`` fetches that page once per call however many genres share it). The tag ids
    # of the site's genres are not known here, so none is guessed.
    if genre and genre.isdigit():
        return f"{base}/tags/{genre}?p={page}"
    return f"{base}/fanfiction/no_fandom/originals?p={page}"


def _dl_map(scope) -> dict[str, BeautifulSoup]:
    out: dict[str, BeautifulSoup] = {}
    for dl in scope.select("dl.fanfic-inline-info, dl"):
        dt = dl.select_one("dt")
        dd = dl.select_one("dd")
        if dt and dd:
            key = _text(dt).rstrip(":").strip().casefold()
            out[key] = dd
    return out


def _status_from(art) -> str | None:
    if art.select_one(".ds-label-status-finished"):
        return "completed"
    if art.select_one(".ds-label-status-in-progress"):
        return "ongoing"
    txt = _text(art).casefold()
    if "завершён" in txt or "завершен" in txt:
        return "completed"
    if "в процессе" in txt:
        return "ongoing"
    return None


def parse_listing(html: str, base: str) -> list[ListItem]:
    if is_cloudflare_challenge(html):
        return []
    soup = BeautifulSoup(html, "lxml")
    items: list[ListItem] = []
    for art in soup.select("article.fanfic-inline"):
        a = art.select_one("h3.fanfic-inline-title a.visit-link, h3.fanfic-inline-title a[href]")
        title = _text(a)
        if not a or not title:
            continue
        info = _dl_map(art)
        fandom_dd = info.get("фэндом")
        if fandom_dd and "ориджинал" not in _text(fandom_dd).casefold():
            continue
        url = urljoin(base, a["href"].split("?", 1)[0])
        author_dd = info.get("автор")
        author = _text(author_dd.select_one("a[href^='/authors/']")) if author_dd else None
        if not author and author_dd:
            author = _text(author_dd) or None
        size_txt = _text(info.get("размер")) if "размер" in info else ""
        m_ch = re.search(r"(\d+)\s+част", size_txt)
        chapters = int(m_ch.group(1)) if m_ch else None
        tags = [_text(t) for t in art.select(".tags a.tag") if _text(t)]
        likes = _int(_text(art.select_one(".js-like-count")))
        synopsis = _text(art.select_one(".fanfic-description-text"))
        status = _status_from(art)
        series = art.select_one("a[href^='/series/']")
        cand = Candidate(
            url=url,
            title=title,
            author=author,
            synopsis=synopsis,
            genres=["Ориджиналы"],
            tags=tags,
            status=status,
            chapters=chapters,
            votes=likes,
            cycle_url=urljoin(base, series["href"]) if series else "",
        )
        items.append(ListItem(url, title, author, cand))
    return items


def parse_novel(html: str, url: str) -> Candidate:
    if is_cloudflare_challenge(html):
        return Candidate(url=url, title="")
    soup = BeautifulSoup(html, "lxml")
    title = _text(soup.select_one("h1"))
    author = _text(soup.select_one("a[href^='/authors/']")) or None
    desc = soup.select_one(".fanfic-description-text, [itemprop='description']")
    synopsis = desc.get_text("\n", strip=True) if desc else ""
    tags = [_text(t) for t in soup.select(".tags a.tag") if _text(t)]
    parts = len(soup.select("ul.list-of-fanfic-parts li a[href^='/readfic/']")) or None
    status = _status_from(soup)
    likes = _int(_text(soup.select_one(".js-like-count")))
    return Candidate(
        url=url,
        title=title,
        author=author,
        synopsis=synopsis,
        genres=["Ориджиналы"],
        tags=list(dict.fromkeys(tags)),
        status=status,
        chapters=parts,
        votes=likes,
    )
