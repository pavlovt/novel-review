"""flibusta.site: its listing and book pages, and the download and sample of a book's file."""
import pytest

from novel_review import discovery, fb2, russian_sources, samlib
from novel_review.config import load_config
from novel_review.discovery import flibusta
from novel_review.engine import EngineError
from tests.test_russian_sources import _fake_http, _make_epub, _make_fb2

BASE = "https://flibusta.site"
BAR = '<div id="content-top"><a href="/a/all">[Все]</a><a href="/b/1">не книга списка</a></div>'
GENRE = f"""<html><body><div id="main">{BAR}<h1 class="title">Фэнтези</h1>
<form action="/g/sf_fantasy">Сортировать: <input name="order" type="radio" value="t" checked>
<ol><h4>29.12.2026</h4>
<h5><a href="/a/343485">Николетта Фэй</a></h5><a href="/b/901586">Ненужная жена дракона</a><br>
<h4>28.12.2026</h4>
<h5><a href="/a/269468">Рина Зеленая</a></h5><a href="/b/901520">Свой выбор 4</a><br>
<a href="/b/901519">Свой выбор 3</a><br>
<h5><a href="/a/1">Первый Автор</a>, <a href="/a/2">Второй Автор</a></h5><a href="/b/901500">Вдвоём</a><br>
<a href="/b/901520">Свой выбор 4</a><br>
</ol></form></div><div id="sidebar"><a href="/b/7">сбоку</a></div></body></html>"""
POPULAR = f"""<div id="main">{BAR}<h1 class="title">Популярные книги</h1>
<ul><li><a href="/a/94">Алексей Пехов</a> - <a href="/b/189271">Страж</a></li>
<li><a href="/a/95">Ольга Голотвина</a> - <a href="/b/532629">Заложники адмирала</a></li></ul></div>"""
OVERLOADED = '<div id="main"><h1 class="title">Фэнтези</h1> Сервер перегружен, подождите пожалуйста </div>'


def book_page(files: str = '<a href="/b/901545/fb2">(fb2)</a> - <a href="/b/901545/epub">(epub)</a>') -> str:
    return f"""<div id="main">{BAR}<h1 class="title">Охота на крыс (fb2)</h1>
<script type="text/javascript">var bookId = 901545</script>
<a href="/a/220691">Алексей Федотов</a> (перевод: <a href="/a/5">Пётр Переводчик</a>)
<div class="g-sf_heroic"><p class="genre"><a class="genre" href="/g/4" name="sf_heroic">Героическая фантастика</a>,
<a class="genre" href="/g/11" name="sf_fantasy">Фэнтези</a></p>
<a href="/s/64831"><span class="h8">Отмеченный Туманом</span></a> - 4<br>
<span style="size">1832K, 294 с.</span> <a href="/b/901545/read">(читать)</a> скачать: {files}</div>
<h2>Аннотация</h2>
<p>Туман ушел, а проблемы остались.</p>
<p>Город будет очищен.</p>
<br><hr><div id="newann"><p>не аннотация</p></div></div>"""


def test_listing_url_knows_the_genres_and_the_site_counts_pages_from_zero():
    assert flibusta.listing_url(BASE, "Фэнтези", 1) == f"{BASE}/g/sf_fantasy/Time"
    assert flibusta.listing_url(BASE, "попаданцы", 3) == f"{BASE}/g/popadancy/Time?page=2"
    assert flibusta.listing_url(BASE, "sf_space", 2) == f"{BASE}/g/sf_space/Time?page=1"   # a code of the site as it is
    assert flibusta.listing_url(BASE, "most-popular", 1) == f"{BASE}/stat/b"


def test_listing_gives_each_book_once_with_the_authors_above_it():
    items = flibusta.parse_listing(GENRE, BASE)
    assert [(i.url, i.title, i.author) for i in items] == [
        (f"{BASE}/b/901586", "Ненужная жена дракона", "Николетта Фэй"),
        (f"{BASE}/b/901520", "Свой выбор 4", "Рина Зеленая"),
        (f"{BASE}/b/901519", "Свой выбор 3", "Рина Зеленая"),
        (f"{BASE}/b/901500", "Вдвоём", "Первый Автор, Второй Автор"),
    ]
    assert [(i.title, i.author) for i in flibusta.parse_listing(POPULAR, BASE)] == [
        ("Страж", "Алексей Пехов"), ("Заложники адмирала", "Ольга Голотвина")]
    assert flibusta.parse_listing('<div id="main"><h1>Пусто</h1></div>', BASE) == []


def test_an_overloaded_answer_is_a_failed_list_not_an_empty_one():
    with pytest.raises(flibusta.Overloaded):
        flibusta.parse_listing(OVERLOADED, BASE)

    class Scraper:
        def get_soup(self, url):
            return OVERLOADED

    memo = discovery.Memo()
    assert list(discovery.discover("flibusta.site", "flibusta", ["Фэнтези"], scraper=Scraper(), memo=memo)) == []
    assert len(memo.failures) == 1 and "overloaded" in memo.failures[0]


def test_book_page_gives_title_author_genres_series_and_annotation():
    c = flibusta.parse_novel(book_page(), f"{BASE}/b/901545")
    assert (c.title, c.author) == ("Охота на крыс", "Алексей Федотов")   # the translator is not an author
    assert c.genres == ["Героическая фантастика", "Фэнтези"] and c.tags == ["Отмеченный Туманом"]
    assert c.synopsis == "Туман ушел, а проблемы остались.\nГород будет очищен."
    assert c.chapters is None and c.site == "flibusta.site"
    assert flibusta.has_file(book_page()) and not flibusta.has_file(book_page('<a href="/b/901545/download">(pdf)</a>'))
    assert flibusta.book_id(f"{BASE}/b/901545/read") == "901545" and flibusta.book_id(f"{BASE}/a/5") == ""


def test_discover_reads_the_book_pages_of_a_genre_and_skips_a_genre_the_site_lacks():
    asked = []

    class Scraper:
        def get_soup(self, url):
            asked.append(url)
            return GENRE if "/g/" in url else book_page()

    got = list(discovery.discover("flibusta.site", "flibusta", ["Уся", "Фэнтези"], limit=2, scraper=Scraper()))
    assert [c.title for c in got] == ["Охота на крыс"] * 2
    assert asked == [f"{BASE}/g/sf_fantasy/Time", f"{BASE}/b/901586", f"{BASE}/b/901520"]


def test_the_site_is_a_russian_source_in_the_shipped_config():
    cfg = load_config("config.ru.yaml")
    assert cfg.sites["flibusta.site"].adapter == "flibusta"
    assert "flibusta.site" in russian_sources.RU_HOSTS and "flibusta" not in russian_sources.FALLBACK_ORDER
    genres = {g.casefold() for c in cfg.categories.values() for g in c.genres}
    assert genres & set(flibusta._BY_CASE)


def test_download_converts_the_fb2_and_follows_the_redirect_to_the_file_host(tmp_path):
    url = f"{BASE}/b/901545"
    static = "https://static.flibusta.site/b.fb2/kniga.901545.fb2.zip"
    get = _fake_http({
        url: book_page(),
        f"{url}/fb2": (302, {"location": static}, b""),
        static: _make_fb2("Охота на крыс", "Алексей Федотов"),
    })
    out = russian_sources.download_flibusta(f"{url}/read", tmp_path, get=get)
    assert out.name == "Алексей Федотов - Охота на крыс.epub" and fb2.is_valid_epub(out.read_bytes())
    assert get.seen == [url, f"{url}/fb2", static]


def test_download_takes_the_sites_epub_when_the_fb2_is_not_the_book(tmp_path):
    url = f"{BASE}/b/901545"
    get = _fake_http({
        url: book_page(),
        f"{url}/fb2": _make_fb2("Совсем другая книга", "Кто-то Другой"),
        f"{url}/epub": _make_epub("Охота на крыс", "Алексей Федотов"),
    })
    out = russian_sources.download_flibusta(url, tmp_path, get=get)
    assert fb2.epub_stats(out.read_bytes())["title"] == "Охота на крыс"


OWN_EPUB = '<a href="/b/901545/download">(скачать epub)</a>'


def test_a_page_names_its_files_the_fb2_first_and_no_other_format():
    assert flibusta.files(book_page()) == [("fb2", "fb2"), ("epub", "epub")]
    assert flibusta.files(book_page(OWN_EPUB)) == [("epub", "download")]
    for other in ("pdf", "djvu", "docx"):
        assert flibusta.files(book_page(f'<a href="/b/901545/download">(скачать {other})</a>')) == []
    assert not flibusta.has_file(book_page("")) and flibusta.has_file(book_page(OWN_EPUB))


def test_download_and_sample_take_a_book_that_was_added_as_epub(tmp_path):
    url = f"{BASE}/b/901545"
    static = "https://static.flibusta.site/b.usr/kniga.901545.epub"
    epub = _make_epub("Охота на крыс", "Алексей Федотов")
    routes = {url: book_page(OWN_EPUB), f"{url}/download": (302, {"location": static}, b""), static: epub}
    get = _fake_http(routes)
    out = russian_sources.download_flibusta(url, tmp_path, get=get)
    assert out.read_bytes() == epub and get.seen == [url, f"{url}/download", static]
    info, chapters = russian_sources.sample_russian(url, first=1, last=1, get=_fake_http(routes))
    assert info.title == "Охота на крыс" and chapters and chapters[0].text.strip()


def test_download_refuses_an_excerpt_a_withdrawn_book_and_a_block(tmp_path):
    url = f"{BASE}/b/901545"
    excerpt = _make_fb2("Охота на крыс", "Алексей Федотов", extra="Конец ознакомительного фрагмента.")
    with pytest.raises(samlib.NoFreeCopy, match="LitRes excerpt"):
        russian_sources.download_flibusta(url, tmp_path, get=_fake_http({url: book_page(), f"{url}/fb2": excerpt}))
    with pytest.raises(samlib.NoFreeCopy, match="offers no FB2 or EPUB"):
        russian_sources.download_flibusta(url, tmp_path, get=_fake_http({url: book_page("")}))
    with pytest.raises(samlib.NoFreeCopy, match="no book number"):
        russian_sources.download_flibusta(f"{BASE}/a/5", tmp_path, get=_fake_http({}))
    with pytest.raises(russian_sources.BlockedError, match="403"):
        russian_sources.download_flibusta(url, tmp_path, get=_fake_http({url: book_page(), f"{url}/fb2": (403, {}, b"")}))


def test_an_overloaded_or_failing_server_is_tried_again_later(tmp_path):
    url = f"{BASE}/b/901545"
    for routes in ({url: OVERLOADED},
                   {url: book_page(), f"{url}/fb2": OVERLOADED, f"{url}/epub": OVERLOADED},
                   {url: book_page(), f"{url}/fb2": (503, {}, b""), f"{url}/epub": (502, {}, b"")}):
        with pytest.raises(samlib.SamlibError) as e:
            russian_sources.download_flibusta(url, tmp_path, get=_fake_http(routes))
        assert not isinstance(e.value, samlib.NoFreeCopy)   # NoFreeCopy would put the book on the manual list


def test_sample_reads_the_books_file_and_names_what_is_wrong():
    url = f"{BASE}/b/901545"
    get = _fake_http({url: book_page(), f"{url}/fb2": _make_fb2("Охота на крыс", "Алексей Федотов")})
    info, chapters = russian_sources.sample_russian(url, first=1, last=1, get=get)
    assert info.title == "Охота на крыс" and chapters and "Достаточно длинный текст" in chapters[0].text

    with pytest.raises(russian_sources.PermanentSampleError, match="offers no FB2 or EPUB"):
        russian_sources.sample_russian(url, get=_fake_http({url: book_page("")}))
    with pytest.raises(EngineError) as e:
        russian_sources.sample_russian(url, get=_fake_http({url: OVERLOADED}))
    assert not isinstance(e.value, russian_sources.PermanentSampleError)


def test_download_russian_sends_a_flibusta_row_to_its_own_download(tmp_path):
    url = f"{BASE}/b/901545"
    get = _fake_http({url: book_page(), f"{url}/fb2": _make_fb2("Охота на крыс", "Алексей Федотов")})
    cfg = load_config("config.ru.yaml")
    row = {"url": "flibusta.site/b/901545", "title": "Охота на крыс", "author": "Алексей Федотов", "chapters": None}

    def no_lncrawl(*a, **k):
        raise AssertionError("lncrawl is not used for flibusta.site")

    out = russian_sources.download_russian(cfg, row, no_lncrawl, tmp_path, cache_dir=tmp_path / "c", get=get)
    assert fb2.is_valid_epub(out.read_bytes())
