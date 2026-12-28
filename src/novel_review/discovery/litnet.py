"""litnet.com layout (Russian self-publishing, Angular SSR HTML + ng-state JSON)."""
from __future__ import annotations

import html as html_lib
import json
import re
from dataclasses import dataclass
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..filters import Candidate

# genre label on config.ru.yaml -> slug from litnet.com genres-list
GENRES = {
    "Фэнтези": "fentezi",
    "Боевое фэнтези": "boevoe-fentezi",
    "Героическое фэнтези": "fentezi",
    "Эпическое фэнтези": "epicheskoe-fentezi",
    "Бытовое фэнтези": "bytovoe-fentezi",
    "Технофэнтези": "fentezi",
    "Уся": "usya-wuxia",
    "Фантастика": "fantastika",
    "Боевая фантастика": "boevaya-fantastika",
    "Социальная фантастика": "fantastika",
    "Научная фантастика": "nauchnaya-fantastika",
    "ЛитРПГ": "litrpg",
    "РеалРПГ": "realrpg",
    "Попаданцы": "popadancy",
    "Попаданцы в магические миры": "popadancy-v-drugie-miry",
    "Попаданцы во времени": "popadancy-vo-vremeni",
    "Назад в СССР": "popadancy-vo-vremeni",
    "Бояръ-Аниме": "bojar-anime",
    "Постапокалипсис": "postapokalipsis",
    "Альтернативная история": "alternativnaya-istoriya",
    "Историческая проза": "istoricheskiy-roman",
    "Исторические приключения": "istoricheskiy-roman",
    "Детектив": "detektivy",
    "Детективы": "detektivy",
    "Триллер": "trillery",
    "Ужасы": "mistikaujasy",
    "Боевик": "boevik",
    "Юмор": "yumor",
    "Мистика/Ужасы": "mistikaujasy",
    "Городское фэнтези": "gorodskoe-fentezi",
    "Тёмное фэнтези": "temnoe-fentezi",
    "Фанфик": "fanfik",
    "Подростковая проза": "podrostkovaya-proza",
    "Молодежная проза": "molodejnaya-proza",
    "Современная проза": "sovremennaya-proza",
    "Любовные романы": "lyubovnye-romany",
    "Космическая фантастика": "kosmicheskaya-fantastika",
    "Магическая академия": "magicheskaya-akademiya",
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


def _strip_html(raw: str) -> str:
    t = re.sub(r"<br\s*/?>|</p>", "\n", raw or "", flags=re.IGNORECASE)
    return html_lib.unescape(re.sub(r"<[^>]+>", "", t)).strip()


def listing_url(base: str, genre: str, page: int, free_only: bool = True) -> str:
    slug = "all" if genre in ("most-popular", "all") else _BY_CASE.get(genre.casefold(), genre)
    free = "cost=free&" if free_only else ""
    return f"{base}/ru/top/{slug}?{free}page={page}"


def _is_paid_text(text: str) -> bool:
    if "бесплатно" in (text or "").casefold():
        return False
    return bool(re.search(r"\d+(?:[.,]\d+)?\s*₽", text or ""))


def _status_from(text: str) -> str | None:
    low = (text or "").casefold()
    if any(w in low for w in ("закончена", "полный текст", "завершена")):
        return "completed"
    if "в процессе" in low:
        return "ongoing"
    return None


def parse_listing(html: str, base: str, free_only: bool = True) -> list[ListItem]:
    soup = BeautifulSoup(html, "lxml")
    items: list[ListItem] = []
    seen: set[str] = set()
    for card in soup.select(".book-card"):
        full_text = _text(card)
        if free_only and _is_paid_text(full_text):
            continue
        a = card.select_one("h4.book-card__title a[href*='/ru/book/']")
        if not a:
            for cand_a in card.select("a[href*='/ru/book/']"):
                txt = _text(cand_a)
                if txt and txt not in ("16+", "18+", "Бесплатно") and "₽" not in txt:
                    a = cand_a
                    break
        title = _text(a)
        if not a or not title:
            continue
        url = urljoin(base, a["href"].split("?", 1)[0])
        if url in seen:
            continue
        seen.add(url)
        author_el = card.select_one("a.book-card__author") or card.select_one("a[href*='-u']")
        author = _text(author_el) or None
        genres = []
        for g in card.select("a[href^='/ru/top/']"):
            gtxt = re.sub(r"^\d+\s+", "", _text(g)).strip()
            if gtxt and gtxt not in genres:
                genres.append(gtxt)
        syn_el = card.select_one(".book-card__annotation, .book-card__description, .book-card__text")
        synopsis = _text(syn_el)
        status = _status_from(full_text)
        cycle = card.select_one("a.book-card__cycle[href]")
        cand = Candidate(
            url=url,
            title=title,
            author=author,
            synopsis=synopsis,
            genres=genres,
            status=status,
            cycle_url=urljoin(base, cycle["href"]) if cycle else "",
        )
        items.append(ListItem(url, title, author, cand))
    return items


def extract_ng_book(html: str) -> dict | None:
    """Pull the book metadata dict from litnet's SSR ``script#ng-state`` JSON if present."""
    soup = BeautifulSoup(html, "lxml")
    ng = soup.select_one("script#ng-state")
    if not ng or not (ng.string or ng.get_text()):
        return None
    try:
        data = json.loads(ng.string or ng.get_text())
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    for v in data.values():
        if not isinstance(v, dict):
            continue
        body = v.get("b") if isinstance(v.get("b"), dict) else v.get("body")
        if isinstance(body, dict) and body.get("title") and (
            "annotation" in body or "total_chr_length" in body or "prices" in body
        ):
            return body
    return None


def parse_novel(html: str, url: str) -> Candidate:
    book = extract_ng_book(html)
    soup = BeautifulSoup(html, "lxml")
    if book:
        author = None
        if isinstance(book.get("author"), dict):
            author = book["author"].get("name") or None
        genres = [g["name"] for g in (book.get("genres") or []) if isinstance(g, dict) and g.get("name")]
        status = "completed" if book.get("finished_at") else "ongoing"
        chapters = book.get("chapters") if isinstance(book.get("chapters"), int) else None
        return Candidate(
            url=url,
            title=str(book.get("title") or "").strip(),
            author=author,
            synopsis=_strip_html(str(book.get("annotation") or "")),
            genres=genres,
            status=status,
            chapters=chapters,
        )
    title = _text(soup.select_one("h1"))
    author_el = soup.select_one("a.author, a[href*='/ru/'][href*='-u']")
    author = re.sub(r"\s*Автор\b.*$", "", _text(author_el)).strip() or None
    ann = soup.select_one(".book-annotation, .annotation, #annotation")
    synopsis = ann.get_text("\n", strip=True) if ann else ""
    genres = [re.sub(r"^\d+\s+", "", _text(g)).strip() for g in soup.select("a[href^='/ru/top/']") if _text(g)]
    status = _status_from(_text(soup))
    return Candidate(
        url=url,
        title=title,
        author=author,
        synopsis=synopsis,
        genres=list(dict.fromkeys(genres)),
        status=status,
    )
