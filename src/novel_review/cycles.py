"""Cycles (series) of the Russian sites: which cycle a book belongs to, and the cycle's books in
reading order. Every site shows them its own way:

- author.today: linked on the listing card; the cycle's page lists 30 books at a time (and
  recommends other books below them);
- litmarket.ru: linked on the listing card; the cycle's page loads its books as JSON;
- litnet.com: named on the listing card; the book page holds the cycle's id, and the site's data
  address gives the books (the page itself holds only the first ten);
- ficbook.net: linked on the listing card; the series page lists the books;
- fanfics.me: linked on the book page only; the series page lists the books;
- fb2.top: linked on the book page only; the series page lists the books newest first.

No database here. Requests go through `russian_sources.http_get`, so they keep each site's pace and
never get around a block."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup
from rapidfuzz import fuzz

from . import russian_sources, samlib, volumes
from .dedup import normalize_title
from .sources_index import host_of

SITES = frozenset({"author.today", "litmarket.ru", "litnet.com", "ficbook.net", "fanfics.me", "fb2.top"})
MAX_PAGES = 20     # listing pages read of one cycle
_LITNET_API = "https://superapi.litnet.com/v3/cycles/{id}?limit={limit}&offset={offset}"
_LITNET_LIMIT = 50
_POSITION = re.compile(r"\s*#\s*\d+\s*$")
_CYCLE_URL = {
    "author.today": re.compile(r"/work/series/\d+"),
    "litmarket.ru": re.compile(r"/cycles/[^/]+/?$"),
    "ficbook.net": re.compile(r"/series/\d+"),
    "fanfics.me": re.compile(r"/serie\d+"),
    "fb2.top": re.compile(r"/series/\d+"),
}
_FB2TOP_BOOK = re.compile(r"^(?:https?://fb2\.top)?/[a-z0-9][^/]*-\d+$", re.IGNORECASE)


class CycleError(samlib.SamlibError):
    """The site answered, but its cycle page could not be understood."""


class NoTextError(CycleError):
    """The cycle's books (at `books`) are audiobooks only: there is nothing to read."""

    def __init__(self, url: str, books: list[str]):
        super().__init__(f"{url}: the cycle has audiobooks only, no text")
        self.books = books


@dataclass
class Part:
    title: str
    url: str
    author: str | None = None


@dataclass
class Cycle:
    url: str
    title: str
    parts: list[Part] = field(default_factory=list)   # in reading order

    @property
    def author(self) -> str | None:
        return next((p.author for p in self.parts if p.author), None)


@dataclass
class Fetched:
    """What the download of a cycle brought: a file per part url, and why the others have none."""
    files: dict[str, Path] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)


def is_cycle_url(url: str) -> bool:
    """Whether this is the page of a cycle, not of a book (litnet has no such pages)."""
    pattern = _CYCLE_URL.get(host_of(url))
    return bool(pattern and pattern.search(url.split("?", 1)[0]))


def _text(el) -> str:
    return " ".join(el.get_text(" ", strip=True).split()) if el else ""


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


def _name(text: str) -> str:
    """The cycle's own name in a heading such as 'Цикл «Имя»' or 'Серия книг «Имя»'."""
    text = " ".join((text or "").split())
    if (a := text.find("«")) >= 0 and (b := text.rfind("»")) > a:
        text = text[a + 1:b]
    return re.sub(r"^(?:Цикл|Серия)\s*:\s*", "", text, flags=re.IGNORECASE).strip()


def _get(url: str, get, headers: dict | None = None) -> str:
    return russian_sources._fetch_text(url, host_of(url), get, headers)


# which cycle a book page names ------------------------------------------------------------------
_PAGE_LINK = {
    "author.today": "a[href*='/work/series/']",
    "litmarket.ru": "a[href*='/cycles/']",
    "ficbook.net": "a[href^='/series/']",
    "fanfics.me": "a[href^='/serie']",
    "fb2.top": ".info-row a[href*='/series/']",
}
# the line of the book page the link stands in: other links to series (of recommended books) do not count
_LABEL = re.compile(r"\b(?:цикл|сери[яюи])", re.IGNORECASE)


def cycle_link(html: str, url: str) -> str:
    """The cycle page a book page links to; '' when the book is in none. Not for litnet."""
    for a in _soup(html).select(_PAGE_LINK[host_of(url)]):
        around = " ".join(_text(p) for p in list(a.parents)[:2])[:400]
        if is_cycle_url(urljoin(url, a["href"])) and _LABEL.search(around):
            return urljoin(url, a["href"].split("?", 1)[0])
    return ""


def _litnet_cycle(html: str) -> tuple[int, str, str] | None:
    """(id, name, author's page) of the cycle in a litnet book page's own data."""
    from .discovery.litnet import extract_ng_book
    book = extract_ng_book(html)
    cycle = (book or {}).get("cycle")
    if not isinstance(cycle, dict) or not cycle.get("id"):
        return None
    link = _soup(html).select_one("a[href*='/ru/'][href*='-u']")
    href = link["href"].split("?", 1)[0] if link else ""
    m = re.search(r"/ru/[^/]+-u\d+", href)
    return int(cycle["id"]), str(cycle.get("title") or "").strip(), m[0] if m else ""


# the books of a cycle, per site -----------------------------------------------------------------
def parse_authortoday(html: str, base: str) -> tuple[str, list[Part]]:
    soup = _soup(html)
    parts = []
    # only the numbered list: the page also shows recommended books in the same kind of rows
    for row in soup.select(".collection-work-list .book-row"):
        a = row.select_one(".book-title a[href]")
        if a and re.match(r"(?:https://author\.today)?/work/\d+", a["href"]) and _text(a):
            parts.append(Part(_text(a), urljoin(base, a["href"].split("?")[0]),
                              _text(row.select_one(".book-author a")) or None))
    return _name(_text(soup.select_one("h1"))), parts


def parse_litmarket(data: dict) -> list[Part]:
    parts = []
    for b in data.get("books") or []:
        if not (b.get("slug") and b.get("name") and b.get("ebook")):   # an audio book has no ebook
            continue
        number = next((s.get("count") for s in b.get("statistics") or [] if s.get("name") == "cycle_number"), None)
        author = ", ".join(a["name"] for a in b.get("authors") or [] if a.get("name")) or None
        parts.append((number if isinstance(number, int) else 10**6,
                      Part(" ".join(b["name"].split()), f"https://litmarket.ru/books/{b['slug']}", author)))
    return [p for _, p in sorted(parts, key=lambda x: x[0])]


def parse_litnet(items: list[dict]) -> list[Part]:
    parts = []
    for b in items:
        if not (b.get("alias") and b.get("title")) or not (b.get("flags") or {}).get("is_text", True):
            continue
        number = b.get("priority_cycle")
        parts.append((number if isinstance(number, int) and number > 0 else 10**6,
                      Part(" ".join(b["title"].split()), f"https://litnet.com/ru/book/{b['alias']}",
                           (b.get("author") or {}).get("name") or None)))
    return [p for _, p in sorted(parts, key=lambda x: x[0])]   # stable: the site's order without numbers


def parse_ficbook(html: str, base: str) -> tuple[str, list[Part]]:
    soup = _soup(html)
    parts = []
    for art in soup.select("article.fanfic-inline"):
        a = art.select_one("h3.fanfic-inline-title a[href*='/readfic/'], h3 a[href*='/readfic/']")
        if a and _text(a):
            parts.append(Part(_text(a), urljoin(base, a["href"].split("?", 1)[0]),
                              _text(art.select_one("a[href^='/authors/']")) or None))
    return _name(_text(soup.select_one("h1"))), parts


def parse_fanfics(html: str, base: str) -> tuple[str, list[Part]]:
    soup = _soup(html)
    parts = []
    for table in soup.select(".FicTable"):   # adult works too: they are books of the cycle all the same
        a = table.select_one(".FicTable_Title h4 a[href^='/fic']")
        if a and _text(a):
            parts.append(Part(_text(a), urljoin(base, a["href"].split("#", 1)[0]),
                              _text(table.select_one("a.user")) or None))
    return _name(_text(soup.select_one("h1"))), parts


def parse_fb2top(html: str, base: str) -> tuple[str, list[Part]]:
    soup = _soup(html)
    parts = []
    for li in soup.select("h1 ~ ul li, h1 ~ * ul li"):
        a = li.select_one("a[href]")
        if not a or not _FB2TOP_BOOK.match(a["href"]) or not _text(a):
            continue
        rest = re.sub(r"\(\d{4}\)\s*$", "", _text(li)[len(_text(a)):]).strip(" -–—")
        parts.append(Part(_text(a), urljoin(base, a["href"]), rest or None))
    return _name(_text(soup.select_one("h1"))), parts[::-1]   # the site shows the newest book first


_PARSERS = {"author.today": parse_authortoday, "ficbook.net": parse_ficbook,
            "fanfics.me": parse_fanfics, "fb2.top": parse_fb2top}


def _pages(url: str, get) -> tuple[str, list[Part]]:
    host = host_of(url)
    name, parts = _PARSERS[host](html := _get(url, get), url)
    for page in range(2, MAX_PAGES + 1):
        if not _soup(html).select_one(f".pagination a[href$='page={page}'], .pagination a[href$='p={page}']"):
            break
        key = "page" if f"page={page}" in html else "p"
        html = _get(f"{url}?{key}={page}", get)
        parts += _PARSERS[host](html, url)[1]
    return name, parts


def _litmarket(url: str, get) -> tuple[str, list[Part]]:
    html = _get(url, get)
    soup = _soup(html)
    holder = soup.select_one("#react-cycle-content[cycle-id]")
    if holder is None:
        raise CycleError(f"{url}: the page names no cycle")
    m = re.search(r"Цикл книг\s+(.+?)\s+автора\s", _text(soup.title))
    api = f"{url.rsplit('/cycles/', 1)[0]}/cycles/books-by-id/{holder['cycle-id']}"
    books: list[dict] = []
    page = last = 1
    while page <= min(last, MAX_PAGES):
        try:
            data = json.loads(_get(f"{api}?page={page}", get,
                                   {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}))
            books += data["books"]
            last = int((data.get("meta") or {}).get("last_page") or 1)
        except (ValueError, KeyError, TypeError) as e:
            raise CycleError(f"{url}: the list of books could not be read") from e
        page += 1
    parts = parse_litmarket({"books": books})
    # "ebook": null is how the site says that a book is only listened to
    if not parts and books and all(b.get("slug") and "ebook" in b and b["ebook"] is None for b in books):
        raise NoTextError(url, [f"https://litmarket.ru/books/{b['slug']}" for b in books])
    return m[1] if m else "", parts


def _litnet(book_url: str, get) -> tuple[str, str, list[Part]] | None:
    """(cycle url, name, books) of the cycle that the book at `book_url` is in."""
    found = _litnet_cycle(_get(book_url, get))
    if found is None:
        return None
    cid, name, author_path = found
    items: list[dict] = []
    while len(items) < MAX_PAGES * _LITNET_LIMIT:
        try:
            data = json.loads(_get(_LITNET_API.format(id=cid, limit=_LITNET_LIMIT, offset=len(items)), get,
                                   {"Accept": "application/json"}))
            got, total = data["items"], int(data["total"])
        except (ValueError, KeyError, TypeError) as e:
            raise CycleError(f"{book_url}: the list of the cycle's books could not be read") from e
        items += got
        if not got or len(items) >= total:
            break
    page = f"https://litnet.com{author_path or '/ru'}/novels?sort=cycles&scroll-to={quote(name)}&cycle={cid}"
    return page, name, parse_litnet(items)


def fetch_cycle(url: str, get=None) -> Cycle:
    """The cycle at its own page `url` (for litnet: at the page of any of its books)."""
    getter = get or russian_sources.http_get
    host = host_of(url)
    if host == "litnet.com":
        found = _litnet(url, getter)
        if found is None:
            raise CycleError(f"{url}: the book is in no cycle")
        page, name, parts = found
    elif host == "litmarket.ru":
        page, (name, parts) = url, _litmarket(url, getter)
    elif host in _PARSERS:
        page, (name, parts) = url, _pages(url, getter)
    else:
        raise CycleError(f"no cycles are known for {host}")
    unique = list({p.url: p for p in parts}.values())
    if not unique:
        raise CycleError(f"{url}: no books found on the cycle's page")
    return Cycle(page, _POSITION.sub("", name).strip() or unique[0].title, unique)


def find_cycle(book_url: str, link: str | None, get=None) -> Cycle | None:
    """The cycle the book is in; None when it is in none or is its only book. `link`: the cycle its
    listing card named ('' for none, None when the site's cards do not say)."""
    getter = get or russian_sources.http_get
    host = host_of(book_url)
    if host not in SITES or link == "":
        return None
    if host == "litnet.com":
        try:
            cycle = fetch_cycle(book_url, getter)
        except CycleError:
            if link is None:
                return None
            raise
    else:
        link = link or cycle_link(_get(book_url, getter), book_url)
        if not link:
            return None
        cycle = fetch_cycle(link, getter)
    return cycle if len(cycle.parts) > 1 else None


# files you upload for a cycle -------------------------------------------------------------------
def match_files(names: list[list[str]], parts: list[dict], cycle_title: str) -> dict[int, str]:
    """File index -> url of the part it is, for the files that can be told. `names`: what each file
    is called (the title inside it, its file name); `parts` need title, url and number."""
    scored = []
    for i, called in enumerate(names):
        for name in (n for n in called if n):
            for p in parts:
                score = samlib.title_score(p["title"], name)
                if score < 80 and volumes.numbers(p["title"]) == volumes.numbers(name):
                    a, b = normalize_title(p["title"]), normalize_title(name)
                    if min(len(a), len(b)) >= 5:   # the title with the author or the cycle beside it
                        score = max(score, fuzz.partial_ratio(a, b) - 5)
                if score >= 80:
                    scored.append((score, i, p["url"]))
                    continue
                # "3.epub", "03 - anything", "<cycle> 3": the number of the book in the cycle
                lead = re.match(r"\s*0*(\d+)\s*(?:$|[-–—._)])", name)
                rest = normalize_title(re.sub(r"\d+|\b(?:книга|том|часть|book|vol)\b", " ", name, flags=re.IGNORECASE))
                numbers = volumes.numbers(name)
                if (lead and int(lead[1]) == p["number"]) or (
                        numbers == [p["number"]] and fuzz.ratio(rest, normalize_title(cycle_title)) >= 85):
                    scored.append((70, i, p["url"]))
    out: dict[int, str] = {}
    for _, i, url in sorted(scored, key=lambda x: (-x[0], x[1])):
        if i not in out and url not in out.values():
            out[i] = url
    return out
