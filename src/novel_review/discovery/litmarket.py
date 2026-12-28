"""litmarket.ru layout (Russian self-publishing). Written from the site's HTML/JSON-LD."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..filters import Candidate

# genre label on config.ru.yaml -> slug from https://litmarket.ru/genres
GENRES = {
    "Фэнтези": "fantasy",
    "Боевое фэнтези": "fantasy_battle",
    "Героическое фэнтези": "heroic_fantasy",
    "Эпическое фэнтези": "epic_fantasy",
    "Бытовое фэнтези": "ordinary_%20fantasy",
    "Технофэнтези": "fantasy",
    "Уся": "wuxia",
    "Азиатское фэнтези": "aziatskoe_fentezi",
    "Фантастика": "fiction",
    "Боевая фантастика": "fighting_fiction",
    "Социальная фантастика": "social_fiction",
    "Научная фантастика": "science_fiction",
    "ЛитРПГ": "litrpg",
    "РеалРПГ": "realrpg",
    "Попаданцы": "popadantsy",
    "Попаданцы в магические миры": "popadantsy_worlds_fantasy",
    "Попаданцы во времени": "popadantsy_time",
    "Назад в СССР": "popadantsy_time",
    "Бояръ-Аниме": "boyaranime",
    "Постапокалипсис": "post_apocalypse",
    "Апокалипсис": "apocalypse",
    "Альтернативная история": "alternative_history",
    "Историческая проза": "istoricheskie-knigi",
    "Исторические приключения": "historical_adventure",
    "Детектив": "detective",
    "Детективы": "detective",
    "Триллер": "thriller",
    "Ужасы": "horror",
    "Приключения": "adventure",
    "Боевики": "action",
    "Юмор": "humor",
    "Мистика": "mystic",
    "Городское фэнтези": "urban_fantasy",
    "Темное фэнтези": "dark_fantasy",
    "Фанфик": "fanfic",
    "Подростковая проза": "teenage%20prose",
    "Молодежная проза": "youth%20prose",
    "Современная проза": "modern_prose",
    "Любовные романы": "love_novel",
    "Космическая фантастика": "space_fiction",
    "Магические академии": "magical_academies",
}
_BY_CASE = {k.casefold(): v for k, v in GENRES.items()}


@dataclass
class ListItem:
    url: str
    title: str
    author: str | None = None
    candidate: Candidate | None = None


def _text(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""


def _int(text: str) -> int | None:
    digits = re.sub(r"\D", "", text or "")
    return int(digits) if digits else None


def listing_url(base: str, genre: str, page: int, free_only: bool = True) -> str:
    free = "&access=free" if free_only else ""
    if genre in ("most-popular", "all", "rating"):
        return f"{base}/books/ebooks?sorting=rating{free}&page={page}"
    slug = _BY_CASE.get(genre.casefold(), genre)
    return f"{base}/books/genres/{slug}?sorting=rating{free}&page={page}"


def _is_paid_card(card) -> bool:
    price_box = card.select_one(".price-stickers")
    if not price_box:
        return False
    if price_box.select_one(".read-price_free"):
        return False
    txt = _text(price_box).casefold()
    if "бесплатно" in txt:
        return False
    return bool(re.search(r"\d+\s*(?:₽|руб)", txt))


def _status_from(text: str) -> str | None:
    low = (text or "").casefold()
    if any(w in low for w in ("завершена", "закончена", "полный текст")):
        return "completed"
    if any(w in low for w in ("в работе", "в процессе")):
        return "ongoing"
    return None


def parse_listing(html: str, base: str, free_only: bool = False) -> list[ListItem]:
    soup = BeautifulSoup(html, "lxml")
    cards = soup.select(".books-list .card") or soup.select(".card")
    items: list[ListItem] = []
    seen: set[str] = set()
    for card in cards:
        if free_only and _is_paid_card(card):
            continue
        a = card.select_one(".card-title a[href]") or card.select_one(".card-name a[href]")
        title = _text(a)
        if not a or not title:
            continue
        href = a["href"].split("?", 1)[0]
        if "/books/genres/" in href or "/books/tag/" in href or href.rstrip("/").endswith(("/ebooks", "/audiobooks")):
            continue
        url = urljoin(base, href)
        if url in seen:
            continue
        seen.add(url)
        author = _text(card.select_one(".author a, .card-author a")) or None
        genres = [_text(g) for g in card.select(".card-genres a") if _text(g)]
        tags = [_text(t).lstrip("#").strip() for t in card.select("a[href*='/books/tag/']") if _text(t)]
        synopsis = _text(card.select_one(".card-description"))
        status_el = card.select_one(".book-ebook-status, .book-bottom-statuses")
        status = _status_from(_text(status_el) or _text(card))
        rating_el = card.select_one(".rating-sticker")
        views_el = card.select_one(".views-sticker")
        votes = _int(_text(rating_el)) if rating_el else (_int(_text(views_el)) if views_el else None)
        cycle = card.select_one("a[href*='/cycles/']")
        cand = Candidate(
            url=url,
            title=title,
            author=author,
            synopsis=synopsis,
            genres=list(dict.fromkeys(genres)),
            tags=list(dict.fromkeys(tags)),
            status=status,
            votes=votes,
            cycle_url=urljoin(base, cycle["href"].split("?", 1)[0]) if cycle else "",
        )
        items.append(ListItem(url, title, author, cand))
    return items


def _ld_book(soup: BeautifulSoup) -> dict:
    for sc in soup.select("script[type='application/ld+json']"):
        raw = sc.string or sc.get_text()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        entries = data if isinstance(data, list) else [data]
        for entry in entries:
            if isinstance(entry, dict) and entry.get("@type") == "Book":
                return entry
    return {}


def parse_novel(html: str, url: str) -> Candidate:
    soup = BeautifulSoup(html, "lxml")
    ld = _ld_book(soup)
    title = _text(soup.select_one("h1")) or str(ld.get("name") or "").strip()
    author = _text(soup.select_one(".author a, [itemprop='author']")) or None
    if not author and ld.get("author"):
        a = ld["author"]
        if isinstance(a, list):
            author = ", ".join(x.get("name", "") if isinstance(x, dict) else str(x) for x in a if x) or None
        elif isinstance(a, dict):
            author = a.get("name") or None
        else:
            author = str(a)
    ann = soup.select_one(".annotation, .book-description, .description")
    synopsis = ann.get_text("\n", strip=True) if ann else str(ld.get("description") or "").strip()
    genres = [_text(a) for a in soup.select(".book-genres a, a[href*='/books/genres/']") if _text(a)]
    if not genres and ld.get("genre"):
        g = ld["genre"]
        genres = [str(x) for x in g] if isinstance(g, list) else [str(g)]
    tags = [_text(a).lstrip("#").strip() for a in soup.select("a[href*='/books/tag/']") if _text(a)]
    status = _status_from(_text(soup.select_one(".book-status, .book-ebook-status, .book-info")))
    return Candidate(
        url=url,
        title=title,
        author=author,
        synopsis=synopsis,
        genres=list(dict.fromkeys(genres)),
        tags=list(dict.fromkeys(tags)),
        status=status,
    )
