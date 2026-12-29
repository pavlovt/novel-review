"""Offline tests for the 6 Russian sources, direct-first downloads, sampling, and fallback chain."""
import io
import json
import zipfile

import pytest

from novel_review import fb2, russian_sources, samlib
from novel_review.config import ADAPTERS, ConfigError, load_config, parse_config
from novel_review.discovery import (
    LAYOUTS,
    authortoday,
    fanfics,
    fb2top,
    ficbook,
    litmarket,
    litnet,
)
from novel_review.engine import EngineError


def _make_epub(title: str = "Тестовая книга", author: str = "Иван Петров", n_chapters: int = 2) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml",
                   '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="OEBPS/content.opf" '
                   'media-type="application/oebps-package+xml"/></rootfiles></container>')
        items = "".join(f'<item id="c{i}" href="chapter_{i:05d}.xhtml" media-type="application/xhtml+xml"/>'
                        for i in range(1, n_chapters + 1))
        refs = "".join(f'<itemref idref="c{i}"/>' for i in range(1, n_chapters + 1))
        z.writestr("OEBPS/content.opf",
                   f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
                   f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                   f'<dc:title>{title}</dc:title><dc:creator>{author}</dc:creator></metadata>'
                   f'<manifest>{items}</manifest><spine>{refs}</spine></package>')
        for i in range(1, n_chapters + 1):
            body = f"<h1>Глава {i}</h1><p>" + ("Текст главы для проверки. " * 20) + "</p>"
            z.writestr(f"OEBPS/chapter_{i:05d}.xhtml", f"<html><body>{body}</body></html>")
    return buf.getvalue()


def _make_fb2(title: str = "Тестовая книга", author: str = "Иван Петров", extra: str = "") -> bytes:
    first, _, last = author.partition(" ")
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
        f"<description><title-info><book-title>{title}</book-title>"
        f"<author><first-name>{first}</first-name><last-name>{last}</last-name></author>"
        "<lang>ru</lang></title-info></description>"
        "<body><section><title><p>Глава 1</p></title>"
        "<p>" + ("Достаточно длинный текст книги. " * 25) + "</p>"
        f"{extra}</section></body></FictionBook>"
    ).encode("utf-8")


def _fake_http(routes: dict):
    seen: list[str] = []

    def get(url, headers=None, timeout=60):
        seen.append(url)
        if url not in routes:
            return 404, {}, b"not found"
        val = routes[url]
        if isinstance(val, tuple):
            return val
        if isinstance(val, str):
            return 200, {"content-type": "text/html; charset=utf-8"}, val.encode("utf-8")
        return 200, {"content-type": "application/octet-stream"}, val

    get.seen = seen
    return get


# --- config & adapters registry ---------------------------------------------------------------

def test_config_adapters_and_free_only_validation():
    for name in ("authortoday", "litmarket", "litnet", "fanfics", "ficbook", "fb2top", "flibusta"):
        assert name in ADAPTERS and name in LAYOUTS
    ru = load_config("config.ru.yaml")
    assert set(ru.sites) == {
        "author.today", "litmarket.ru", "litnet.com", "fanfics.me", "ficbook.net", "fb2.top",
        "flibusta.site",
    }
    assert ru.sites["litmarket.ru"].free_only is True
    assert ru.sites["litnet.com"].free_only is True
    base = {"categories": {"a": {"genres": ["x"]}}, "sites": {"author.today": {"adapter": "authortoday", "free_only": "yes"}}}
    with pytest.raises(ConfigError, match="free_only"):
        parse_config(base)


def test_authortoday_free_only_listing_url():
    assert authortoday.listing_url("https://author.today", "Боевое фэнтези", 2, free_only=True) == \
        "https://author.today/work/genre/fantasy-action/ebook?sorting=likes&access=free&page=2"
    assert authortoday.listing_url("https://author.today", "most-popular", 1, free_only=True) == \
        "https://author.today/work/genre/all/ebook?sorting=likes&access=free&page=1"


def test_litmarket_listing_and_novel_parsers():
    assert "ordinary_%20fantasy" in litmarket.listing_url("https://litmarket.ru", "Бытовое фэнтези", 1)
    assert "access=free" in litmarket.listing_url("https://litmarket.ru", "Фэнтези", 2, free_only=True)
    html = """<div class="books-list">
      <div class="card"><div class="price-stickers"><div class="sticker read-price read-price_free">бесплатно</div></div>
        <div class="book-ebook-status">Завершена</div>
        <div class="card-title"><a href="https://litmarket.ru/books/drakon">Дракон Севера</a></div>
        <div class="author"><a href="/a1">Иван Петров</a></div>
        <div class="card-genres"><a href="/books/genres/fantasy">Фэнтези</a></div>
        <a href="/books/tag/magiya">#магия</a>
        <div class="card-description">Магия и мечи.</div>
        <div class="rating-sticker">120</div></div>
      <div class="card"><div class="price-stickers"><div class="sticker">199 ₽</div></div>
        <div class="card-title"><a href="https://litmarket.ru/books/paid">Платная</a></div></div>
    </div>"""
    items = litmarket.parse_listing(html, "https://litmarket.ru", free_only=True)
    assert len(items) == 1
    c = items[0].candidate
    assert (c.title, c.author, c.status, c.votes) == ("Дракон Севера", "Иван Петров", "completed", 120)
    assert c.tags == ["магия"] and c.genres == ["Фэнтези"]


def test_litnet_listing_and_ng_state_parsers():
    assert litnet.listing_url("https://litnet.com", "ЛитРПГ", 1, free_only=True) == \
        "https://litnet.com/ru/top/litrpg?cost=free&page=1"
    html = """
      <div class="book-card">
        <h4 class="book-card__title"><a href="https://litnet.com/ru/book/geroi-b1">Герой</a></h4>
        <a class="book-card__author" href="/ru/a-u1">Анна Смирнова</a>
        <a href="/ru/top/litrpg">1 ЛитРПГ</a>
        <span>Закончена</span><span>Бесплатно</span>
      </div>
      <div class="book-card">
        <h4 class="book-card__title"><a href="https://litnet.com/ru/book/paid-b2">Платная</a></h4>
        <span>189 ₽</span>
      </div>"""
    items = litnet.parse_listing(html, "https://litnet.com", free_only=True)
    assert len(items) == 1 and items[0].title == "Герой" and items[0].candidate.genres == ["ЛитРПГ"]

    ng = {"k": {"b": {"title": "Герой", "annotation": "<p>Описание</p>", "author": {"name": "Анна Смирнова"},
                      "genres": [{"name": "ЛитРПГ"}], "finished_at": "2026-01-01", "chapters": 10,
                      "prices": {"price": 0}}}}
    cand = litnet.parse_novel(f'<html><script id="ng-state">{json.dumps(ng)}</script></html>',
                              "https://litnet.com/ru/book/geroi-b1")
    assert (cand.title, cand.author, cand.status, cand.chapters) == ("Герой", "Анна Смирнова", "completed", 10)


def test_fanfics_listing_skips_nc17_and_keeps_full_summary():
    assert "fandom1=1" in fanfics.listing_url("https://fanfics.me", "Фэнтези", 1)
    html = """
      <div class="FicTable" id="fic_1">
        <div class="FicTable_Title"><h4><a href="/fic1">Открытый роман</a></h4>
          <span class="ReadersCount" title="Количество читателей 500">500</span></div>
        <div class="FicTbl_sammary">Начало<span id="1_summary_sub_link">...</span><span class="hidden"> и конец.</span></div>
        <div class="FicTbl_meta"><b>Автор:</b> <a class="user" href="/user1">Олег Орлов</a><br/>
          <b>Рейтинг:</b> PG-13<br/><b>Жанры:</b> Фэнтези, Приключения<br/>
          <b>Статус:</b> Закончен</div>
      </div>
      <div class="FicTable" id="fic_2">
        <div class="FicTable_Title"><h4><a href="/fic2">Закрытый 18+</a></h4></div>
        <div class="FicTbl_meta"><b>Рейтинг:</b> NC-17</div>
      </div>"""
    items = fanfics.parse_listing(html, "https://fanfics.me")
    assert len(items) == 1
    assert items[0].title == "Открытый роман"
    assert "и конец." in items[0].candidate.synopsis and "..." not in items[0].candidate.synopsis
    assert items[0].candidate.status == "completed" and items[0].candidate.votes == 500


def test_ficbook_and_fb2top_parsers_detect_gates_and_litres():
    cf = "<html><title>Проверка безопасности | Книга Фанфиков</title>Ray ID: abc cloudflare</html>"
    assert ficbook.parse_listing(cf, "https://ficbook.net") == []
    assert ficbook.parse_novel(cf, "https://ficbook.net/readfic/1").title == ""

    gate = "<title>Открываем главу…</title><script>document.cookie='rg_h=abc';rg_e=1;rg_n=0;</script>"
    assert fb2top.is_cookie_gate(gate)
    assert fb2top.parse_listing(gate, "https://fb2.top") == []

    fb_html = """<div class="book-card">
        <a href="/hroniki-123">Хроники Тириса</a>
        <a href="/authors/mahanenko">Василий Маханенко</a>
        <a href="/genres/litrpg">ЛитРПГ</a>
      </div>
      <div class="book-card">
        <a href="/sedymoy-845028">Седьмой</a>
        <span>Добавлена пользователем ЛитРес</span>
        <a href="/sedymoy-845028/download_litres">Скачать</a>
      </div>"""
    items = fb2top.parse_listing(fb_html, "https://fb2.top")
    assert [i.title for i in items] == ["Хроники Тириса"]


# --- direct download preference ---------------------------------------------------------------

def test_direct_epub_preferred_over_reader_scraping(tmp_path):
    epub = _make_epub()
    lm_url = "https://litmarket.ru/books/test-book"
    get = _fake_http({
        lm_url: '<h1>Тестовая книга</h1><a class="author" href="/a">Иван Петров</a>'
                '<a href="https://litmarket.ru/download/test-book.epub">EPUB</a>',
        "https://litmarket.ru/download/test-book.epub": epub,
    })
    p = russian_sources.download_litmarket(lm_url, tmp_path / "lm", get=get)
    assert p.read_bytes() == epub
    assert all("/reader/" not in u for u in get.seen)

    ff_url = "https://fanfics.me/fic42"
    get2 = _fake_http({
        ff_url: '<h1>Тестовая книга</h1><a class="user" href="/u1">Иван Петров</a>'
                '<div class="read_download"><a href="/download/42.epub">EPUB</a></div>',
        "https://fanfics.me/download/42.epub": epub,
    })
    p2 = russian_sources.download_fanfics(ff_url, tmp_path / "ff", get=get2)
    assert p2.read_bytes() == epub
    assert all("read.php" not in u for u in get2.seen)


def test_litmarket_reader_api_fallback_and_sample(tmp_path):
    url = "https://litmarket.ru/books/api-book"
    blocks = [
        {"type": "block", "chunk": {"type": "chapter", "mods": [{"text": "Глава 1"}]}},
        {"type": "block", "chunk": {"type": "unstyled", "mods": [{"text": "Первый абзац."}]}},
        {"type": "block", "chunk": {"type": "chapter", "mods": [{"text": "Глава 2"}]}},
        {"type": "block", "chunk": {"type": "unstyled", "mods": [{"text": "Второй абзац."}]}},
    ]
    get = _fake_http({
        url: '<h1>Книга API</h1><a class="author" href="/a">Иван Петров</a>',
        "https://litmarket.ru/reader/api-book": '<meta name="csrf-token" content="tok123"/>',
        "https://litmarket.ru/reader/data/api-book": json.dumps(
            {"book": {"bookName": "Книга API", "authorNickname": "Иван Петров", "ebookId": 777}}
        ),
        "https://litmarket.ru/reader/blocks/777": json.dumps(blocks),
    })
    out = russian_sources.download_litmarket(url, tmp_path, get=get)
    assert fb2.is_valid_epub(out.read_bytes())

    info, chs = russian_sources.sample_russian(url, first=1, last=1, get=get)
    assert info.title == "Книга API" and [c.serial for c in chs] == [1, 2]


def test_fb2top_converts_fb2_to_epub_and_rejects_trial(tmp_path):
    url = "https://fb2.top/kniga-999"
    get_ok = _fake_http({
        url: '<h1>Книга FB2</h1><a href="/authors/a">Иван Петров</a><a href="/kniga-999/download">Скачать</a>',
        f"{url}/download": '<a href="/api/download/999">fb2</a>',
        "https://fb2.top/api/download/999": _make_fb2("Книга FB2", "Иван Петров"),
    })
    out = russian_sources.download_fb2top(url, tmp_path / "ok", get=get_ok)
    assert out.suffix == ".epub" and fb2.is_valid_epub(out.read_bytes())

    get_trial = _fake_http({
        url: '<h1>Проба</h1><a href="/authors/a">Иван Петров</a><a href="/kniga-999/download">Скачать</a>',
        f"{url}/download": "",
        "https://fb2.top/api/download/999": _make_fb2("Проба", "Иван Петров", extra="Конец ознакомительного фрагмента."),
    })
    with pytest.raises(samlib.NoFreeCopy, match="trial fragment"):
        russian_sources.download_fb2top(url, tmp_path / "bad", get=get_trial)

    get_403 = _fake_http({
        url: '<h1>Блок</h1><a href="/authors/a">Иван Петров</a><a href="/kniga-999/download">Скачать</a>',
        f"{url}/download": "",
        "https://fb2.top/api/download/999": (403, {}, b"Forbidden"),
    })
    with pytest.raises(russian_sources.BlockedError, match="403"):
        russian_sources.download_fb2top(url, tmp_path / "b403", get=get_403)


def test_authortoday_free_uses_download_fn_and_paid_falls_back(tmp_path):
    cfg = load_config("config.ru.yaml")
    cfg.download.library_dir = str(tmp_path / "lib")
    free_row = {"url": "https://author.today/work/111", "title": "Бесплатная", "author": "Иван Петров", "site": "author.today"}
    dl_calls = []

    def fake_dl(url, out_dir, rate_limit=None):
        dl_calls.append(url)
        out_dir.mkdir(parents=True, exist_ok=True)
        p = out_dir / "free.epub"
        p.write_bytes(_make_epub())
        return p

    get_free = _fake_http({
        "https://api.author.today/v1/work/111/details": json.dumps({
            "status": "Free", "price": None, "promoFragment": False, "textLength": 1000,
            "chapters": [{"isAvailable": True}, {"isAvailable": True}],
        }),
    })
    p = russian_sources.download_russian(cfg, free_row, fake_dl, tmp_path / "out_free", get=get_free)
    assert p.name == "free.epub" and dl_calls == ["https://author.today/work/111"]

    paid_row = {"url": "https://author.today/work/222", "title": "Платная 2", "author": "Иван Петров", "site": "author.today"}
    epub = _make_epub("Платная 2", "Иван Петров")
    get_paid = _fake_http({
        "https://api.author.today/v1/work/222/details": json.dumps({
            "status": "Sales", "price": 150.0, "promoFragment": False, "textLength": 500,
            "chapters": [{"isAvailable": True}, {"isAvailable": False}],
        }),
        "https://litmarket.ru/books/search?q=%D0%9F%D0%BB%D0%B0%D1%82%D0%BD%D0%B0%D1%8F%202": json.dumps({
            "list": '<div class="books-list"><div class="card">'
                    '<div class="price-stickers"><div class="read-price_free">бесплатно</div></div>'
                    '<div class="card-title"><a href="https://litmarket.ru/books/p2">Платная 2</a></div>'
                    '<div class="author"><a href="/a">Иван Петров</a></div></div></div>'
        }),
        "https://litmarket.ru/books/p2": (
            '<h1>Платная 2</h1><a class="author" href="/a">Иван Петров</a>'
            '<a href="https://litmarket.ru/dl/p2.epub">EPUB</a>'
        ),
        "https://litmarket.ru/dl/p2.epub": epub,
        "https://ficbook.net/find?title=%D0%9F%D0%BB%D0%B0%D1%82%D0%BD%D0%B0%D1%8F%202": (
            403, {"cf-mitigated": "challenge"}, b"challenge"
        ),
    })
    p2 = russian_sources.download_russian(cfg, paid_row, fake_dl, tmp_path / "out_paid",
                                          cache_dir=tmp_path / "cache", get=get_paid)
    assert p2.read_bytes() == epub
    assert len(dl_calls) == 1  # paid book did not invoke lncrawl


def test_sample_russian_dispatches_and_passes_through():
    called = []
    russian_sources.sample_russian(
        "https://author.today/work/99",
        fallback_sample=lambda url, first, last: (called.append(url), ([], []))[1],
    )
    assert called == ["https://author.today/work/99"]

    get_cf = _fake_http({
        "https://ficbook.net/readfic/123": (403, {"cf-mitigated": "challenge"}, b"cf"),
    })
    with pytest.raises(EngineError, match="Cloudflare"):
        russian_sources.sample_russian("https://ficbook.net/readfic/123", get=get_cf)

    get_ln = _fake_http({
        "https://litnet.com/ru/reader/book-b1": (
            '<select><option value="1">Гл 1</option><option value="2">Гл 2</option>'
            '<option value="3">Гл 3</option></select>'
        ),
        "https://litnet.com/ru/reader/book-b1?c=1": '<div class="reader-text">Первая глава.</div>',
        "https://litnet.com/ru/reader/book-b1?c=3": '<div class="reader-text">Последняя глава.</div>',
    })
    info, chs = russian_sources.sample_russian("https://litnet.com/ru/book/book-b1", first=1, last=1, get=get_ln)
    assert info.chapter_count == 3 and [c.serial for c in chs] == [1, 3]
    assert "Первая глава." in chs[0].text and "Последняя глава." in chs[1].text


def test_samlib_latin_author_lookup(tmp_path):
    assert samlib.letters_for("smith") == ["s"]
    idx_s = '<DL><a href=/s/smith_j/>Smith John</a></DL>'.encode("cp1251")
    seen = []

    def get(url, headers=None, timeout=60):
        seen.append(url)
        return idx_s if url == "http://samlib.ru/s/" else b""

    found = samlib.find_authors("John Smith", tmp_path, get)
    assert found and found[0]["slug"] == "smith_j"
    assert seen.count("http://samlib.ru/s/") == 1


def test_every_russian_genre_is_on_a_site_and_a_site_without_it_is_not_asked():
    from novel_review import discovery
    from novel_review.config import load_config

    ru, en = load_config("config.ru.yaml"), load_config("config.yaml")
    assert not set(ru.categories) & set(en.categories)
    known = set().union(*(x.genres for x in discovery.LAYOUTS.values() if x.genres))
    assert [g for c in ru.categories.values() for g in c.genres if g.casefold() not in known] == []

    asked = []

    class Scraper:
        def get_soup(self, url):
            asked.append(url)
            return "<html></html>"

    memo = discovery.Memo()
    list(discovery.discover("author.today", "authortoday", ["Мистика", "Юмор"], scraper=Scraper(), memo=memo))
    assert len(asked) == 1 and "/humor/" in asked[0] and memo.failures == []
