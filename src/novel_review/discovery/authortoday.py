"""author.today layout (Russian). Written from the site's HTML.

The listing card already holds everything stage 1 needs (title, author, genres, size, status,
likes, annotation), so `parse_listing` returns finished candidates and no novel page is fetched.
The books are mostly paid: this site is used to find and review them (lncrawl reads the free
opening chapters); the full book comes from a free source, see `samlib`."""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..filters import Candidate

# genre label on the site -> slug of its listing page
GENRES = {
    "Фантастика": "sci-fi", "Фэнтези": "fantasy", "Попаданцы": "popadantsy",
    "Любовные романы": "romance", "Альтернативная история": "sf-history", "ЛитРПГ": "litrpg",
    "Боевик": "action", "Фанфик": "fanfiction", "Детектив": "detective",
    "Историческая проза": "historical-fiction", "Подростковая проза": "teen-prose",
    "Приключения": "adventure", "Современная проза": "modern-prose", "Триллер": "thriller",
    "Ужасы": "horror", "Юмор": "humor", "Уся": "wuxia", "Боевое фэнтези": "fantasy-action",
    "Попаданцы в магические миры": "popadantsy-v-magicheskie-miry", "РеалРПГ": "realrpg",
    "Технофэнтези": "techno-fantasy", "Назад в СССР": "back-to-ussr",
    "Бытовое фэнтези": "everyday-fantasy", "Попаданцы во времени": "popadantsy-vo-vremeni",
    "Бояръ-Аниме": "boyar-anime", "Боевая фантастика": "sf-action", "Русреал": "rusreal",
    "Социальная фантастика": "sf-social", "Героическое фэнтези": "heroic-fantasy",
    "Исторические приключения": "historical-adventure", "Эпическое фэнтези": "epic-fantasy",
    "Постапокалипсис": "postapocalyptic",
    "Городское фэнтези": "urban-fantasy",
    "Темное фэнтези": "dark-fantasy",
}
_BY_CASE = {k.casefold(): v for k, v in GENRES.items()}
SORTS = ("likes", "views", "recent", "trending", "comments", "length")
_SIZE_RE = re.compile(r"[\d\s\u00a0]+")


@dataclass
class ListItem:
    url: str
    title: str
    author: str | None = None
    candidate: Candidate | None = None   # set: discover() uses it and fetches no novel page


def _text(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""


def listing_url(base: str, genre: str, page: int, free_only: bool = False) -> str:
    """`genre` is a label ('Боевое фэнтези'), a slug, or a sort ('likes') for all genres.
    Books of the genre, e-books only, the most liked first. With `free_only=True`, adds
    `access=free` to list only free works."""
    if genre == "most-popular":      # what discover() asks for when a category lists no genre
        genre = "likes"
    free = "&access=free" if free_only else ""
    if genre in SORTS:
        return f"{base}/work/genre/all/ebook?sorting={genre}{free}&page={page}"
    slug = _BY_CASE.get(genre.casefold(), genre)
    return f"{base}/work/genre/{slug}/ebook?sorting=likes{free}&page={page}"


def _int(text: str) -> int | None:
    digits = re.sub(r"\D", "", text or "")
    return int(digits) if digits else None


def _likes(scope) -> int | None:
    """Likes of a card or page. The visible number is shortened ('25K'); the hint has all digits."""
    hint = scope.select_one("[data-hint^='Понравилось']")
    if hint and _int(hint.get("data-hint", "")) is not None:
        return _int(hint["data-hint"])
    el = scope.select_one(".like-count")
    return _int(_text(el)) if el else None


def parse_listing(html: str, base: str) -> list[ListItem]:
    soup = BeautifulSoup(html, "lxml")
    items = []
    for row in soup.select(".book-row"):
        a = row.select_one(".book-title a[href]")
        title = _text(a)
        if not a or not title:       # an advert or placeholder card
            continue
        url = urljoin(base, a["href"].split("?")[0])
        author = _text(row.select_one(".book-author a")) or None
        genres = [_text(g) for g in row.select(".book-genres a") if _text(g)]
        details = _text(row.select_one(".book-details"))
        status = "completed" if "весь текст" in details else "ongoing" if "в процессе" in details else None
        likes = _likes(row)
        ann = row.select_one(".annotation")
        series = row.select_one(".book-details a[href*='/work/series/']")
        cand = Candidate(url=url, title=title, author=author, synopsis=ann.get_text("\n", strip=True) if ann else "",
                         genres=genres, tags=[_text(series)] if series else [], status=status,
                         votes=likes, cycle_url=urljoin(base, series["href"].split("?")[0]) if series else "")
        items.append(ListItem(url, title, author, cand))
    return items


def parse_novel(html: str, url: str) -> Candidate:
    """A work page (used by `add URL`): the same fields as a listing card, from the page."""
    soup = BeautifulSoup(html, "lxml")
    h1 = soup.select_one("h1")
    genres = [_text(a) for a in soup.select("a[href^='/work/genre/']") if _text(a)]
    tags = [_text(a) for a in soup.select("a[href^='/work/tag/']")]
    ann = soup.select_one(".annotation, #tab-annotation")
    text = _text(soup)
    status = "completed" if "весь текст" in text else "ongoing" if "в процессе" in text else None
    author = soup.select_one("a[href$='/works']")
    chapters = len(soup.select("ul.table-of-content > li")) or None
    return Candidate(url=url, title=_text(h1), author=_text(author) or None,
                     synopsis=ann.get_text("\n", strip=True) if ann else "",
                     genres=list(dict.fromkeys(genres)), tags=tags, status=status, chapters=chapters,
                     votes=_likes(soup))
