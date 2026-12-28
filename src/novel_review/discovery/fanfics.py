"""fanfics.me Originals layout (Russian). Written from the site's HTML."""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..filters import Candidate

# genre label on config.ru.yaml -> genre[] id from https://fanfics.me/find
GENRES = {
    "Фэнтези": "26",
    "Боевое фэнтези": "26",
    "Героическое фэнтези": "26",
    "Эпическое фэнтези": "26",
    "Бытовое фэнтези": "26",
    "Технофэнтези": "26",
    "Уся": "26",
    "Фантастика": "42",
    "Боевая фантастика": "42",
    "Социальная фантастика": "35",
    "Научная фантастика": "35",
    "ЛитРПГ": "36",
    "РеалРПГ": "36",
    "Попаданцы": "38",
    "Попаданцы в магические миры": "38",
    "Попаданцы во времени": "38",
    "Назад в СССР": "38",
    "Бояръ-Аниме": "26",
    "Постапокалипсис": "37",
    "Альтернативная история": "0",
    "Историческая проза": "0",
    "Исторические приключения": "0",
    "Детектив": "28",
    "Триллер": "25",
    "Ужасы": "8",
    "Приключения": "1",
    "Экшен": "15",
    "Мистика": "34",
    "Юмор": "4",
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


def _parse_count(el) -> int | None:
    if not el:
        return None
    title = el.get("title") or ""
    digits = re.sub(r"\D", "", title)
    if digits:
        return int(digits)
    raw = _text(el).casefold().replace(" ", "").replace("\u00a0", "")
    m = re.match(r"(\d+(?:[.,]\d+)?)([kкmм]?)", raw)
    if not m:
        return None
    val = float(m.group(1).replace(",", "."))
    mult = {"k": 1_000, "к": 1_000, "m": 1_000_000, "м": 1_000_000}.get(m.group(2), 1)
    return int(val * mult)


def listing_url(base: str, genre: str, page: int) -> str:
    """Originals only (`fandom1=1`), sorted by popularity (`sort=stat`)."""
    gid = _BY_CASE.get(genre.casefold())
    if gid is not None and genre != "most-popular":
        return f"{base}/find?fandom1=1&genre[]={gid}&sort=stat&page={page}"
    return f"{base}/find?fandom1=1&sort=stat&page={page}"


def _meta_value(meta_el, label: str) -> str:
    if not meta_el:
        return ""
    text = meta_el.get_text("\n", strip=True)
    m = re.search(rf"{re.escape(label)}:\s*(.+)", text)
    return m.group(1).strip() if m else ""


def _status_from(text: str) -> str | None:
    low = (text or "").casefold()
    if "закончен" in low or "завершен" in low:
        return "completed"
    if "в процессе" in low:
        return "ongoing"
    return None


def _full_summary(cell) -> str:
    if not cell:
        return ""
    # Copy to avoid mutating caller soup if reused
    frag = BeautifulSoup(str(cell), "lxml")
    for toggle in frag.select("span[id$='_summary_sub_link']"):
        toggle.decompose()
    return _text(frag)


def parse_listing(html: str, base: str) -> list[ListItem]:
    soup = BeautifulSoup(html, "lxml")
    items: list[ListItem] = []
    for table in soup.select(".FicTable"):
        a = table.select_one(".FicTable_Title h4 a[href^='/fic']")
        title = _text(a)
        if not a or not title:
            continue
        meta = table.select_one(".FicTbl_meta")
        rating_txt = _meta_value(meta, "Рейтинг").upper()
        # NC-17 / NC-21 require a logged-in 18+ account for reading and downloading
        if "NC-17" in rating_txt or "NC-21" in rating_txt:
            continue
        url = urljoin(base, a["href"].split("#", 1)[0])
        author = _text(meta.select_one("a.user")) if meta else None
        genres_raw = _meta_value(meta, "Жанры")
        genres = [g.strip() for g in genres_raw.split(",") if g.strip()] if genres_raw else []
        tags = [_text(t) for t in meta.select("a[href*='keyword=']") if _text(t)] if meta else []
        status = _status_from(_meta_value(meta, "Статус") or _text(meta))
        synopsis = _full_summary(table.select_one(".FicTbl_sammary"))
        votes = _parse_count(table.select_one(".ReadersCount")) or _parse_count(table.select_one(".Views"))
        cand = Candidate(
            url=url,
            title=title,
            author=author or None,
            synopsis=synopsis,
            genres=genres,
            tags=tags,
            status=status,
            votes=votes,
        )
        items.append(ListItem(url, title, author or None, cand))
    return items


def parse_novel(html: str, url: str) -> Candidate:
    soup = BeautifulSoup(html, "lxml")
    h1 = soup.select_one("h1")
    title = _text(h1)
    author = _text(soup.select_one("a.user")) or None
    summary = soup.select_one(".summary_text_fic3, .FicTbl_sammary")
    synopsis = _full_summary(summary)
    meta = soup.select_one(".FicHead, .FicTbl_meta") or soup
    genres_raw = _meta_value(meta, "Жанры")
    genres = [g.strip() for g in genres_raw.split(",") if g.strip()] if genres_raw else []
    tags = [_text(t) for t in soup.select("a[href*='keyword=']") if _text(t)]
    status = _status_from(_meta_value(meta, "Статус") or _text(meta))
    ch_ids = {
        m.group(1)
        for a in soup.select("a[href*='read.php?id=']")
        if (m := re.search(r"chapter=(\d+)", a.get("href", "")))
    }
    return Candidate(
        url=url,
        title=title,
        author=author,
        synopsis=synopsis,
        genres=genres,
        tags=list(dict.fromkeys(tags)),
        status=status,
        chapters=len(ch_ids) or None,
    )
