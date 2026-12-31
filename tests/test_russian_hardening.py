"""The fixes of the 0.20.0 Russian-code audit: escaped chapter text, direct links of the page's own
site only, partial books refused, transient failures retried, empty samples as errors, bounded
memory, and the runner driving the real Russian download and sample code through a fake
`russian_sources.http_get`. No network: every page is a fake."""
import io
import itertools
import json
import zipfile
from types import SimpleNamespace

import pytest
from lxml import etree

from novel_review import adding, cli, discovery, engine, fb2, runner, samlib
from novel_review import russian_sources as rs
from novel_review.config import load_config
from novel_review.engine import EngineError
from novel_review.filters import Candidate
from novel_review.state import State
from novel_review.web import app as web_app
from tests.test_fb2 import SAMPLE_FB2
from tests.test_runner import FakeReviewer
from tests.test_russian import _SENTS, AUTHOR, INDEX_M, RU, RuWorld, _epub, ru_book
from tests.test_russian_sources import _fake_http, _make_epub, _make_fb2

XHTML = "{http://www.w3.org/1999/xhtml}"


def _ru_chapter(i):
    """Russian prose that passes the checks, with no sentence of another chapter number."""
    s = [f"{t[:-1]}, и шла глава {i}." for t in _SENTS]
    return " ".join(s[:3]) + "\n\n" + " ".join(s[3:7])


def _chapter_xml(epub_path, n=1):
    with zipfile.ZipFile(epub_path) as z:
        return z.read(f"OEBPS/chapter_{n:05d}.xhtml")


def _fb2_doc(body: str) -> bytes:
    return ('<?xml version="1.0" encoding="utf-8"?><FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
            "<description><title-info><book-title>T</book-title></title-info></description>"
            f"<body>{body}</body></FictionBook>").encode()


# --- 1. scraped text is escaped, FB2 markup is kept ------------------------------------------------

def test_scraped_chapter_markup_is_escaped_and_well_formed(tmp_path):
    work = "<h1>Книга</h1><a class='user'>Автор</a><a href='/read.php?id=7&chapter=0'>Гл 1</a>"
    chapter = ("<div class='chapter'><p>Код: &lt;div onclick=x&gt; &lt;img src=http://t.example/p.gif&gt;"
               " &amp; всё</p></div>")
    get = _fake_http({"https://fanfics.me/fic7": work, "https://fanfics.me/read.php?id=7&chapter=0": chapter})
    p = rs.download_fanfics("https://fanfics.me/fic7", tmp_path, get=get)
    root = etree.fromstring(_chapter_xml(p))                  # well-formed XML
    assert not list(root.iter(f"{XHTML}img")) and not list(root.iter(f"{XHTML}div"))
    assert "<div onclick=x> <img src=http://t.example/p.gif> & всё" in "".join(root.itertext())

    p2 = fb2.build_epub("T", "A", [("Глава 1", "Он набрал <p> и <pre>\n\nA & B")], tmp_path / "b.epub")
    root2 = etree.fromstring(_chapter_xml(p2))
    assert [e.text for e in root2.iter(f"{XHTML}p")] == ["Он набрал <p> и <pre>", "A & B"]


def test_every_chapter_of_a_book_is_escaped_not_only_the_first(tmp_path):
    body = "Tom & Jerry.\n\n1 < 2 <b>bold?</b>"
    p = fb2.build_epub("T", "A", [("One", body), ("Two", body), ("Three", body)], tmp_path / "b.epub")
    for n in (1, 2, 3):
        root = etree.fromstring(_chapter_xml(p, n))
        assert [e.text for e in root.iter(f"{XHTML}p")] == ["Tom & Jerry.", "1 < 2 <b>bold?</b>"]


def test_fb2_conversion_still_writes_its_own_markup(tmp_path):
    p = rs._save_direct_bytes("fb2", SAMPLE_FB2, tmp_path / "f.epub")
    raw = _chapter_xml(p, 2)
    etree.fromstring(raw)
    assert b"<strong>" in raw and b"<em>" in raw and b"&lt;strong" not in raw


def test_xml_comments_and_processing_instructions_are_not_text():
    parsed = fb2.parse_fb2(_fb2_doc("<section><p>Видимый<!-- СКРЫТЫЙ --> текст<?pi data?> конец</p>"
                                    "<!-- блок --></section>"))
    body = parsed["chapters"][0][1]
    assert "Видимый текст конец" in body and "СКРЫТЫЙ" not in body and "data" not in body
    assert "блок" not in body


# --- 2. direct-download links ------------------------------------------------------------------------

def test_direct_links_only_from_the_pages_own_site():
    page = ("<a href='http://evil.example/promo.epub'>чужая</a>"
            "<a href='http://127.0.0.1:8000/x.epub'>l</a><a href='http://[::1]/y.fb2'>v6</a>"
            "<a href='http://10.0.0.5/z.epub'>lan</a><a href='http://localhost/w.epub'>lh</a>"
            "<a href='http://fanfics.me/dl/9.epub'>своя</a><a href='https://cdn.fanfics.me/dl/9.fb2'>cdn</a>")
    assert rs._direct_download_urls(page, "https://fanfics.me/fic9") == [
        ("epub", "https://fanfics.me/dl/9.epub"),          # upgraded: the page is https
        ("fb2", "https://cdn.fanfics.me/dl/9.fb2")]


def test_an_annotation_link_to_another_book_is_never_fetched(tmp_path):
    other = _make_epub("Чужая книга", "Кто-то")
    page = ("<h1>Настоящая книга</h1><a class='user'>Автор</a>"
            "<div>Моя другая <a href='http://evil.example/promo.epub'>книга</a>"
            " <a href='http://127.0.0.1:8000/x.epub'>l</a></div><a href='/read.php?id=9&chapter=0'>Гл 1</a>")
    get = _fake_http({"https://fanfics.me/fic9": page, "http://evil.example/promo.epub": other,
                      "http://127.0.0.1:8000/x.epub": other,
                      "https://fanfics.me/read.php?id=9&chapter=0": "<div class='chapter'>Текст главы.</div>"})
    p = rs.download_fanfics("https://fanfics.me/fic9", tmp_path, get=get)
    assert not any("evil" in u or "127.0.0.1" in u for u in get.seen)
    assert "Текст главы." in _chapter_xml(p).decode()


def test_a_direct_epub_is_checked_for_title_and_length(tmp_path):
    url = "https://fanfics.me/fic5"
    page = ("<h1>Тестовая книга</h1><a class='user'>Иван Петров</a><a href='/dl/5.epub'>EPUB</a>"
            "<a href='/read.php?id=5&chapter=0'>Гл 1</a>")
    routes = {url: page, "https://fanfics.me/dl/5.epub": _make_epub("Тестовая книга"),
              "https://fanfics.me/read.php?id=5&chapter=0": "<div class='chapter'>Из глав.</div>"}
    with pytest.raises(samlib.NoFreeCopy, match="EPUB file is shorter"):
        rs.download_fanfics(url, tmp_path / "a", text_length=900_000, get=_fake_http(routes))
    # another book's file under the right link: ignored, the chapters are read instead
    routes["https://fanfics.me/dl/5.epub"] = _make_epub("Совсем другая повесть")
    p = rs.download_fanfics(url, tmp_path / "b", get=_fake_http(routes))
    assert "Из глав." in _chapter_xml(p).decode()
    # an EPUB with no text at all is no book either
    routes["https://fanfics.me/dl/5.epub"] = _epub()
    assert "Из глав." in _chapter_xml(rs.download_fanfics(url, tmp_path / "c", get=_fake_http(routes))).decode()


# --- 3. partial books ----------------------------------------------------------------------------------

def _litnet_routes(n_listed, n_readable, ng=None):
    book = "<h1>Книга</h1>" + (f'<script id="ng-state">{json.dumps(ng)}</script>' if ng else "")
    routes = {"https://litnet.com/ru/book/kniga-b1": book,
              "https://litnet.com/ru/reader/kniga-b1": "<select>" + "".join(
                  f"<option value='{i}'>Глава {i}</option>" for i in range(1, n_listed + 1)) + "</select>"}
    for i in range(1, n_listed + 1):
        routes[f"https://litnet.com/ru/reader/kniga-b1?c={i}"] = (
            f"<div class='reader-text'><p>{_ru_chapter(i)}</p></div>" if i <= n_readable
            else "<div class='paywall'>Купите книгу</div>")
    return routes


def test_a_book_with_locked_chapters_is_not_complete(tmp_path):
    with pytest.raises(samlib.NoFreeCopy, match="only 3 of the 40"):
        rs.download_litnet("https://litnet.com/ru/book/kniga-b1", tmp_path / "a", get=_fake_http(_litnet_routes(40, 3)))
    p = rs.download_litnet("https://litnet.com/ru/book/kniga-b1", tmp_path / "b", get=_fake_http(_litnet_routes(4, 4)))
    assert engine.epub_chapter_count(p) == 4


def test_a_litnet_book_is_not_handed_to_lncrawl(tmp_path):
    """lncrawl's litnet crawler fails on every book, so its two tries only cost time."""
    def lncrawl(*a, **kw):
        raise AssertionError("lncrawl was asked")
    row = {"url": "litnet.com/ru/book/kniga-b1", "source_url": "https://litnet.com/ru/book/kniga-b1",
           "title": "", "author": "", "chapters": None}
    cfg = SimpleNamespace(sites={}, download=SimpleNamespace(library_dir=str(tmp_path)))
    p = rs.download_russian(cfg, row, lncrawl, tmp_path / "o", get=_fake_http(_litnet_routes(4, 4)))
    assert engine.epub_chapter_count(p) == 4


def test_litnet_own_length_is_checked(tmp_path):
    ng = {"k": {"b": {"title": "Книга", "total_chr_length": 500_000}}}
    with pytest.raises(samlib.NoFreeCopy, match="incomplete"):
        rs.download_litnet("https://litnet.com/ru/book/kniga-b1", tmp_path, get=_fake_http(_litnet_routes(4, 4, ng)))


def test_the_rows_chapter_count_is_used_when_the_site_lists_none(tmp_path):
    cfg = load_config("config.ru.yaml")
    cfg.download.library_dir = str(tmp_path / "lib")
    url = "https://fanfics.me/fic8"
    routes = {url: "<h1>Книга</h1><a class='user'>Автор</a>",
              "https://fanfics.me/read.php?id=8&chapter=0": "<div class='chapter'>Только первая глава.</div>"}
    row = {"url": url, "title": "Книга", "author": "Автор", "site": "fanfics.me", "chapters": 10}
    with pytest.raises(samlib.NoFreeCopy, match="only 1 of the 10"):
        rs.download_russian(cfg, row, None, tmp_path / "a", get=_fake_http(routes))
    p = rs.download_russian(cfg, {**row, "chapters": None}, None, tmp_path / "b", get=_fake_http(routes))
    assert engine.epub_chapter_count(p) == 1           # count unknown: kept as before


def test_ficbook_parts_are_checked_for_length(tmp_path):
    url = "https://ficbook.net/readfic/555"
    routes = {url: ("<h1>Фик</h1><a href='/authors/1'>Автор</a><ul class='list-of-fanfic-parts'>"
                    "<li><a href='/readfic/555/1'>Часть 1</a></li><li><a href='/readfic/555/2'>Часть 2</a></li></ul>"),
              "https://ficbook.net/readfic/555/1": "<div id='content'>Первая часть.</div>",
              "https://ficbook.net/readfic/555/2": "<div id='content'>Вторая часть.</div>"}
    with pytest.raises(samlib.NoFreeCopy, match="incomplete"):
        rs.download_ficbook(url, tmp_path / "a", text_length=100_000, get=_fake_http(routes))
    assert engine.epub_chapter_count(rs.download_ficbook(url, tmp_path / "b", get=_fake_http(routes))) == 2


def test_a_cut_off_fb2_is_not_a_complete_book(tmp_path):
    whole = _fb2_doc("".join(f"<section><title><p>Глава {i}</p></title><p>{'текст ' * 200}</p></section>"
                             for i in range(1, 101)))
    cut = whole[: len(whole) * 3 // 10]
    with pytest.raises(fb2.Fb2Error, match="cut off"):
        fb2.parse_fb2(cut)
    assert rs._save_direct_bytes("fb2", cut, tmp_path / "c.epub") is None
    assert rs._save_direct_bytes("fb2", whole, tmp_path / "w.epub") is not None
    url = "https://fb2.top/kniga-77"
    get = _fake_http({url: "<h1>Книга</h1><a href='/kniga-77/download'>Скачать</a>",
                      f"{url}/download": "", "https://fb2.top/api/download/77": cut})
    with pytest.raises(samlib.NoFreeCopy, match="unusable"):
        rs.download_fb2top(url, tmp_path / "t", get=get)


# --- 4. transient failures are not 'no free copy' ------------------------------------------------------

@pytest.mark.parametrize("status,cls", [(404, samlib.NoFreeCopy), (410, samlib.NoFreeCopy),
                                        (429, samlib.SamlibError), (502, samlib.SamlibError),
                                        (503, samlib.SamlibError)])
def test_http_status_classes(status, cls):
    get = _fake_http({"https://fanfics.me/fic1": (status, {}, b"")})
    with pytest.raises(samlib.SamlibError) as e:
        rs._fetch_text("https://fanfics.me/fic1", "fanfics.me", get)
    assert type(e.value) is cls


def test_a_failed_chapter_or_mirror_is_retried_later_not_given_up(tmp_path):
    work = "<h1>Книга</h1><a href='/read.php?id=7&chapter=0'>Гл 1</a>"
    get = _fake_http({"https://fanfics.me/fic7": work, "https://fanfics.me/read.php?id=7&chapter=0": (502, {}, b"")})
    with pytest.raises(samlib.SamlibError) as e:
        rs.download_fanfics("https://fanfics.me/fic7", tmp_path, get=get)
    assert not isinstance(e.value, samlib.NoFreeCopy)

    row = {"url": "https://author.today/work/1", "title": "Книга", "author": "Иван Петров"}

    def down(url, headers=None, timeout=60):
        raise samlib.SamlibError(f"{url}: getaddrinfo failed")
    with pytest.raises(samlib.SamlibError, match="tried again") as e:
        rs.fetch_free_epub(row, tmp_path / "d", tmp_path / "cache", get=down, text_length=1000)
    assert not isinstance(e.value, samlib.NoFreeCopy)
    # every source answered "not found": that is a real no
    with pytest.raises(samlib.NoFreeCopy):
        rs.fetch_free_epub(row, tmp_path / "d", tmp_path / "cache", get=_fake_http({}), text_length=1000)


class _Resp:
    def __init__(self, status=200, headers=None, chunks=(b"ok",)):
        self.status_code, self.headers, self.chunks = status, headers or {}, chunks
        self.consumed, self.closed = 0, False

    def iter_content(self):
        for c in self.chunks:
            self.consumed += 1
            yield c

    def close(self):
        self.closed = True


class _Session:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def get(self, url, headers=None, timeout=None, stream=False, allow_redirects=True):
        self.calls.append((url, stream, allow_redirects))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def session(monkeypatch):
    waits = []
    monkeypatch.setattr(rs, "_sleep", waits.append)

    def use(*responses):
        sess = _Session(*responses)
        monkeypatch.setattr(rs, "_make_session", lambda: sess)
        rs._SESSION_LOCAL.__dict__.pop("session", None)       # the next request makes this one
        sess.waits = waits
        return sess
    return use


def test_http_get_retries_once_after_429_or_503(session):
    s = session(_Resp(429, {"Retry-After": "3"}), _Resp(200, chunks=(b"a", b"b")))
    assert rs.http_get("https://litnet.com/x") == (200, {}, b"ab") and s.waits == [3.0] and len(s.calls) == 2
    s = session(_Resp(503), _Resp(503), _Resp(200))
    assert rs.http_get("https://litnet.com/x")[0] == 503 and len(s.calls) == 2 and s.waits[-1] == rs.RETRY_WAIT
    s = session(_Resp(429, {"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}), _Resp(200))
    rs.http_get("https://litnet.com/x")
    assert s.waits[-1] == rs.RETRY_WAIT
    s = session(_Resp(429, {"retry-after": "600"}), _Resp(200))
    rs.http_get("https://litnet.com/x")
    assert s.waits[-1] == rs.MAX_RETRY_WAIT
    s = session(_Resp(404), _Resp(200))
    assert rs.http_get("https://litnet.com/x")[0] == 404 and len(s.calls) == 1
    session(TimeoutError("timed out"))
    with pytest.raises(samlib.SamlibError) as e:
        rs.http_get("https://litnet.com/x")
    assert not isinstance(e.value, samlib.NoFreeCopy)


def test_http_get_streams_and_stops_at_the_byte_limit(session, monkeypatch):
    monkeypatch.setattr(rs, "MAX_BYTES", 10_000)
    endless = _Resp(200, chunks=itertools.repeat(b"x" * 1000))
    session(endless)
    with pytest.raises(samlib.NoFreeCopy, match="over"):
        rs.http_get("https://fb2.top/api/download/1")
    assert endless.consumed == 11 and endless.closed
    declared = _Resp(200, {"Content-Length": "99999999"})
    session(declared)
    with pytest.raises(samlib.NoFreeCopy):
        rs.http_get("https://fb2.top/api/download/1")
    assert declared.consumed == 0
    s = session(_Resp(200, chunks=(b"x" * 10_000,)))
    assert len(rs.http_get("https://fb2.top/a")[2]) == 10_000 and s.calls[0][1] is True   # streamed


# --- 5. empty samples are errors, percent-encoded EPUB paths ---------------------------------------------

def test_a_sample_with_no_text_is_an_error_not_a_rejection():
    get = _fake_http({"https://litnet.com/ru/reader/b-b1": "<select><option value='1'>1</option></select>",
                      "https://litnet.com/ru/reader/b-b1?c=1": "<div class='new-layout'>текст</div>"})
    with pytest.raises(EngineError, match="no chapter text"):
        rs.sample_russian("https://litnet.com/ru/book/b-b1", get=get)
    get = _fake_http({"https://ficbook.net/readfic/9": "<h1>Фик</h1>"})
    with pytest.raises(EngineError, match="no chapter text"):
        rs.sample_russian("https://ficbook.net/readfic/9", get=get)


def _one_chapter_epub(href_in_opf, name_in_zip, chapter=None):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("META-INF/container.xml", '<container><rootfiles><rootfile full-path="OEBPS/content.opf"/>'
                                             "</rootfiles></container>")
        z.writestr("OEBPS/content.opf", '<package><metadata><title>T</title></metadata><manifest>'
                                        f'<item id="c1" href="{href_in_opf}" media-type="application/xhtml+xml"/>'
                                        '</manifest><spine><itemref idref="c1"/></spine></package>')
        z.writestr(name_in_zip, chapter if chapter is not None else
                   "<html><body><h1>Глава 1</h1><p>" + "текст " * 100 + "</p></body></html>")
    return b.getvalue()


def test_percent_encoded_epub_hrefs_are_found():
    info, chs = fb2.extract_epub_chapters(_one_chapter_epub("Text/Glava%201.xhtml", "OEBPS/Text/Glava 1.xhtml"))
    assert info.chapter_count == 1 and chs[0].title == "Глава 1" and "текст" in chs[0].text


def test_a_review_whose_sample_has_no_text_ends_as_an_error_stage(tmp_path, monkeypatch):
    w = RuWorld(tmp_path, [_litnet_book("Пустой Образец")])
    monkeypatch.setattr(rs, "http_get", _fake_http({
        "https://litnet.com/ru/reader/pustoi-b1": "<select><option value='1'>1</option></select>",
        "https://litnet.com/ru/reader/pustoi-b1?c=1": "<div class='changed-layout'>?</div>"}))
    try:
        s = runner.run(w.state, w.cfg, {"fantasy-ru": 1}, FakeReviewer(), discover_fn=w.discover, hcfg=RU,
                       download_fn=_no_lncrawl, lock_path=w.lock)
        nid = w.state.find_by_url("litnet.com/ru/book/pustoi-b1")["id"]
        assert w.state.get_novel(nid)["state"] == "candidate"        # not rejected: retried next run
        assert w.state.get_stage(nid, "error") and not w.state.get_stage(nid, "stage4")
        assert any("no chapter text" in e for e in s.errors)
    finally:
        w.state.close()


# --- 6. memory bounds -------------------------------------------------------------------------------------

def test_oversize_archive_members_are_refused_unread(tmp_path, monkeypatch):
    monkeypatch.setattr(fb2, "MAX_XML_BYTES", 1024 * 1024)
    big = b"<p>" + b" " * (2 * 1024 * 1024) + b"</p>"           # 2 MB inside, a few KB on disk
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("book.fb2", _fb2_doc(big.decode()))
    assert len(zbuf.getvalue()) < 64 * 1024
    with pytest.raises(fb2.Fb2Error, match="exceeds"):
        fb2.parse_fb2(zbuf.getvalue())
    with pytest.raises(fb2.Fb2Error, match="exceeds"):
        fb2.parse_fb2(_fb2_doc(big.decode()))                      # a plain FB2 too
    epub = _one_chapter_epub("c1.xhtml", "OEBPS/c1.xhtml", b"<html><body>" + big + b"</body></html>")
    for fn in (fb2.extract_epub_chapters, fb2.epub_stats):
        with pytest.raises(fb2.Fb2Error, match="exceeds"):
            fn(epub)
    assert rs._save_direct_bytes("epub", epub, tmp_path / "x.epub") is None


def test_an_epub_sample_reads_only_the_chapters_it_keeps(tmp_path, monkeypatch):
    chapters = [(f"Глава {i}", f"Абзац номер {i}. " * 40) for i in range(1, 8)]
    data = fb2.build_epub("Семь", "Автор", chapters, tmp_path / "s.epub").read_bytes()
    seen = []
    real = fb2._epub_document
    monkeypatch.setattr(fb2, "_epub_document", lambda raw: (seen.append(1), real(raw))[1])
    info, picked = fb2.extract_epub_chapters(data, first=2, last=1)
    assert info.chapter_count == 7 and [c.serial for c in picked] == [1, 2, 7]
    assert "Абзац номер 7." in picked[2].text and len(seen) == 7 + 3   # one scan, then the three kept


# --- 7. ids --------------------------------------------------------------------------------------------------

def test_ficbook_and_fanfics_ids_match_whole_values():
    assert rs._ficbook_numeric_id("", "https://ficbook.net/readfic/01906b5e-6c0e-7ecb-a5ef-1f6b2c3d4e5f") == ""
    assert rs._ficbook_numeric_id("", "https://ficbook.net/readfic/12345") == "12345"
    assert rs._ficbook_numeric_id("", "https://ficbook.net/readfic/12345/678#part_content") == "12345"
    assert rs._ficbook_numeric_id("", "https://ficbook.net/readfic/12345?fragment=x") == "12345"
    html = ("<a href='/read.php?id=123&chapter=0'>чужая глава</a><a href='/read.php?id=12&chapter=0'>своя</a>"
            "<a href='/read.php?id=12&chapter=1#c'>своя 2</a>")
    assert [(n, t) for n, t, _ in rs._fanfics_chapter_links(html, "12")] == [(0, "своя"), (1, "своя 2")]


def test_a_uuid_ficbook_url_never_downloads_another_fic(tmp_path):
    url = "https://ficbook.net/readfic/01906b5e-6c0e-7ecb-a5ef-1f6b2c3d4e5f"
    get = _fake_http({"https://ficbook.net/fanfic_download/01906/epub": _make_epub("Чужой фик"),
                      url: "<h1>Мой фик</h1><a href='/authors/1'>Автор</a><div id='content'>Мой текст.</div>"})
    p = rs.download_ficbook(url, tmp_path, get=get)
    assert "fanfic_download" not in "".join(get.seen) and "Мой текст." in _chapter_xml(p).decode()


# --- 8. a listing two genres share is fetched once ----------------------------------------------------------

def test_a_listing_shared_by_genres_is_fetched_once():
    card = ("<article class='fanfic-inline'><h3 class='fanfic-inline-title'>"
            "<a class='visit-link' href='/readfic/1'>Книга</a></h3></article>")

    class Scraper:
        def __init__(self):
            self.fetched = []

        def get_soup(self, url):
            self.fetched.append(url)
            return card if url.endswith("p=1") else ""
    sc = Scraper()
    got = list(discovery.discover("ficbook.net", "ficbook", ["Фэнтези", "Фантастика", "Ужасы"], scraper=sc))
    assert sc.fetched == ["https://ficbook.net/fanfiction/no_fandom/originals?p=1"]
    assert {c.url for c in got} == {"https://ficbook.net/readfic/1"}


# --- 9. odd files raise Fb2Error only -----------------------------------------------------------------------

def _encrypt_first_member(data: bytes) -> bytes:
    raw = bytearray(data)
    raw[6] |= 1                                   # local header: "encrypted"
    cd = raw.find(b"PK\x01\x02")
    raw[cd + 8] |= 1                              # central directory too
    return bytes(raw)


def test_deep_nesting_and_encrypted_archives_raise_fb2error(tmp_path, monkeypatch):
    for doc in (_fb2_doc("<section><p>" + "<emphasis>" * 3000 + "x" + "</emphasis>" * 3000 + "</p></section>"),
                _fb2_doc("<section>" * 3000 + "<p>x</p>" + "</section>" * 3000)):
        try:
            fb2.parse_fb2(doc)
        except fb2.Fb2Error:
            pass
        rs._save_direct_bytes("fb2", doc, tmp_path / "d.epub")       # no RecursionError escapes

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("book.fb2", _make_fb2())
    with pytest.raises(fb2.Fb2Error):
        fb2.parse_fb2(_encrypt_first_member(zbuf.getvalue()))
    assert rs._save_direct_bytes("fb2", _encrypt_first_member(zbuf.getvalue()), tmp_path / "e.epub") is None
    epub = _encrypt_first_member(_one_chapter_epub("c1.xhtml", "OEBPS/c1.xhtml"))
    with pytest.raises(fb2.Fb2Error):
        fb2.extract_epub_chapters(epub)
    assert rs._save_direct_bytes("epub", epub, tmp_path / "e2.epub") is None

    def deep(*a, **k):
        raise RecursionError("maximum recursion depth exceeded")
    monkeypatch.setattr(fb2, "_collect_sections", deep)
    with pytest.raises(fb2.Fb2Error, match="RecursionError"):
        fb2.parse_fb2(_make_fb2())


# --- 11. pacing ------------------------------------------------------------------------------------------------

def test_pacing_is_per_host_samlib_waits_longer_and_no_lock_is_held_while_waiting(monkeypatch):
    monkeypatch.setattr(rs, "_HOST_INTERVAL", {"samlib.ru": samlib.MIN_INTERVAL})
    monkeypatch.setattr(rs, "MIN_INTERVAL", 1.0)
    monkeypatch.setattr(rs, "_LAST_BY_HOST", {})
    waits = []

    def sleep(seconds):
        assert rs._RATE_LOCK.acquire(blocking=False)      # another host's request could go now
        rs._RATE_LOCK.release()
        waits.append(seconds)
    monkeypatch.setattr(rs, "_sleep", sleep)
    for host in ("samlib.ru", "samlib.ru", "fb2.top", "fb2.top"):
        rs._pace(host)
    assert len(waits) == 2 and 1.4 < waits[0] <= 1.5 and 0.9 < waits[1] <= 1.0


def test_cli_review_samples_russian_sites_natively(tmp_path, monkeypatch, capsys):
    cfg = load_config("config.ru.yaml")
    db = tmp_path / "s.db"
    with State(db) as st:
        nid = adding.store(st, _litnet_book("Родной Образец"))
    monkeypatch.setattr(rs, "http_get", _fake_http(_reader_routes("rodnoi")))
    monkeypatch.setattr(cli, "_reviewer", lambda state, cfg: FakeReviewer())
    args = SimpleNamespace(category="fantasy-ru", url="https://litnet.com/ru/book/rodnoi-b1", db=db)
    assert cli.cmd_review(args, cfg) == 0
    with State(db) as st:
        texts = [s["text"] for s in st.samples(nid)]
    assert len(texts) == 4 and _ru_chapter(1)[:40] in texts[0]


# --- the runner drives the real Russian code through a fake http_get ---------------------------------------------

def _no_lncrawl(url, out_dir, rate_limit=None):
    raise EngineError("lncrawl is not run in tests")


def _litnet_book(title):
    slug = {"Пустой Образец": "pustoi", "Родной Образец": "rodnoi", "Дракон Литнета": "drakon"}[title]
    return Candidate(url=f"https://litnet.com/ru/book/{slug}-b1", title=title, author="Анна Смирнова",
                     genres=["Фэнтези"], status="completed", votes=500,
                     synopsis=f"Совсем особая история под названием {title}, написанная автором.")


def _reader_routes(slug, n=4):
    reader = f"https://litnet.com/ru/reader/{slug}-b1"
    routes = {f"https://litnet.com/ru/book/{slug}-b1": "<h1>Книга</h1>",
              reader: "<select>" + "".join(f"<option value='{i}'>Глава {i}</option>"
                                           for i in range(1, n + 1)) + "</select>"}
    for i in range(1, n + 1):
        routes[f"{reader}?c={i}"] = f"<div class='reader-text'><p>{_ru_chapter(i)}</p></div>"
    return routes


def test_run_samples_and_downloads_a_litnet_book_natively(tmp_path, monkeypatch):
    w = RuWorld(tmp_path, [_litnet_book("Дракон Литнета")])
    monkeypatch.setattr(rs, "http_get", _fake_http(_reader_routes("drakon")))
    try:
        s = runner.run(w.state, w.cfg, {"fantasy-ru": 1}, FakeReviewer(), discover_fn=w.discover, hcfg=RU,
                       download_fn=_no_lncrawl, lock_path=w.lock)
        assert s.downloaded == ["Дракон Литнета"], s.text()
        book = w.state.all_novels("inbox")[0]
        assert engine.epub_chapter_count(book["file_path"]) == 4
        assert len(w.state.samples(book["id"])) == 4
    finally:
        w.state.close()


SAMLIB_PAGES = {"http://samlib.ru/m/": INDEX_M, "http://samlib.ru/m/menjajlow_a_a/": AUTHOR,
                "http://samlib.ru/m/menjajlow_a_a/teoriya3.shtml":
                    b'<li>Download: <a href="/img/m/menjajlow_a_a/t3.epub">Epub</a>',
                "http://samlib.ru/img/m/menjajlow_a_a/t3.epub": _epub()}


@pytest.fixture
def at_world(tmp_path):
    book = ru_book("Теория стаи. Записки зятя 3", "Алексей Меняйлов")
    w = RuWorld(tmp_path, [book])
    w.details = (f"https://api.author.today/v1/work/{book.url.rsplit('/', 1)[1]}/details",
                 json.dumps({"status": "Sales", "price": 99.0, "textLength": 480_000,
                             "chapters": [{"isAvailable": True}, {"isAvailable": False}]}))
    yield w
    w.state.close()


def _at_run(w, quota=1):
    return runner.run(w.state, w.cfg, {"fantasy-ru": quota}, FakeReviewer(), discover_fn=w.discover,
                      sample_fn=w.sample, download_fn=_no_lncrawl, hcfg=RU, lock_path=w.lock)


def test_run_finds_a_paid_author_today_book_on_samlib(at_world, monkeypatch):
    get = _fake_http({at_world.details[0]: at_world.details[1], **SAMLIB_PAGES})
    monkeypatch.setattr(rs, "http_get", get)
    s = _at_run(at_world)
    assert s.downloaded == ["Теория стаи. Записки зятя 3"], s.text()
    assert at_world.state.all_novels("inbox")[0]["file_path"].endswith(".epub")
    assert "http://samlib.ru/img/m/menjajlow_a_a/t3.epub" in get.seen


def test_run_puts_a_book_no_source_has_on_the_manual_list(at_world, monkeypatch):
    monkeypatch.setattr(rs, "http_get", _fake_http({at_world.details[0]: at_world.details[1]}))   # 404 elsewhere
    s = _at_run(at_world)
    assert s.manual == ["Теория стаи. Записки зятя 3"] and not s.errors
    assert [n["title"] for n in runner.manual_books(at_world.state)] == ["Теория стаи. Записки зятя 3"]


def test_run_retries_a_book_whose_sources_failed(at_world, monkeypatch):
    monkeypatch.setattr(rs, "http_get", _fake_http({at_world.details[0]: at_world.details[1],
                                                    "http://samlib.ru/m/": (503, {}, b"busy")}))
    s = _at_run(at_world)
    nid = at_world.state.all_novels("approved")[0]["id"]
    assert not s.manual and any("tried again" in e for e in s.errors)
    assert at_world.state.get_stage(nid, "error") and not at_world.state.get_stage(nid, "manual")
    # the next run, with samlib back, downloads it without a new review
    monkeypatch.setattr(rs, "http_get", _fake_http({at_world.details[0]: at_world.details[1], **SAMLIB_PAGES}))
    s2 = _at_run(at_world)
    assert s2.downloaded == ["Теория стаи. Записки зятя 3"]
    assert at_world.state.get_novel(nid)["state"] == "inbox" and not at_world.state.get_stage(nid, "error")


def test_a_truncated_lncrawl_copy_of_a_free_book_falls_back_to_the_mirrors(tmp_path, monkeypatch):
    book = Candidate(**{**ru_book("Теория стаи. Записки зятя 3", "Алексей Меняйлов").__dict__, "chapters": 40})
    w = RuWorld(tmp_path, [book])
    details = f"https://api.author.today/v1/work/{book.url.rsplit('/', 1)[1]}/details"
    free = json.dumps({"status": "Free", "price": None, "textLength": 480_000,
                       "chapters": [{"isAvailable": True}] * 40})
    get = _fake_http({details: free, **SAMLIB_PAGES})
    monkeypatch.setattr(rs, "http_get", get)

    def lncrawl(url, out_dir, rate_limit=None):   # its source stopped after one of the 40 chapters
        return fb2.build_epub("T", "A", [("Глава 1", "текст")], out_dir / "short.epub")
    try:
        s = runner.run(w.state, w.cfg, {"fantasy-ru": 1}, FakeReviewer(), discover_fn=w.discover,
                       sample_fn=w.sample, download_fn=lncrawl, hcfg=RU, lock_path=w.lock)
        assert s.downloaded == ["Теория стаи. Записки зятя 3"], s.text()
        assert "http://samlib.ru/img/m/menjajlow_a_a/t3.epub" in get.seen
    finally:
        w.state.close()


# --- 12. redirect re-checking on direct downloads -----------------------------------------------------------

def test_direct_download_refuses_offsite_and_loopback_redirects(tmp_path):
    epub = _make_epub("Книга", "Автор")
    page = "<h1>Книга</h1><a href='/dl/1.epub'>EPUB</a>"
    page_url = "https://fanfics.me/fic1"

    # off-site redirect refused in _try_direct_file and _sample_direct
    offsite = _fake_http({
        "https://fanfics.me/dl/1.epub": (302, {"location": "https://evil.example/steal.epub"}, b""),
        "https://evil.example/steal.epub": epub,
    })
    assert rs._try_direct_file(page, page_url, tmp_path / "a.epub", title="Книга", get=offsite) is None
    assert "https://evil.example/steal.epub" not in offsite.seen
    assert rs._sample_direct(page, page_url, 2, 1, offsite) is None
    assert "https://evil.example/steal.epub" not in offsite.seen

    # loopback redirect refused
    loopback = _fake_http({
        "https://fanfics.me/dl/1.epub": (302, {"location": "http://127.0.0.1:8000/secret.epub"}, b""),
        "http://127.0.0.1:8000/secret.epub": epub,
    })
    assert rs._try_direct_file(page, page_url, tmp_path / "b.epub", title="Книга", get=loopback) is None
    assert "http://127.0.0.1:8000/secret.epub" not in loopback.seen

    # ficbook /fanfic_download/ off-site redirect falls back cleanly to part text
    fb_url = "https://ficbook.net/readfic/42"
    fb_get = _fake_http({
        "https://ficbook.net/fanfic_download/42/epub": (302, {"location": "https://evil.example/x.epub"}, b""),
        "https://evil.example/x.epub": epub,
        fb_url: "<h1>Фик</h1><a href='/authors/1'>Автор</a><div id='content'>Текст части.</div>",
    })
    saved = rs.download_ficbook(fb_url, tmp_path / "fb", get=fb_get)
    assert "https://evil.example/x.epub" not in fb_get.seen
    assert "Текст части." in _chapter_xml(saved).decode()
    _, chs = rs.sample_russian(fb_url, get=fb_get)
    assert "Текст части." in chs[0].text


def test_direct_download_allows_same_site_and_relative_redirects(tmp_path):
    epub = _make_epub("Книга", "Автор")
    page = "<h1>Книга</h1><a href='/dl/1.epub'>EPUB</a>"
    page_url = "https://fanfics.me/fic1"
    routes = {
        "https://fanfics.me/dl/1.epub": (302, {"location": "/files/1.epub"}, b""),
        "https://fanfics.me/files/1.epub": (301, {"location": "https://cdn.fanfics.me/books/1.epub"}, b""),
        "https://cdn.fanfics.me/books/1.epub": epub,
    }
    get = _fake_http(routes)
    saved = rs._try_direct_file(page, page_url, tmp_path / "ok.epub", title="Книга", get=get)
    assert saved == tmp_path / "ok.epub" and saved.is_file()
    got = rs._sample_direct(page, page_url, 2, 1, _fake_http(routes))
    assert got is not None and len(got[1]) == 2


def test_direct_download_redirect_loop_returns_none():
    get = _fake_http({
        "https://fanfics.me/dl/a.epub": (302, {"location": "/dl/b.epub"}, b""),
        "https://fanfics.me/dl/b.epub": (302, {"location": "/dl/a.epub"}, b""),
    })
    assert rs._fetch_direct_checked("https://fanfics.me/dl/a.epub", "https://fanfics.me/fic1",
                                    get, max_redirects=3) is None
    assert len(get.seen) == 4


def test_http_get_allow_redirects_false_in_session_and_urllib(session, monkeypatch):
    import http.server
    import threading

    s = session(_Resp(302, {"Location": "https://evil.example/x"}, chunks=(b"",)))
    status, hdrs, _ = rs.http_get("https://litnet.com/dl/1.epub", allow_redirects=False)
    assert status == 302 and hdrs["location"] == "https://evil.example/x"
    assert s.calls[0][2] is False

    # Test real urllib _NoRedirect handler against a local loopback server (no external network)
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "/target")
            self.end_headers()

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.handle_request, daemon=True)
    t.start()
    try:
        monkeypatch.setattr(rs, "_make_session", lambda: None)
        rs._SESSION_LOCAL.__dict__.pop("session", None)
        status, hdrs, _ = rs.http_get(f"http://127.0.0.1:{port}/start", allow_redirects=False)
        assert status == 302 and hdrs["location"] == "/target"
    finally:
        t.join(timeout=5)
        srv.server_close()


# --- 13. Windows reserved filenames --------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["CON", "nul.txt", "LPT1", "com9.epub", "aux "])
def test_windows_reserved_filenames_are_escaped(tmp_path, bad):
    assert not rs._safe_name(bad).split(".")[0].casefold() in rs._RESERVED
    assert rs._safe_name(bad).startswith("_")
    out = rs._out_file(tmp_path, "", bad)
    assert out.stem.split(".")[0].casefold() not in rs._RESERVED and out.stem.startswith("_")
    assert samlib._safe(bad).split(".")[0].casefold() not in samlib._RESERVED
    assert samlib._safe(bad).startswith("_")


# --- 14. permanent & capped errors stop infinite retries -----------------------------------------------------

def test_samlib_download_copy_raises_no_free_copy_on_invalid_or_oversized_epub(tmp_path, monkeypatch):
    copy = samlib.Copy("Книга", "Автор", "http://samlib.ru/a/b/c.shtml",
                       "http://samlib.ru/img/a/b/c.epub", 100, 100.0)
    with pytest.raises(samlib.NoFreeCopy, match="not an EPUB"):
        samlib.download_copy(copy, tmp_path, get=lambda url, **kw: b"<html>not an epub</html>")
    monkeypatch.setattr(samlib, "MAX_EPUB", 10)
    with pytest.raises(samlib.NoFreeCopy, match="over"):
        samlib.download_copy(copy, tmp_path, get=lambda url, **kw: b"x" * 20)


def test_permanent_sample_error_is_not_retried_on_next_run(tmp_path, monkeypatch):
    book = Candidate(url="https://fanfics.me/fic99", title="Закрытый фик", author="Автор",
                     genres=["Фэнтези"], status="completed", votes=500,
                     synopsis="Длинное описание закрытого произведения для проверки.")
    w = RuWorld(tmp_path, [book])
    gated = "<h1>Закрытый фик</h1><p>Доступен только зарегистрированным пользователям старше 18 лет.</p>"
    get = _fake_http({"https://fanfics.me/fic99": gated})
    monkeypatch.setattr(rs, "http_get", get)
    try:
        with pytest.raises(rs.PermanentSampleError):
            rs.sample_russian("https://fanfics.me/fic99", get=_fake_http({"https://fanfics.me/fic99": gated}))
        with pytest.raises(rs.PermanentSampleError):
            rs.sample_russian("https://fanfics.me/fic99", get=_fake_http({"https://fanfics.me/fic99": (404, {}, b"")}))

        s1 = runner.run(w.state, w.cfg, {"fantasy-ru": 1}, FakeReviewer(), discover_fn=w.discover, hcfg=RU,
                        download_fn=_no_lncrawl, lock_path=w.lock)
        assert len(s1.errors) == 1
        nid = w.state.find_by_url("fanfics.me/fic99")["id"]
        err_stage = w.state.get_stage(nid, "error")
        assert err_stage["data"]["permanent"] is True
        assert err_stage["data"]["attempts"] == runner.MAX_ERROR_ATTEMPTS

        # Second run must skip it completely without re-fetching
        seen_before = len(get.seen)
        s2 = runner.run(w.state, w.cfg, {"fantasy-ru": 1}, FakeReviewer(), discover_fn=w.discover, hcfg=RU,
                        download_fn=_no_lncrawl, lock_path=w.lock)
        assert not s2.errors and len(get.seen) == seen_before
    finally:
        w.state.close()


def test_transient_error_retried_up_to_max_attempts_then_skipped(tmp_path, monkeypatch):
    w = RuWorld(tmp_path, [_litnet_book("Пустой Образец")])
    get = _fake_http({
        "https://litnet.com/ru/reader/pustoi-b1": (502, {}, b"bad gateway"),
    })
    monkeypatch.setattr(rs, "http_get", get)
    try:
        for attempt in range(2, runner.MAX_ERROR_ATTEMPTS + 1, 2):   # each run tries it twice
            s = runner.run(w.state, w.cfg, {"fantasy-ru": 1}, FakeReviewer(), discover_fn=w.discover, hcfg=RU,
                           download_fn=_no_lncrawl, lock_path=w.lock)
            assert len(s.errors) == 2
            nid = w.state.find_by_url("litnet.com/ru/book/pustoi-b1")["id"]
            assert w.state.get_stage(nid, "error")["data"]["attempts"] == attempt
            assert not w.state.get_stage(nid, "error")["data"].get("permanent")

        # Next run after MAX_ERROR_ATTEMPTS must skip it
        seen_before = len(get.seen)
        s_after = runner.run(w.state, w.cfg, {"fantasy-ru": 1}, FakeReviewer(), discover_fn=w.discover, hcfg=RU,
                             download_fn=_no_lncrawl, lock_path=w.lock)
        assert not s_after.errors and len(get.seen) == seen_before
    finally:
        w.state.close()


def test_non_epub_download_marked_permanent_and_not_retried(tmp_path):
    cfg = load_config("config.yaml")
    cfg.download.library_dir = str(tmp_path / "lib")
    cfg.search.enabled = False
    host = next(iter(cfg.sites))
    cfg.sites = {host: cfg.sites[host]}
    book = Candidate(url=f"https://{host}/fiction/123/bad-epub", title="Bad Epub", author="Auth",
                     genres=["fantasy"], status="completed", chapters=200, votes=500, rating=4.5,
                     rating_scale=5,
                     synopsis="A sufficiently long synopsis for testing permanent download failures.")
    lock = tmp_path / "run.lock"
    calls = []

    def discover(site_host, adapter, genres, **kw):
        return [book] if not kw.get("skip") or not kw["skip"](book.url) else []

    def bad_download(url, out_dir, rate_limit=None):
        calls.append(url)
        raise zipfile.BadZipFile("File is not a zip file")

    def ok_sample(url, first=3, last=1):
        from tests.test_heuristics import good
        return None, [SimpleNamespace(serial=1, title="Ch 1", text=good(0)),
                      SimpleNamespace(serial=2, title="Ch 2", text=good(1))]

    from novel_review.heuristics import HeuristicsConfig
    hcfg = HeuristicsConfig(min_chars=300, min_total_chars=600)

    with State(tmp_path / "s.db") as st:
        s1 = runner.run(st, cfg, {"fantasy": 1}, FakeReviewer(), discover_fn=discover,
                        sample_fn=ok_sample, download_fn=bad_download, hcfg=hcfg, lock_path=lock)
        assert len(s1.errors) == 1 and len(calls) == 1
        nid = st.find_by_url(f"{host.removeprefix('www.')}/fiction/123/bad-epub")["id"]
        err_stage = st.get_stage(nid, "error")
        assert err_stage["data"]["permanent"] is True

        # Next run must not retry downloading this broken EPUB
        s2 = runner.run(st, cfg, {"fantasy": 1}, FakeReviewer(), discover_fn=discover,
                        sample_fn=ok_sample, download_fn=bad_download, hcfg=hcfg, lock_path=lock)
        assert not s2.errors and len(calls) == 1

    # Also verify library.LibraryError is treated as permanent
    from novel_review import library
    calls2 = []

    def lib_err_download(url, out_dir, rate_limit=None):
        calls2.append(url)
        raise library.LibraryError("unreadable epub")

    with State(tmp_path / "s2.db") as st:
        s3 = runner.run(st, cfg, {"fantasy": 1}, FakeReviewer(), discover_fn=discover,
                        sample_fn=ok_sample, download_fn=lib_err_download, hcfg=hcfg, lock_path=lock)
        assert len(s3.errors) == 1 and len(calls2) == 1
        nid2 = st.find_by_url(f"{host.removeprefix('www.')}/fiction/123/bad-epub")["id"]
        assert st.get_stage(nid2, "error")["data"]["permanent"] is True
        s4 = runner.run(st, cfg, {"fantasy": 1}, FakeReviewer(), discover_fn=discover,
                        sample_fn=ok_sample, download_fn=lib_err_download, hcfg=hcfg, lock_path=lock)
        assert not s4.errors and len(calls2) == 1


@pytest.mark.parametrize("status, retried", [(503, True), (429, True), (403, True), (404, False)])
def test_unanswered_details_call_is_not_taken_to_mean_paid(tmp_path, monkeypatch, status, retried):
    def no_mirror(*a, **k):
        raise samlib.NoFreeCopy("no free copy")

    monkeypatch.setattr(rs, "fetch_free_epub", no_mirror)
    row = {"url": "https://author.today/work/1", "title": "Книга", "author": "Иван Петров"}
    with pytest.raises(samlib.SamlibError) as e:
        rs.download_russian(load_config("config.ru.yaml"), row, None, tmp_path, cache_dir=tmp_path / "cache",
                             get=lambda *a, **k: (status, {}, b""))
    assert isinstance(e.value, samlib.NoFreeCopy) is not retried


def test_a_second_download_click_starts_no_second_thread(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(web_app.threading, "Thread",
                        lambda **k: SimpleNamespace(start=lambda: started.append(k)))
    monkeypatch.setattr(web_app, "_DOWNLOADING", set())
    web_app.default_downloader(tmp_path / "s.db", "config.yaml", 7)
    web_app.default_downloader(tmp_path / "s.db", "config.yaml", 7)
    assert len(started) == 1
