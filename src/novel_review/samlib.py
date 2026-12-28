"""Free copies of Russian books on samlib.ru (Самиздат, part of the lib.ru family).

Authors publish there themselves and the site offers an EPUB for every work. Its own search is
closed to guests, so a book is found through the author: the per-letter author index lists every
author, the author page lists the works. A copy is accepted only when the author's name and the
title agree and the text is about as long as the book it should replace; anything else raises
`NoFreeCopy`, and the runner puts the book on the manual list.

Politeness: one request at a time, at least `MIN_INTERVAL` seconds apart; the author index of a
letter (about 1 MB) is cached for two weeks."""
from __future__ import annotations

import html
import json
import os
import re
import tempfile
import threading
import time
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from rapidfuzz import fuzz

BASE = "http://samlib.ru"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
MIN_INTERVAL = 1.5          # seconds between two requests
INDEX_TTL = 14 * 86400      # seconds a cached author index stays valid
TITLE_MIN = 90              # 0-100 fuzzy title match
MIN_SIZE_SHARE = 0.6        # the copy must hold this share of the book's text
MAX_EPUB = 200 * 1024 * 1024
API_DETAILS = "https://api.author.today/v1/work/{id}/details"


class SamlibError(RuntimeError):
    """samlib.ru could not be read or gave an unusable file."""


class NoFreeCopy(SamlibError):
    """Looked properly, and there is no acceptable free copy: the book goes on the manual list."""


@dataclass
class Copy:
    title: str
    author: str
    url: str          # the work's page
    epub_url: str
    size_k: int       # samlib's size of the text, in thousands of characters
    score: float


# polite fetching ---------------------------------------------------------------------------
_lock = threading.Lock()
_last = [0.0]


def _get(url: str, headers: dict | None = None, timeout: float = 60) -> bytes:
    """GET `url`; every `get` passed around in this module has this signature."""
    with _lock:
        wait = _last[0] + MIN_INTERVAL - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read(MAX_EPUB + 1)
        except OSError as e:
            raise SamlibError(f"{url}: {e}") from e
        finally:
            _last[0] = time.monotonic()


def _page(url: str, get: Callable) -> str:
    return get(url).decode("cp1251", "replace")


# names ---------------------------------------------------------------------------------------
def _tokens(s: str) -> list[str]:
    return re.findall(r"[a-zа-я0-9]+", (s or "").casefold().replace("ё", "е"))


def names_match(book_author: str, samlib_author: str) -> bool:
    """'Андрей Гросс' = 'Гросс Андрей' = 'Гросс А.'; different first names do not match."""
    a, s = _tokens(book_author), _tokens(samlib_author)
    common = set(a) & set(s)
    # The surname has to agree: the book author's last word ('Андрей Гросс'), or both words when
    # the book writes it the other way round ('Жгулёв Пётр'). A shared first name ('Кирилл' for
    # 'Кирилл Клеванский') is not enough.
    if not a or not ((a[-1] in common and len(a[-1]) >= 3)
                     or (a[0] in common and len(a[0]) >= 3 and len(common) >= 2)):
        return False
    ra, rs = [t for t in a if t not in common], [t for t in s if t not in common]
    short, long_ = (ra, rs) if len(ra) <= len(rs) else (rs, ra)
    return all(any(x[0] == y[0] and (len(x) == 1 or len(y) == 1 or x.startswith(y) or y.startswith(x))
                   for y in long_) for x in short)


# first letters a samlib folder name can start with, by the first letter of the surname
_LETTERS = {
    "а": "a", "б": "b", "в": "wv", "г": "g", "д": "d", "е": "e", "ё": "ey", "ж": "z", "з": "z",
    "и": "i", "й": "ji", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r",
    "с": "s", "т": "t", "у": "u", "ф": "f", "х": "xh", "ц": "cz", "ч": "c", "ш": "s", "щ": "s",
    "ы": "y", "э": "e", "ю": "juy", "я": "qjy",
}


def letters_for(name_token: str) -> list[str]:
    first = name_token[:1].lower()
    if "a" <= first <= "z":
        return [first]
    return list(_LETTERS.get(first, ""))


_AUTHOR_RE = re.compile(r"<DL><a href=/(?P<letter>[a-z])/(?P<slug>[^/>\s\"]+)/?>(?P<name>[^<]+)</a>", re.IGNORECASE)


def parse_author_index(page: str) -> list[dict]:
    return [{"name": html.unescape(m["name"]).strip(), "letter": m["letter"].lower(), "slug": m["slug"]}
            for m in _AUTHOR_RE.finditer(page)]


def author_index(letter: str, cache_dir: Path | None, get: Callable = _get) -> list[dict]:
    cache = Path(cache_dir) / f"samlib-index-{letter}.json" if cache_dir else None
    if cache and cache.is_file() and time.time() - cache.stat().st_mtime < INDEX_TTL:
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    authors = parse_author_index(_page(f"{BASE}/{letter}/", get))
    if cache and authors:
        tmp_path: Path | None = None
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=cache.parent,
                prefix=f".{cache.name}.",
                suffix=".tmp",
                delete=False,
            ) as f:
                tmp_path = Path(f.name)
                f.write(json.dumps(authors, ensure_ascii=False))
            os.replace(tmp_path, cache)
        except OSError:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
    return authors


def find_authors(name: str, cache_dir: Path | None, get: Callable = _get, limit: int = 4) -> list[dict]:
    """Authors of samlib whose name matches `name`. The surname is usually the last word."""
    words = [w for w in _tokens(name) if len(w) > 1]
    candidates = list(dict.fromkeys(words[-1:] + words[:1])) if words else []
    for word in candidates:
        found = [a for letter in letters_for(word) for a in author_index(letter, cache_dir, get)
                 if names_match(name, a["name"])]
        if found:
            return found[:limit]
    return []


# works ---------------------------------------------------------------------------------------
_WORK_RE = re.compile(r"<A HREF=(?P<file>[^\s>\"]+\.shtml)><b>(?P<title>.*?)</b></A>\s*&nbsp;\s*<b>(?P<size>\d+)k</b>",
                      re.IGNORECASE | re.DOTALL)


def parse_author_works(page: str) -> list[dict]:
    return [{"file": m["file"], "title": html.unescape(re.sub(r"<[^>]+>", "", m["title"])).strip(),
             "size_k": int(m["size"])} for m in _WORK_RE.finditer(page)]


_ROMAN = re.compile(r"(?=[ivxl])x?l?x{0,3}(?:ix|iv|v?i{0,3})")


def _arabic(word: str) -> str:
    """'iii' -> '3': volumes are numbered either way, and 'Книга II' is not 'Книга III'."""
    if not _ROMAN.fullmatch(word):
        return word
    values = [{"i": 1, "v": 5, "x": 10, "l": 50}[c] for c in word]
    return str(sum(-v if any(v < w for w in values[i + 1:i + 2]) else v for i, v in enumerate(values)))


def _title_key(t: str) -> str:
    return " ".join(_arabic(w) for w in re.findall(r"[a-zа-я0-9]+", (t or "").casefold().replace("ё", "е")))


def title_score(a: str, b: str) -> float:
    """0-100. Different volume numbers never match ('Курсант 1' is not 'Курсант 3')."""
    ka, kb = _title_key(a), _title_key(b)
    if not ka or not kb or sorted(re.findall(r"\d+", ka)) != sorted(re.findall(r"\d+", kb)):
        return 0.0
    return max(fuzz.ratio(ka, kb), fuzz.token_sort_ratio(ka, kb))


def epub_link(work_page: str) -> str | None:
    m = re.search(r"href=\"?(/img/[^\"\s>]+\.epub)", work_page, re.IGNORECASE)
    return BASE + m.group(1) if m else None


def find_copy(title: str, author: str, text_length: int | None = None, cache_dir: Path | None = None,
              get: Callable = _get) -> Copy:
    """The best acceptable copy of the book, or NoFreeCopy with the reason it was not found."""
    if not author:
        raise NoFreeCopy("the book has no author name to look for")
    authors = find_authors(author, cache_dir, get)
    if not authors:
        raise NoFreeCopy(f"author {author!r} is not on samlib.ru (or publishes under another name)")
    best: tuple[float, dict, dict] | None = None
    partial = False
    for a in authors:
        works = parse_author_works(_page(f"{BASE}/{a['letter']}/{a['slug']}/", get))
        for w in works:
            score = title_score(title, w["title"])
            if score < TITLE_MIN:
                continue
            if text_length and w["size_k"] * 1000 < text_length * MIN_SIZE_SHARE:
                partial = True       # only a part of the book is there
                continue
            if best is None or (score, w["size_k"]) > (best[0], best[1]["size_k"]):
                best = (score, w, a)
    if best is None:
        raise NoFreeCopy(f"{author}: no complete work called {title!r} on samlib.ru"
                         + (" (only a part of it)" if partial else ""))
    score, w, a = best
    url = f"{BASE}/{a['letter']}/{a['slug']}/{w['file']}"
    epub = epub_link(_page(url, get))
    if not epub:
        raise NoFreeCopy(f"{url} offers no EPUB")
    return Copy(w["title"], a["name"], url, epub, w["size_k"], score)


# download ------------------------------------------------------------------------------------
_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def _safe(name: str) -> str:
    cleaned = re.sub(r"\s+", " ", re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", name)).strip(" .")[:80].strip(" .") or "book"
    return f"_{cleaned}" if cleaned.split(".")[0].casefold() in _RESERVED else cleaned


def download_copy(copy: Copy, out_dir: str | Path, get: Callable = _get) -> Path:
    """Fetch the EPUB into `out_dir`; a file that is not an EPUB is refused."""
    data = get(copy.epub_url, timeout=300)
    if len(data) > MAX_EPUB:
        raise NoFreeCopy(f"{copy.epub_url}: file is over {MAX_EPUB // 2**20} MB")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{_safe(copy.author)} - {_safe(copy.title)}.epub"
    path.write_bytes(data)
    try:
        with zipfile.ZipFile(path) as z:
            ok = "META-INF/container.xml" in z.namelist()
    except zipfile.BadZipFile:
        ok = False
    if not ok:
        path.unlink(missing_ok=True)
        raise NoFreeCopy(f"{copy.epub_url} is not an EPUB file")
    return path


def book_text_length(url: str, get: Callable = _get) -> int | None:
    """Size of the book on author.today in characters, from its public API; None when unknown."""
    m = re.search(r"/work/(\d+)", url)
    if not m:
        return None
    try:
        data = get(API_DETAILS.format(id=m.group(1)), headers={"Authorization": "Bearer guest"})
        return int(json.loads(data)["textLength"])
    except (SamlibError, ValueError, KeyError, TypeError):   # no size: the check is skipped
        return None


def fetch_epub(row: dict, out_dir: str | Path, cache_dir: Path | None = None,
               get: Callable = _get) -> Path:
    """The free copy of a novel row (an author.today book) as an EPUB in `out_dir`."""
    copy = find_copy(row["title"], row.get("author") or "", book_text_length(row["url"], get),
                     cache_dir, get)
    return download_copy(copy, out_dir, get)
