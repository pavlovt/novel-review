"""fb2.top layout (Russian book library). Written from the site's HTML.

The site currently serves an HTTP 503 JavaScript cookie gate ("Открываем главу…") to
uncookied requests and tags LitRes preview excerpts as ``ЛитРес`` / ``download_litres``.
Parsers detect the gate page and LitRes-only items cleanly without attempting any bypass.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..filters import Candidate

GENRES = {
    "Фэнтези": "fentezi",
    "Боевое фэнтези": "boevoe-fentezi",
    "Героическое фэнтези": "geroicheskoe-fentezi",
    "Эпическое фэнтези": "epicheskoe-fentezi",
    "Бытовое фэнтези": "bytovoe-fentezi",
    "Технофэнтези": "tehnofentezi",
    "Уся": "aziatskoe-fentezi",
    "Фантастика": "fantastika",
    "Боевая фантастика": "boevaya-fantastika",
    "Социальная фантастика": "socialnaya-fantastika",
    "ЛитРПГ": "litrpg",
    "РеалРПГ": "realrpg",
    "Попаданцы": "popadancy",
    "Попаданцы в магические миры": "popadancy",
    "Попаданцы во времени": "popadancy",
    "Назад в СССР": "popadancy",
    "Бояръ-Аниме": "boyary-anime",
    "Постапокалипсис": "postapokalipsis",
    "Альтернативная история": "alternativnaya-istoriya",
    "Историческая проза": "istoricheskaya-proza",
    "Исторические приключения": "istoricheskie-priklyucheniya",
    "Детектив": "detektivy",
    "Триллер": "trillery",
    "Ужасы": "uzhasy",
}
_BY_CASE = {k.casefold(): v for k, v in GENRES.items()}
_BOOK_PATH_RE = re.compile(r"^/(?:l/)?[a-z0-9][a-z0-9_-]*-\d+/?$", re.IGNORECASE)


@dataclass
class ListItem:
    url: str
    title: str
    author: str | None = None
    candidate: Candidate | None = None


def is_cookie_gate(html: str) -> bool:
    """Return True when fb2.top returned its HTTP 503 JS cookie gate page."""
    low = (html or "").casefold()
    return ("открываем главу" in low and "rg_h=" in low) or ("rg_h=" in low and "rg_e=" in low and "rg_n" in low)


def _text(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""


def listing_url(base: str, genre: str, page: int) -> str:
    if genre in ("most-popular", "popular"):
        return f"{base}/popular-books" if page <= 1 else f"{base}/popular-books/page-{page}"
    slug = _BY_CASE.get(genre.casefold(), genre)
    return f"{base}/genres/{slug}" if page <= 1 else f"{base}/genres/{slug}/page-{page}"


def _is_litres_only(el) -> bool:
    txt = _text(el).casefold()
    if "ознакомительный фрагмент" in txt:
        return True
    return bool("литрес" in txt and el.select_one("a[href*='download_litres']"))


def _status_from(text: str) -> str | None:
    low = (text or "").casefold()
    if "завершена" in low or "полный текст" in low or "закончена" in low:
        return "completed"
    if "в процессе" in low:
        return "ongoing"
    return None


def parse_listing(html: str, base: str) -> list[ListItem]:
    if is_cookie_gate(html):
        return []
    soup = BeautifulSoup(html, "lxml")
    cards = soup.select(".book-card, .book-item, .card")
    items: list[ListItem] = []
    seen: set[str] = set()
    if cards:
        for card in cards:
            if _is_litres_only(card):
                continue
            a = None
            for cand_a in card.select("a[href]"):
                href = cand_a["href"].split("?", 1)[0].split("#", 1)[0]
                if _BOOK_PATH_RE.match(href) and _text(cand_a):
                    a = cand_a
                    break
            if not a:
                continue
            url = urljoin(base, a["href"].split("?", 1)[0].rstrip("/"))
            if url in seen:
                continue
            seen.add(url)
            title = _text(a)
            author = _text(card.select_one("a[href*='/authors/']")) or None
            genres = [_text(g) for g in card.select("a[href^='/genres/']") if _text(g)]
            ann = card.select_one(".annotation, .description, .book-description, p")
            synopsis = _text(ann)
            cand = Candidate(
                url=url,
                title=title,
                author=author,
                synopsis=synopsis,
                genres=list(dict.fromkeys(genres)),
                status=_status_from(_text(card)),
            )
            items.append(ListItem(url, title, author, cand))
        if items:
            return items

    # Fallback: match bare book links when markup uses plain rows without card classes
    for a in soup.select("a[href]"):
        href = a["href"].split("?", 1)[0].split("#", 1)[0]
        if not _BOOK_PATH_RE.match(href):
            continue
        title = _text(a)
        if not title:
            continue
        url = urljoin(base, href.rstrip("/"))
        if url in seen:
            continue
        parent = a.find_parent(["div", "li", "tr", "article"])
        if parent and _is_litres_only(parent):
            continue
        seen.add(url)
        author = _text(parent.select_one("a[href*='/authors/']")) if parent else None
        genres = [_text(g) for g in parent.select("a[href^='/genres/']") if _text(g)] if parent else []
        cand = Candidate(
            url=url,
            title=title,
            author=author or None,
            genres=list(dict.fromkeys(genres)),
            status=_status_from(_text(parent)) if parent else None,
        )
        items.append(ListItem(url, title, author or None, cand))
    return items


def parse_novel(html: str, url: str) -> Candidate:
    if is_cookie_gate(html):
        return Candidate(url=url, title="")
    soup = BeautifulSoup(html, "lxml")
    title = _text(soup.select_one("h1"))
    author = _text(soup.select_one("a[href*='/authors/']")) or None
    genres = [_text(g) for g in soup.select("a[href^='/genres/']") if _text(g)]
    tags = [_text(s) for s in soup.select("a[href*='/series/']") if _text(s)]
    ann = soup.select_one(".annotation, .book-description, .description, [itemprop='description']")
    synopsis = ann.get_text("\n", strip=True) if ann else ""
    full_txt = _text(soup)
    status = _status_from(full_txt)
    m_pages = re.search(r"объ[её]м:\s*(\d+)\s*стран", full_txt, re.IGNORECASE)
    chapters = int(m_pages.group(1)) if m_pages else None
    return Candidate(
        url=url,
        title=title,
        author=author,
        synopsis=synopsis,
        genres=list(dict.fromkeys(genres)),
        tags=list(dict.fromkeys(tags)),
        status=status,
        chapters=chapters,
    )
