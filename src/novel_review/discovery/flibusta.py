"""flibusta.site layout (Russian book library). Written from the site's HTML.

A genre list is read newest first (``/g/<code>/Time``): the site's "by popularity" order
often answers "Сервер перегружен" for its large genres. That answer comes with HTTP 200, so
``parse_listing`` raises on it: a list that could not be read must not look like an empty one.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..filters import Candidate

# the genre names of config.ru.yaml (and a few more) -> the site's genre codes
GENRES = {
    "Фэнтези": "sf_fantasy",
    "Бытовое фэнтези": "sf_fantasy",
    "Боевое фэнтези": "sf_action",
    "Боевая фантастика": "sf_action",
    "Героическое фэнтези": "sf_heroic",
    "Эпическое фэнтези": "sf_epic",
    "Городское фэнтези": "sf_fantasy_city",
    "Юмористическое фэнтези": "sf_humor",
    "Технофэнтези": "sf_technofantasy",
    "Фантастика": "sf_etc",
    "Научная фантастика": "sf",
    "Космическая фантастика": "sf_space",
    "Социальная фантастика": "sf_social",
    "Киберпанк": "sf_cyberpunk",
    "Стимпанк": "sf_stimpank",
    "ЛитРПГ": "sf_litrpg",
    "РеалРПГ": "sf_realrpg",
    "Попаданцы": "popadancy",
    "Попаданцы в магические миры": "popadancy",
    "Попаданцы во времени": "popadancy",
    "Назад в СССР": "popadancy",
    "Хроноопера": "hronoopera",
    "Бояръ-Аниме": "boyar_anime",
    "Постапокалипсис": "sf_postapocalyptic",
    "Альтернативная история": "sf_history",
    "Историческая проза": "prose_history",
    "Исторические приключения": "adv_history",
    "Детектив": "det_classic",
    "Триллер": "thriller",
    "Ужасы": "sf_horror",
    "Мистика": "sf_mystic",
}
_BY_CASE = {k.casefold(): v for k, v in GENRES.items()}
_BOOK_RE = re.compile(r"^/b/(\d+)/?$")
_AUTHOR_RE = re.compile(r"^/a/\d+/?$")
_OVERLOADED = "сервер перегружен"


class Overloaded(RuntimeError):
    """The site answered "Сервер перегружен" in place of the page."""


@dataclass
class ListItem:
    url: str
    title: str
    author: str | None = None


def _text(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""


def book_id(url: str) -> str:
    """The number in a book's address (``/b/<id>``, also with ``/read``, ``/fb2``...), or ''."""
    m = re.search(r"/b/(\d+)(?:/|$|\?|#)", url + "/")
    return m.group(1) if m else ""


def is_overloaded(html: str) -> bool:
    return _OVERLOADED in (html or "")[:200_000].casefold()


def listing_url(base: str, genre: str, page: int) -> str:
    if genre in ("most-popular", "popular"):
        return f"{base}/stat/b"          # one page: the site's most read books
    code = _BY_CASE.get(genre.casefold(), genre)
    return f"{base}/g/{code}/Time" + (f"?page={page - 1}" if page > 1 else "")   # the site counts from 0


def parse_listing(html: str, base: str) -> list[ListItem]:
    soup = BeautifulSoup(html, "lxml")
    main = soup.select_one("#main") or soup
    for top in main.select("#content-top"):
        top.decompose()                  # the alphabet bar and the blocks above the page
    # a genre page lists its books in an <ol>, the "popular books" page in a <ul>
    root = main.find("ol") or next((u for u in main.find_all("ul") if u.select_one("a[href^='/b/']")), None)
    if root is None:
        if is_overloaded(_text(main)):
            raise Overloaded("flibusta.site says its server is overloaded")
        return []
    items: list[ListItem] = []
    seen: set[str] = set()
    authors: list[str] = []
    fresh = True                         # the next author link starts a new group of authors
    for a in root.select("a[href]"):
        href = a["href"].split("?", 1)[0].split("#", 1)[0]
        if _AUTHOR_RE.match(href):
            if fresh:
                authors, fresh = [], False
            if _text(a):
                authors.append(_text(a))
            continue
        m = _BOOK_RE.match(href)
        if not m:
            continue
        fresh = True
        url = urljoin(base, f"/b/{m.group(1)}")
        if url in seen or not _text(a):
            continue
        seen.add(url)
        items.append(ListItem(url, _text(a), ", ".join(authors) or None))
    return items


_FILE_LINK = re.compile(r"""href=["']/b/\d+/(fb2|epub)["']""")
# A book that was added in another format than FB2 has one link, to the file as it was added.
_OWN_FILE_LINK = re.compile(r"""href=["']/b/\d+/download["'][^>]*>[^<]*?\b(epub|fb2)\b""", re.IGNORECASE)


def files(html: str) -> list[tuple[str, str]]:
    """``(kind, last part of the address)`` of each FB2 and EPUB file a book page offers, the FB2
    first. A book added as FB2 has ``/fb2`` and ``/epub`` (made from it by the site); one added
    as EPUB has only ``/download``. Empty for a book withdrawn at its rightholder's request and
    for one kept only as PDF, DjVu or the like."""
    found = {(kind, kind) for kind in _FILE_LINK.findall(html or "")}
    found |= {(kind.lower(), "download") for kind in _OWN_FILE_LINK.findall(html or "")}
    return sorted(found, key=lambda f: (f[0] != "fb2", f[1] == "download"))


def has_file(html: str) -> bool:
    """Whether a book page offers the book as FB2 or EPUB (see ``files``)."""
    return bool(files(html))


def parse_novel(html: str, url: str) -> Candidate:
    soup = BeautifulSoup(html, "lxml")
    main = soup.select_one("#main") or soup
    for top in main.select("#content-top"):
        top.decompose()
    h1 = main.select_one("h1.title") or main.select_one("h1")
    # the heading names the file type too: "Охота на крыс (fb2)"
    title = re.sub(r"\s*\((?:fb2|epub|mobi|pdf|djvu|txt|rtf|doc|docx|html?)\)\s*$", "", _text(h1),
                   flags=re.IGNORECASE)
    authors: list[str] = []
    if h1 is not None:
        for sib in h1.next_siblings:     # the authors stand right after the heading; translators follow in brackets
            name = getattr(sib, "name", None)
            if name == "a" and _AUTHOR_RE.match(sib.get("href", "")):
                authors.append(_text(sib))
            elif (name is None and "(" in str(sib)) or name not in (None, "a", "br", "script"):
                break
    genres = [_text(g) for g in main.select("a.genre") if _text(g)]
    series = [_text(s) for s in main.select("a[href^='/s/']") if _text(s)]
    synopsis = ""
    for h2 in main.select("h2"):
        if "аннотация" in _text(h2).casefold():
            paras = []
            for sib in h2.next_siblings:
                name = getattr(sib, "name", None)
                if name == "p":
                    paras.append(_text(sib))
                elif name in ("hr", "h2", "div", "table"):
                    break
            synopsis = "\n".join(p for p in paras if p)
            break
    return Candidate(url=url, title=title, author=", ".join(authors) or None, synopsis=synopsis,
                     genres=list(dict.fromkeys(genres)), tags=list(dict.fromkeys(series)))
