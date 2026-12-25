"""The Russian flow: language profiles, the author.today listing, samlib.ru lookup and download,
the manual list, and the web run button. No network and no AI: pages and replies are fakes."""
import io
import time
import zipfile
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
import yaml
from fastapi.testclient import TestClient

from novel_review import adding, runner, russian_sources, samlib
from novel_review.ai_review import REVIEW_SYSTEM, REVIEW_SYSTEM_RU, SCREEN_SYSTEM_RU, Reviewer
from novel_review.config import ConfigError, load_config, parse_config
from novel_review.discovery import authortoday
from novel_review.filters import Candidate, _mentions
from novel_review.heuristics import HeuristicsConfig, check_chapters
from novel_review.state import State
from novel_review.web import create_app
from tests.test_runner import FakeReviewer, World

RU = HeuristicsConfig(language="ru", min_chars=200, min_total_chars=400)

_SENTS = [
    "Дождь не прекращался с самого утра, и Мара стояла у окна, глядя, как улица наполняется водой.",
    "Она думала о письме, которое брат оставил на столе перед тем, как исчезнуть в тумане.",
    "На площади проехала телега, и возница что-то крикнул, но никто не расслышал его из-за грозы.",
    "Когда дверь наконец открылась, Томас стряхнул воду с пальто и посмотрел на неё усталыми глазами.",
    "Он сказал, что порт закрыт, что ни один корабль не выйдет до конца недели и что им нужно ждать.",
    "Мара не ответила сразу, потому что считала монеты в кошельке и сомневалась в каждом своём плане.",
    "Потом она сняла ключ с крючка, и они вместе спустились по узкой лестнице в подвал.",
]


def ru_good(i):
    s = _SENTS
    return [" ".join(s[0:2]) + "\n\n" + " ".join(s[2:4]), " ".join(s[4:6]) + "\n\n" + s[6]][i % 2]


# --- text checks and prompts ----------------------------------------------------------------

def test_russian_prose_passes_and_is_detected_as_russian():
    r = check_chapters([ru_good(0), ru_good(1)], RU)
    assert r.passed, (r.reasons, r.metrics)
    assert r.metrics["language"] == "ru"


def test_english_text_fails_the_russian_check_and_the_reverse():
    en = ("The rain had not stopped since morning, and Mara stood at the window watching the street fill with "
          "water. She thought about the letter her brother had left on the table before the fog swallowed him. "
          "Down in the square, a cart rolled past and the driver shouted something nobody could hear. ") * 3
    assert any("wrong language" in x for x in check_chapters([en, en], RU).reasons)
    assert any("wrong language (ru)" in x for x in
               check_chapters([ru_good(0), ru_good(1)], HeuristicsConfig(min_chars=300, min_total_chars=600)).reasons)


def test_russian_site_junk_and_unknown_words():
    junk = ru_good(0) + "\n\nЧитать далее на boosty. Перевод: Иван. Подписывайтесь на наш телеграм."
    assert "ads/watermark/site junk" in check_chapters([junk, ru_good(1) + "\n\nРеклама. Читать онлайн."], RU).reasons
    gibberish = " ".join(["блаш гнорк пэфт вьюз клыр дзомб фрупт"] * 60)
    assert "high unknown-word rate" in check_chapters([gibberish, gibberish], RU).reasons


def test_stem_keyword_matches_russian_endings_only_with_a_star():
    assert _mentions("апокалипс*", "Мир после апокалипсиса")
    assert not _mentions("апокалипс", "Мир после апокалипсиса")
    assert _mentions("зомби", "Зомби повсюду") and not _mentions("space", "workspace")


def test_config_language_key():
    base = {"categories": {"a": {"genres": ["x"]}}}
    assert parse_config(base).language == "en"
    assert parse_config({**base, "language": "ru"}).language == "ru"
    with pytest.raises(ConfigError, match="language"):
        parse_config({**base, "language": "xx"})
    ru = load_config("config.ru.yaml")
    assert ru.language == "ru" and all(c.endswith("-ru") for c in ru.categories)
    assert ru.sites["author.today"].adapter == "authortoday"


def test_reviewer_prompts_follow_the_language():
    base = {"categories": {"a": {"genres": ["x"]}}}
    en, ru = Reviewer(None, parse_config(base)), Reviewer(None, parse_config({**base, "language": "ru"}))
    assert en.review_system == REVIEW_SYSTEM and "Russian" not in en.review_system
    assert ru.review_system == REVIEW_SYSTEM_RU and ru.screen_system == SCREEN_SYSTEM_RU
    assert "natural English" not in REVIEW_SYSTEM_RU and "Russian" in REVIEW_SYSTEM_RU


# --- author.today ---------------------------------------------------------------------------

CARD = """<div class="book-row"><div class="book-row-content">
<div class="book-title"><a href="/work/696802?x=1">Пустой II - 9 часть</a></div>
<div class="book-author"><a href="/u/skaber/works">Артемий Скабер</a></div>
<div class="book-genres"><a href="/work/genre/all/any/novel">Роман</a> / <a href="/work/genre/wuxia">Уся</a>,
<a href="/work/genre/fantasy-action">Боевое фэнтези</a></div>
<div class="book-details"><span>315 687 зн.</span><span>в процессе</span><a href="/work/series/54120">Пустой</a></div>
<div class="book-stats"><span class="hint-top" data-hint="Понравилось · 1&nbsp;961"><span class="like-count">2K</span></span></div>
<div class="annotation">Рейланд — «пустой», человек без дара.</div></div></div>
<div class="book-row"><div class="book-title"></div></div>"""


def test_author_today_listing_card_becomes_a_candidate():
    items = authortoday.parse_listing(f"<html><body>{CARD}</body></html>", "https://author.today")
    assert len(items) == 1                       # the advert card without a title is skipped
    c = items[0].candidate
    assert (c.url, c.title, c.author) == ("https://author.today/work/696802", "Пустой II - 9 часть", "Артемий Скабер")
    assert c.genres == ["Роман", "Уся", "Боевое фэнтези"] and c.status == "ongoing"
    assert c.votes == 1961 and c.tags == ["Пустой"] and "без дара" in c.synopsis and c.rating is None


def test_author_today_listing_urls():
    u = authortoday.listing_url
    assert u("https://author.today", "Боевое фэнтези", 2) == \
        "https://author.today/work/genre/fantasy-action/ebook?sorting=likes&page=2"
    assert u("https://author.today", "most-popular", 1) == "https://author.today/work/genre/all/ebook?sorting=likes&page=1"


# --- samlib.ru ------------------------------------------------------------------------------

def _epub(ok=True):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("META-INF/container.xml" if ok else "x.txt", "x")
    return buf.getvalue()


INDEX_M = ('<DL><a href=/m/menjajlow_a_a/>Меняйлов Алексей Александрович</a> "Книги"(1k,2)</DL>\n'
           '<DL><a href=/m/menjajlow_b/>Меняйлов Борис</a> "Другое"(1k,1)</DL>').encode("cp1251")
AUTHOR = ('<DL><DT><li><A HREF=teoriya3.shtml><b>Теория стаи. Записки зятя 3</b></A> &nbsp; <b>506k</b> &nbsp; <small> Эссе </small></DL>'
          '<DL><DT><li><A HREF=teoriya1.shtml><b>Теория стаи. Записки зятя 1</b></A> &nbsp; <b>300k</b> &nbsp; <small> Эссе </small></DL>'
          '<DL><DT><li><A HREF=short.shtml><b>Курсант</b></A> &nbsp; <b>20k</b></DL>').encode("cp1251")


def fake_get(pages=None, epub=None):
    pages = {"http://samlib.ru/m/": INDEX_M, "http://samlib.ru/m/menjajlow_a_a/": AUTHOR,
             "http://samlib.ru/n/": b"", "http://samlib.ru/i/": b"",
             "http://samlib.ru/m/menjajlow_a_a/teoriya3.shtml":
                 b'<li>Download: <a href="/img/m/menjajlow_a_a/t3.epub">Epub</a>',
             "http://samlib.ru/m/menjajlow_a_a/short.shtml": b"<html>no download</html>",
             "http://samlib.ru/img/m/menjajlow_a_a/t3.epub": epub if epub is not None else _epub(),
             **(pages or {})}
    seen = []

    def get(url, headers=None, timeout=60):
        seen.append(url)
        if url not in pages:
            raise samlib.SamlibError(f"404 {url}")
        return pages[url]
    get.seen = seen
    return get


def test_names_titles_and_pages():
    assert samlib.names_match("Андрей Гросс", "Гросс Андрей") and samlib.names_match("Д. Маверик", "Маверик Д.")
    assert not samlib.names_match("Леонид Свердлов", "Свердлов Семён")
    assert samlib.names_match("Жгулёв Пётр", "Жгулёв Пётр Иванович")
    assert not samlib.names_match("Кирилл Клеванский", "Кирилл")        # a shared first name is not an author
    assert not samlib.names_match("Олег Сапфир", "Олег С.")
    assert samlib.title_score("Курсант 1", "Курсант. 1") == 100 and samlib.title_score("Курсант 1", "Курсант 3") == 0
    assert [a["slug"] for a in samlib.parse_author_index(INDEX_M.decode("cp1251"))] == ["menjajlow_a_a", "menjajlow_b"]
    works = samlib.parse_author_works(AUTHOR.decode("cp1251"))
    assert [(w["file"], w["size_k"]) for w in works][:2] == [("teoriya3.shtml", 506), ("teoriya1.shtml", 300)]


def test_find_copy_picks_the_right_volume_and_caches_the_index(tmp_path):
    get = fake_get()
    c = samlib.find_copy("Теория стаи. Записки зятя 3", "Алексей Меняйлов", 480_000, tmp_path, get)
    assert c.size_k == 506 and c.epub_url.endswith("t3.epub") and c.author.startswith("Меняйлов")
    assert (tmp_path / "samlib-index-m.json").is_file()
    again = fake_get()
    samlib.find_copy("Теория стаи. Записки зятя 3", "Алексей Меняйлов", None, tmp_path, again)
    assert "http://samlib.ru/m/" not in again.seen          # the index came from the cache


@pytest.mark.parametrize("title,author,length,why", [
    ("Теория стаи. Записки зятя 3", "Иван Неизвестный", None, "not on samlib"),
    ("Совсем другая книга", "Алексей Меняйлов", None, "no complete work"),
    ("Теория стаи. Записки зятя 3", "Алексей Меняйлов", 5_000_000, "only a part"),
    ("Курсант", "Алексей Меняйлов", None, "no EPUB"),
    ("Теория стаи. Записки зятя 3", "", None, "no author"),
])
def test_find_copy_gives_up_with_a_reason(tmp_path, title, author, length, why):
    with pytest.raises(samlib.NoFreeCopy) as e:
        samlib.find_copy(title, author, length, tmp_path, fake_get())
    assert why.split()[0] in str(e.value) or why in str(e.value)


def test_download_checks_the_file_and_fetch_epub_names_it(tmp_path):
    row = {"title": "Теория стаи. Записки зятя 3", "author": "Алексей Меняйлов", "url": "https://author.today/work/1"}
    get = fake_get()
    p = samlib.fetch_epub(row, tmp_path / "out", tmp_path / "cache", get)
    assert p.name == "Меняйлов Алексей Александрович - Теория стаи. Записки зятя 3.epub" and p.is_file()
    with pytest.raises(samlib.SamlibError, match="not an EPUB"):
        samlib.fetch_epub(row, tmp_path / "out2", tmp_path / "cache", fake_get(epub=_epub(ok=False)))
    assert not list((tmp_path / "out2").glob("*"))


# --- a run: review on author.today, free copy or manual list -----------------------------------

class RuWorld(World):
    def __init__(self, tmp_path, books):
        super().__init__(tmp_path, books)
        self.cfg = load_config("config.ru.yaml")
        self.cfg.download.library_dir = str(tmp_path / "lib")

    def sample(self, url, first=3, last=1):
        return None, [SimpleNamespace(text=ru_good(0)), SimpleNamespace(text=ru_good(1))]

    def run(self, quotas, reviewer, **kw):
        return runner.run(self.state, self.cfg, quotas, reviewer, discover_fn=self.discover, sample_fn=self.sample,
                          hcfg=RU, lock_path=self.lock, **kw)


def ru_book(title, author="Иван Петров"):
    return Candidate(url=f"https://author.today/work/{abs(hash(title)) % 10**6}", title=title, author=author,
                     genres=["Фэнтези"], status="completed", votes=500, synopsis=f"Совсем особая история под названием {title}, написанная автором {author}.")


@pytest.fixture
def ru_world(tmp_path):
    w = RuWorld(tmp_path, [ru_book("Дракон Севера", "Пётр Иванов"), ru_book("Хроники Пустоши", "Олег Смирнов"),
                           ru_book("Ночной Дозор Империи", "Анна Кузнецова")])
    yield w
    w.state.close()


def test_run_downloads_free_copies_and_lists_the_rest(ru_world, monkeypatch):
    def download_russian(cfg, row, download_fn, tmp, cache_dir=None, get=None):
        if row["title"] == "Хроники Пустоши":
            raise samlib.NoFreeCopy("no complete work called 'Хроники Пустоши' on samlib.ru")
        tmp.mkdir(parents=True, exist_ok=True)
        f = tmp / "b.epub"
        f.write_bytes(_epub())
        return f
    monkeypatch.setattr(russian_sources, "download_russian", download_russian)
    rv = FakeReviewer()
    s = ru_world.run({"fantasy-ru": 2}, rv)
    assert s.quotas == {"fantasy-ru": (2, 2)}                 # manual book does not consume download quota
    assert s.manual == ["Хроники Пустоши"] and "manual list" in s.text()
    inbox = ru_world.state.all_novels("inbox")
    assert sorted(n["title"] for n in inbox) == sorted(["Дракон Севера", "Ночной Дозор Империи"])
    assert all(n["file_path"] for n in inbox)
    manual = runner.manual_books(ru_world.state)
    assert [n["title"] for n in manual] == ["Хроники Пустоши"] and manual[0]["state"] == "approved"
    # the next run neither searches samlib for it again nor reviews it again
    calls = []
    monkeypatch.setattr(russian_sources, "download_russian", lambda *a, **k: calls.append(a))
    ru_world.run({"fantasy-ru": 3}, rv)
    assert all(a[1]["title"] != "Хроники Пустоши" for a in calls) and rv.reviewed.count("Хроники Пустоши") == 1


_DISTINCT_TITLES = [
    "Багряный компас", "Северный бастион", "Осколки зеркала", "Тихий прилив",
    "Хрустальный маяк", "Пепел рассвета", "Железный узел", "Лунная гавань",
    "Чёрный парус", "Бронзовая башня", "Забытый перевал", "Стеклянный сад",
    "Каменная арка", "Медный фонарь", "Янтарная роща", "Звёздный тракт",
    "Ветер пустыни", "Глубокий колодец", "Стальной клинок", "Серебряный мост",
    "Тёплый очаг", "Горный хребет", "Пыльный архив", "Ночной поезд",
]
_DISTINCT_AUTHORS = [
    "Антон Воронов", "Елена Соколова", "Дмитрий Орлов", "Мария Волкова",
    "Сергей Козлов", "Ольга Лебедева", "Никита Морозов", "Ирина Новикова",
    "Павел Зайцев", "Наталья Белова", "Виктор Тарасов", "Дарья Егорова",
    "Кирилл Павлов", "Юлия Семёнова", "Артём Голубев", "Светлана Виноградова",
    "Роман Богданов", "Татьяна Фёдорова", "Максим Михайлов", "Алина Крылова",
    "Глеб Соловьёв", "Вера Васильева", "Егор Захаров", "Ксения Борисова",
]


def _host_book(host, num, title, author, votes=500):
    path = f"/work/{num}" if host == "author.today" else f"/books/{num}"
    idx = (abs(hash((host, num, title))) % len(_DISTINCT_TITLES))
    syn_words = [
        _DISTINCT_TITLES[idx],
        _DISTINCT_AUTHORS[(idx * 5 + num) % len(_DISTINCT_AUTHORS)],
        f"эпизод-{num}-{host.replace('.', '-')}",
    ]
    return Candidate(url=f"https://{host}{path}", title=title, author=author,
                     genres=["Фэнтези"], status="completed", votes=votes,
                     synopsis=f"{syn_words[0]} рассказывает про {syn_words[1]} ({syn_words[2]}): {title}.")


def _save_epub(tmp, name="b.epub"):
    tmp.mkdir(parents=True, exist_ok=True)
    f = tmp / name
    f.write_bytes(_epub())
    return f


def test_interleave_russian_alternates_paid_and_round_robins_free_sites():
    items = [
        (_host_book("author.today", 1, "AT 1", "Автор А1"), None),
        (_host_book("author.today", 2, "AT 2", "Автор А2"), None),
        (_host_book("author.today", 3, "AT 3", "Автор А3"), None),
        (_host_book("litmarket.ru", 1, "LM 1", "Автор Л1"), None),
        (_host_book("litmarket.ru", 2, "LM 2", "Автор Л2"), None),
        (_host_book("litnet.com", 1, "LN 1", "Автор Н1"), None),
        (_host_book("litnet.com", 2, "LN 2", "Автор Н2"), None),
        (_host_book("fanfics.me", 1, "FF 1", "Автор Ф1"), None),
    ]
    got = [c.title for c, _ in runner.interleave_russian(items, {"author.today"})]
    assert got == ["AT 1", "LM 1", "AT 2", "LN 1", "AT 3", "FF 1", "LM 2", "LN 2"]


def test_russian_run_matches_manual_books_with_downloads_from_other_sites(tmp_path, monkeypatch):
    pages = {
        "author.today": [
            _host_book("author.today", i, _DISTINCT_TITLES[i - 1], _DISTINCT_AUTHORS[i - 1])
            for i in range(1, 7)
        ],
        "litmarket.ru": [
            _host_book("litmarket.ru", i, _DISTINCT_TITLES[5 + i], _DISTINCT_AUTHORS[5 + i])
            for i in range(1, 3)
        ],
        "litnet.com": [
            _host_book("litnet.com", i, _DISTINCT_TITLES[7 + i], _DISTINCT_AUTHORS[7 + i])
            for i in range(1, 3)
        ],
        "fanfics.me": [
            _host_book("fanfics.me", i, _DISTINCT_TITLES[9 + i], _DISTINCT_AUTHORS[9 + i])
            for i in range(1, 3)
        ],
    }
    at_titles = {b.title for b in pages["author.today"]}

    def discover(host, adapter, genres, pages=1, limit=None, start_page=1, skip=None, **_kw):
        return pages_data.get(host, []) if start_page == 1 else []

    pages_data = pages

    def download_russian(cfg, row, download_fn, tmp, cache_dir=None, get=None):
        if row["site"] == "author.today":
            raise samlib.NoFreeCopy("no free copy")
        return _save_epub(tmp)

    monkeypatch.setattr(russian_sources, "download_russian", download_russian)
    w = RuWorld(tmp_path, [])
    try:
        rv = FakeReviewer()
        s = runner.run(w.state, w.cfg, {"fantasy-ru": 3}, rv, discover_fn=discover,
                       sample_fn=w.sample, hcfg=RU, lock_path=w.lock)
        assert s.quotas == {"fantasy-ru": (3, 3)}
        assert len(s.downloaded) == 3
        assert len(s.manual) == 3
        at_reviewed = [t for t in rv.reviewed if t in at_titles]
        assert len(at_reviewed) <= 3
        dl_sites = {w.state.get_novel(n["id"])["site"] for n in w.state.all_novels("inbox")}
        assert dl_sites == {"litmarket.ru", "litnet.com", "fanfics.me"}
    finally:
        w.state.close()


def test_russian_run_counts_by_outcome_and_skips_paid_discovery_on_later_pages(tmp_path, monkeypatch):
    # Part A: outcome-based counting (free AT book counts as downloaded; failed litnet counts as manual)
    by_host_a = {
        "author.today": [
            _host_book("author.today", 1, "Багряный компас", "Антон Воронов"),
            _host_book("author.today", 2, "Северный бастион", "Елена Соколова"),
            _host_book("author.today", 3, "Осколки зеркала", "Дмитрий Орлов"),
        ],
        "litnet.com": [
            _host_book("litnet.com", 1, "Тихий прилив", "Мария Волкова"),
            _host_book("litnet.com", 2, "Хрустальный маяк", "Сергей Козлов"),
        ],
    }

    def discover_a(host, adapter, genres, pages=1, limit=None, start_page=1, skip=None, **_kw):
        return by_host_a.get(host, []) if start_page == 1 else []

    def dl_a(cfg, row, download_fn, tmp, cache_dir=None, get=None):
        if row["title"] in ("Северный бастион", "Осколки зеркала", "Тихий прилив"):
            raise samlib.NoFreeCopy("no free copy")
        return _save_epub(tmp)

    monkeypatch.setattr(russian_sources, "download_russian", dl_a)
    dir_a = tmp_path / "a"
    dir_a.mkdir()
    wa = RuWorld(dir_a, [])
    try:
        rv = FakeReviewer()
        s = runner.run(wa.state, wa.cfg, {"fantasy-ru": 2}, rv, discover_fn=discover_a,
                       sample_fn=wa.sample, hcfg=RU, lock_path=wa.lock)
        assert s.quotas == {"fantasy-ru": (2, 2)}
        assert sorted(s.downloaded) == sorted(["Багряный компас", "Хрустальный маяк"])
        assert len(s.manual) == 2
        assert "Тихий прилив" in s.manual
    finally:
        wa.state.close()

    # Part B: page 1 fills manual cap (manual == wanted) while got < wanted; page 2 skips author.today
    seen_calls: list[tuple[str, int]] = []
    by_host_page = {
        ("author.today", 1): [
            _host_book("author.today", 10, "Пепел рассвета", "Ольга Лебедева"),
            _host_book("author.today", 11, "Железный узел", "Никита Морозов"),
        ],
        ("author.today", 2): [
            _host_book("author.today", 12, "Лунная гавань", "Ирина Новикова"),
        ],
        ("litmarket.ru", 2): [
            _host_book("litmarket.ru", 20, "Чёрный парус", "Павел Зайцев"),
            _host_book("litmarket.ru", 21, "Бронзовая башня", "Наталья Белова"),
        ],
    }

    def discover_b(host, adapter, genres, pages=1, limit=None, start_page=1, skip=None, **_kw):
        seen_calls.append((host, start_page))
        return by_host_page.get((host, start_page), [])

    def dl_b(cfg, row, download_fn, tmp, cache_dir=None, get=None):
        if row["site"] == "author.today":
            raise samlib.NoFreeCopy("no free copy")
        return _save_epub(tmp)

    monkeypatch.setattr(russian_sources, "download_russian", dl_b)
    dir_b = tmp_path / "b"
    dir_b.mkdir()
    wb = RuWorld(dir_b, [])
    try:
        s = runner.run(wb.state, wb.cfg, {"fantasy-ru": 2}, FakeReviewer(), discover_fn=discover_b,
                       sample_fn=wb.sample, hcfg=RU, lock_path=wb.lock, pages=2)
        assert s.quotas == {"fantasy-ru": (2, 2)}
        assert len(s.manual) == 2
        assert ("author.today", 1) in seen_calls
        assert ("author.today", 2) not in seen_calls
        assert sorted(s.downloaded) == sorted(["Чёрный парус", "Бронзовая башня"])
    finally:
        wb.state.close()


def test_russian_run_stops_at_manual_cap_when_only_paid_books_exist(tmp_path, monkeypatch):
    books = [
        _host_book("author.today", i, _DISTINCT_TITLES[i - 1], _DISTINCT_AUTHORS[i - 1])
        for i in range(1, 6)
    ]
    monkeypatch.setattr(
        russian_sources,
        "download_russian",
        lambda *a, **k: (_ for _ in ()).throw(samlib.NoFreeCopy("paid only")),
    )
    w = RuWorld(tmp_path, books)
    try:
        rv = FakeReviewer()
        s = w.run({"fantasy-ru": 2}, rv)
        assert s.quotas == {"fantasy-ru": (0, 2)}
        assert len(s.manual) == 2
        assert len(rv.reviewed) == 2
    finally:
        w.state.close()


@pytest.mark.parametrize("paid_delay,free_delay", [(0.05, 0.005), (0.005, 0.05)])
def test_russian_run_async_slow_paid_does_not_starve_or_overdownload(tmp_path, monkeypatch, paid_delay, free_delay):
    import time

    by_host = {
        "author.today": [
            _host_book("author.today", i, _DISTINCT_TITLES[i - 1], _DISTINCT_AUTHORS[i - 1])
            for i in range(1, 7)
        ],
        "litmarket.ru": [
            _host_book("litmarket.ru", i, _DISTINCT_TITLES[5 + i], _DISTINCT_AUTHORS[5 + i])
            for i in range(1, 5)
        ],
        "litnet.com": [
            _host_book("litnet.com", i, _DISTINCT_TITLES[9 + i], _DISTINCT_AUTHORS[9 + i])
            for i in range(1, 5)
        ],
    }

    def discover(host, adapter, genres, pages=1, limit=None, start_page=1, skip=None, **_kw):
        return by_host.get(host, []) if start_page == 1 else []

    def dl(cfg, row, download_fn, tmp, cache_dir=None, get=None):
        if row["site"] == "author.today":
            time.sleep(paid_delay)
            raise samlib.NoFreeCopy("no free copy")
        time.sleep(free_delay)
        return _save_epub(tmp)

    monkeypatch.setattr(russian_sources, "download_russian", dl)
    w = RuWorld(tmp_path, [])
    try:
        s = runner.run(w.state, w.cfg, {"fantasy-ru": 3}, FakeReviewer(), discover_fn=discover,
                       sample_fn=w.sample, hcfg=RU, lock_path=w.lock)
        assert s.quotas == {"fantasy-ru": (3, 3)}
        assert len(s.downloaded) == 3
        assert len(s.manual) <= 3
    finally:
        w.state.close()


def test_russian_free_only_authortoday_is_not_treated_as_paid_host(tmp_path, monkeypatch):
    by_host = {
        "author.today": [
            _host_book("author.today", i, _DISTINCT_TITLES[i - 1], _DISTINCT_AUTHORS[i - 1])
            for i in range(1, 5)
        ],
        "litmarket.ru": [
            _host_book("litmarket.ru", i, _DISTINCT_TITLES[3 + i], _DISTINCT_AUTHORS[3 + i])
            for i in range(1, 3)
        ],
    }
    at_titles = {b.title for b in by_host["author.today"]}

    def discover(host, adapter, genres, pages=1, limit=None, start_page=1, skip=None, **_kw):
        return by_host.get(host, []) if start_page == 1 else []

    monkeypatch.setattr(russian_sources, "download_russian",
                        lambda cfg, row, download_fn, tmp, cache_dir=None, get=None: _save_epub(tmp))
    w = RuWorld(tmp_path, [])
    w.cfg.sites["author.today"].free_only = True
    try:
        s = runner.run(w.state, w.cfg, {"fantasy-ru": 3}, FakeReviewer(), discover_fn=discover,
                       sample_fn=w.sample, hcfg=RU, lock_path=w.lock)
        assert s.quotas == {"fantasy-ru": (3, 3)}
        assert len(s.downloaded) == 3 and not s.manual
        assert any(t in at_titles for t in s.downloaded)
    finally:
        w.state.close()


# --- the web button and the manual list --------------------------------------------------------

H = {"content-type": "application/x-www-form-urlencoded"}


class WebEnv:
    def __init__(self, tmp_path, with_ru=True):
        self.db = tmp_path / "t.db"
        cfgp = tmp_path / "config.yaml"
        cfgp.write_text(yaml.safe_dump({"categories": {"fantasy": {"genres": ["fantasy"]}},
                                        "download": {"library_dir": str(tmp_path / "lib")}}), encoding="utf-8")
        if with_ru:
            (tmp_path / "config.ru.yaml").write_text(yaml.safe_dump({
                "language": "ru", "categories": {"fantasy-ru": {"genres": ["Фэнтези"]}},
                "download": {"library_dir": str(tmp_path / "lib")}, "default_quota": {"fantasy-ru": 2}}),
                encoding="utf-8")
        self.cfgp, self.started = cfgp, []
        self.client = TestClient(create_app(self.db, cfgp, run_starter=lambda *a: self.started.append(a)))

    def post(self, path, **data):
        return self.client.post(path, content=urlencode(data, doseq=True), headers=H, follow_redirects=True)


def test_run_page_has_a_separate_russian_button(tmp_path):
    env = WebEnv(tmp_path)
    page = env.client.get("/run").text
    assert 'value="en" selected' in page and "/static/run_form.js" in page
    assert "data-cat-picker" in page and 'data-run-quotas hidden' in page
    assert 'name="n_fantasy"' not in page and 'name="n_fantasy-ru"' not in page
    assert "fantasy-ru" in page and "Start run" in page and "Start Russian run" not in page

    ru_page = env.client.get("/run?lang=ru").text
    assert 'value="ru" selected' in ru_page
    assert '<option value="fantasy-ru" data-default-quota="2">fantasy-ru</option>' in ru_page
    assert '<option value="fantasy" data-default-quota=' not in ru_page

    # Unified POST /run with lang=ru starts a Russian run
    r = env.post("/run", lang="ru", cat=["fantasy-ru"], **{"n_fantasy-ru": 4})
    assert "Russian run started" in r.text
    _, cfg_path, quotas, sites = env.started[-1]
    assert cfg_path.name == "config.ru.yaml" and quotas == {"fantasy-ru": 4} and sites == []

    # Backward-compatible POST /run/ru still works
    r = env.post("/run/ru", cat=["fantasy-ru"], **{"n_fantasy-ru": 3})
    assert "Russian run started" in r.text
    _, cfg_path, quotas, sites = env.started[-1]
    assert cfg_path.name == "config.ru.yaml" and quotas == {"fantasy-ru": 3} and sites == []

    # Validation & no cross-language mixing
    assert "tick at least one Russian" in env.post("/run/ru").text
    assert "tick at least one Russian" in env.post("/run", lang="ru").text
    assert "does not belong to Russian" in env.post("/run/ru", cat=["fantasy"], n_fantasy=2).text
    assert "does not belong to Russian" in env.post("/run", lang="ru", cat=["fantasy"], n_fantasy=2).text
    assert "does not belong to English" in env.post("/run", lang="en", cat=["fantasy-ru"], **{"n_fantasy-ru": 2}).text
    assert "does not belong to English" in env.post(
        "/run", lang="en", cat=["fantasy", "fantasy-ru"], n_fantasy=2, **{"n_fantasy-ru": 1}
    ).text
    assert "unknown language" in env.post("/run", lang="de", cat=["fantasy"], n_fantasy=2).text
    assert len(env.started) == 2


def test_run_page_filters_and_validates_sites_by_language(tmp_path):
    import json
    import re

    db = tmp_path / "t.db"
    cfgp = tmp_path / "config.yaml"
    cfgp.write_text(yaml.safe_dump({
        "categories": {"fantasy": {"genres": ["fantasy"]}},
        "sites": {"novelfull.com": {"adapter": "novelfull"}},
        "download": {"library_dir": str(tmp_path / "lib")},
    }), encoding="utf-8")
    (tmp_path / "config.ru.yaml").write_text(yaml.safe_dump({
        "language": "ru",
        "categories": {"fantasy-ru": {"genres": ["Фэнтези"]}},
        "sites": {"author.today": {"adapter": "authortoday"}},
        "download": {"library_dir": str(tmp_path / "lib")},
    }), encoding="utf-8")
    started = []
    client = TestClient(create_app(db, cfgp, run_starter=lambda *a: started.append(a)))

    en_page = client.get("/run").text
    assert 'value="novelfull.com"' in en_page and 'value="author.today"' not in en_page
    m = re.search(r'id="run-config-data">(.*?)</script>', en_page, re.DOTALL)
    assert m is not None
    data = json.loads(m.group(1))
    assert data["en"]["sites"] == ["novelfull.com"]
    assert data["ru"]["sites"] == ["author.today"]

    ru_page = client.get("/run?lang=ru").text
    assert 'value="author.today"' in ru_page and 'value="novelfull.com"' not in ru_page

    def post(path, **form):
        return client.post(path, content=urlencode(form, doseq=True), headers=H, follow_redirects=True)

    r = post("/run", lang="ru", cat=["fantasy-ru"], **{"n_fantasy-ru": 2}, site=["author.today"])
    assert "Russian run started" in r.text
    assert started[-1][1].name == "config.ru.yaml" and started[-1][3] == ["author.today"]

    r = post("/run", lang="en", cat=["fantasy"], n_fantasy=2, site=["author.today"])
    assert "site &#39;author.today&#39; does not belong to English" in r.text or "does not belong to English" in r.text
    r = post("/run", lang="ru", cat=["fantasy-ru"], **{"n_fantasy-ru": 2}, site=["novelfull.com"])
    assert "does not belong to Russian" in r.text
    assert len(started) == 1


def test_run_page_without_a_russian_config(tmp_path):
    env = WebEnv(tmp_path, with_ru=False)
    page = env.client.get("/run?lang=ru").text
    assert "config.ru.yaml not found" in page and "Start Russian run" not in page
    assert "config.ru.yaml not found" in env.client.get("/run").text
    assert "not found" in env.post("/run/ru", cat=["x"]).text and not env.started
    assert "not found" in env.post("/run", lang="ru", cat=["x"]).text and not env.started


def test_russian_dashboard_has_no_topup_button_or_route(tmp_path):
    env = WebEnv(tmp_path)
    with State(env.db) as st:
        rid = st.start_run({"fantasy-ru": 2})
        st.finish_run(rid, "short")
    assert "Top up" not in env.client.get("/dashboard").text
    resp = env.client.post("/run/topup", content=f"run_id={rid}", headers=H)
    assert resp.status_code == 404
    assert not env.started


def test_manual_list_page_and_dismiss(tmp_path):
    env = WebEnv(tmp_path)
    with State(env.db) as st:
        nid = st.add_novel(url="https://author.today/work/9", site="author.today", title="Книга <b>Два</b>",
                           author="Иван Петров", genres=["ЛитРПГ"], status="completed",
                           synopsis="О приключениях в новом мире.")
        st.set_state(nid, "approved", "AI 8.0")
        st.set_stage(nid, "manual", "hold", "no complete work on samlib.ru")
        st.add_score(nid, "haiku", {}, 8.0, "Strong opening and clear goal.")
        other = st.add_novel(url="https://author.today/work/10", site="author.today", title="Обычная")
        st.set_state(other, "approved", "AI 8.0")      # approved, but not waiting for a manual download
    page = env.client.get("/manual").text
    assert "Книга &lt;b&gt;Два&lt;/b&gt;" in page and "Обычная" not in page
    assert "About the book" in page and "ЛитРПГ" in page and "completed" in page
    assert "О приключениях в новом мире." in page and "Strong opening and clear goal." in page
    assert "<details><summary><small>Why no file</small></summary><small>no complete work on samlib.ru</small></details>" in page
    assert 'href="/manual"' in env.client.get("/dashboard").text
    assert "dismissed: 1" in env.post("/manual/dismiss", id=[nid, other]).text
    with State(env.db) as st:
        assert st.get_novel(nid)["state"] == "rejected" and st.get_novel(other)["state"] == "approved"
    assert "Nothing waits" in env.client.get("/manual").text


def _manual_book(env, url, **kw):
    with State(env.db) as st:
        nid = st.add_novel(url=url, site="author.today", title="Ссылка", **kw)
        st.set_state(nid, "approved", "AI 8.0")
        st.set_stage(nid, "manual", "hold", "no file")


def test_manual_list_links_a_scheme_less_stored_url(tmp_path):
    env = WebEnv(tmp_path)
    _manual_book(env, "author.today/work/14466")          # as the app stores them
    page = env.client.get("/manual").text
    assert 'href="https://author.today/work/14466"' in page


def test_manual_list_never_links_a_script_url(tmp_path):
    env = WebEnv(tmp_path)
    _manual_book(env, "evil/1", source_url="javascript://x/%0Aalert(1)")
    page = env.client.get("/manual").text
    assert "Ссылка" in page and "javascript:" not in page


# --- English and Russian runs side by side -----------------------------------------------------

def test_each_language_has_its_own_lock(tmp_path):
    en, ru = load_config("config.yaml"), load_config("config.ru.yaml")
    en.download.library_dir = ru.download.library_dir = str(tmp_path)
    assert runner.lock_file(en).name == "_run.lock" and runner.lock_file(ru).name == "_run.ru.lock"


def test_an_english_run_does_not_stop_or_close_the_russian_one(ru_world, monkeypatch):
    def fake_download(cfg, row, download_fn, tmp, cache_dir=None, get=None):
        tmp.mkdir(parents=True, exist_ok=True)
        f = tmp / "ru.epub"
        f.write_bytes(_epub())
        return f

    monkeypatch.setattr(russian_sources, "download_russian", fake_download)
    en = load_config("config.yaml")
    en.download.library_dir = ru_world.cfg.download.library_dir
    st = ru_world.state
    en_lock = runner.lock_file(en)
    en_lock.parent.mkdir(parents=True, exist_ok=True)
    en_lock.write_text(str(__import__("os").getpid()))          # a live English run holds its lock
    en_run = st.start_run({"fantasy": 1})                       # ... and is marked as running
    s = runner.run(st, ru_world.cfg, {"fantasy-ru": 1}, FakeReviewer(), discover_fn=ru_world.discover,
                   sample_fn=ru_world.sample, hcfg=RU)           # the Russian run takes its own lock
    assert s.quotas == {"fantasy-ru": (1, 1)}
    assert st.get_run(en_run)["status"] == "running"             # not 'interrupted' by the Russian run
    assert en_lock.exists()
    assert runner.run_active(ru_world.cfg) is True               # the English lock counts for the app


def test_recovery_closes_only_the_runs_of_its_own_language(tmp_path):
    en, ru = load_config("config.yaml"), load_config("config.ru.yaml")
    en.download.library_dir = ru.download.library_dir = str(tmp_path / "lib")
    with State(tmp_path / "t.db") as st:
        a, b = st.start_run({"fantasy": 1}), st.start_run({"fantasy-ru": 1})
        assert runner.recover_interrupted(st, ru) is True       # no live lock: the Russian run died
        assert st.get_run(b)["status"] == "failed" and st.get_run(a)["status"] == "running"
        assert runner.recover_interrupted(st, en) is True
        assert st.get_run(a)["status"] == "failed"


def test_a_novel_belongs_to_the_language_of_its_site(ru_world):
    st = ru_world.state
    en_id = st.add_novel(url="https://www.novelcool.com/novel/x.html", title="X", author="A", site="novelcool")
    ru_id = st.add_novel(url="https://author.today/work/7", title="Y", author="B", site="author.today")
    cfg = ru_world.cfg
    assert runner.novel_language(st.get_novel(en_id), [cfg]) == "en"
    assert runner.novel_language(st.get_novel(ru_id), [cfg]) == "ru"


def test_lists_filter_by_language(tmp_path):
    env = WebEnv(tmp_path)
    with State(env.db) as st:
        en = st.add_novel(url="https://www.novelcool.com/novel/x.html", title="English Book", author="A", site="novelcool")
        ru = st.add_novel(url="https://author.today/work/7", title="Русская Книга", author="Б", site="author.today")
        for nid in (en, ru):
            st.set_state(nid, "read", "test")
    both = env.client.get("/read").text
    assert "English Book" in both and "Русская Книга" in both and "Language:" in both
    only_ru = env.client.get("/read?lang=ru").text
    assert "Русская Книга" in only_ru and "English Book" not in only_ru
    only_en = env.client.get("/read?lang=en").text
    assert "English Book" in only_en and "Русская Книга" not in only_en
    for page in ("/inbox", "/favorites"):
        assert "Language:" in env.client.get(page + "?lang=ru").text


def test_progress_follows_the_language_of_the_run_and_shows_manual_books(tmp_path):
    from novel_review import progress
    with State(tmp_path / "t.db") as st:
        en_run, ru_run = st.start_run({"fantasy": 1}), st.start_run({"fantasy-ru": 1})
        en_book = st.add_novel(url="https://www.novelcool.com/novel/x.html", title="English Book", author="A",
                               site="novelcool")
        ru_book_id = st.add_novel(url="https://author.today/work/7", title="Русская Книга", author="Б",
                                  site="author.today")
        for nid in (en_book, ru_book_id):
            st.set_state(nid, "approved", "ok")
        st.set_stage(ru_book_id, "manual", "hold", "no free copy")
        ru = progress.format_report(progress.snapshot(st, ru_run))
        assert "Русская Книга" in ru and "English Book" not in ru and "manual list" in ru
        assert "waiting to download" not in ru
        en = progress.format_report(progress.snapshot(st, en_run))
        assert "English Book" in en and "Русская Книга" not in en
        assert progress.snapshot(st, language="en")["run"]["id"] == en_run      # latest of each language
        assert progress.snapshot(st, language="ru")["run"]["id"] == ru_run


def test_dashboard_shows_both_languages_when_both_have_runs(tmp_path):
    env = WebEnv(tmp_path)
    with State(env.db) as st:
        st.start_run({"fantasy": 1})
        st.start_run({"fantasy-ru": 1})
    page = env.client.get("/dashboard").text
    assert "English" in page and "Russian" in page and page.count("Latest run") == 2


# the manual cap ----------------------------------------------------------------------------------
def _capped_run(tmp_path, monkeypatch, download, discover=lambda *a, **k: [], sites=None, setup=None, **kw):
    monkeypatch.setattr(russian_sources, "download_russian", download)
    w = RuWorld(tmp_path, [])
    if sites:
        w.cfg.sites = {k: v for k, v in w.cfg.sites.items() if k in sites}
    if setup:
        setup(w)
    reviewer = FakeReviewer()
    try:
        s = runner.run(w.state, w.cfg, {"fantasy-ru": 2}, reviewer, discover_fn=discover,
                       sample_fn=w.sample, hcfg=RU, lock_path=w.lock, **kw)
    finally:
        w.state.close()
    return s, reviewer


def _books(host, numbers):
    return [_host_book(host, i, _DISTINCT_TITLES[i], _DISTINCT_AUTHORS[i]) for i in numbers]


def test_a_free_site_that_keeps_having_no_copy_stops_at_the_manual_cap(tmp_path, monkeypatch):
    def download(*a, **k):
        raise samlib.NoFreeCopy("only a preview fragment")

    s, reviewer = _capped_run(
        tmp_path, monkeypatch, download,
        discover=lambda host, *a, start_page=1, **k:
            _books(host, range(12)) if host == "fb2.top" and start_page == 1 else [])
    assert len(s.manual) == 2 and len(reviewer.reviewed) == 2


def test_a_held_book_does_not_count_itself_against_the_manual_cap(tmp_path, monkeypatch):
    def setup(w):
        w.cfg.download.max_queued_chapters_per_site = 600   # the two books cannot queue together
        for book in _books("author.today", (0, 1)):
            w.state.set_state(adding.store(w.state, book), "approved", "batch answer")

    def download(cfg, row, download_fn, tmp, cache_dir=None, get=None):
        if row["title"] == _DISTINCT_TITLES[0]:
            time.sleep(0.3)
            raise samlib.NoFreeCopy("paid")
        return _save_epub(tmp)

    s, _ = _capped_run(tmp_path, monkeypatch, download, setup=setup)
    assert s.downloaded == [_DISTINCT_TITLES[1]] and s.manual == [_DISTINCT_TITLES[0]]


def test_a_cap_full_only_on_paper_is_waited_out(tmp_path, monkeypatch):
    def download(cfg, row, download_fn, tmp, cache_dir=None, get=None):
        if row["title"] == _DISTINCT_TITLES[0]:
            raise samlib.NoFreeCopy("paid")
        time.sleep(0.3)                  # a free work on the paid site, arriving late
        return _save_epub(tmp)

    s, _ = _capped_run(
        tmp_path, monkeypatch, download, sites={"author.today"}, pages=2,
        discover=lambda host, *a, start_page=1, **k:
            _books(host, range(4) if start_page == 1 else range(10, 13)) if start_page <= 2 else [])
    assert s.quotas == {"fantasy-ru": (2, 2)} and len(s.manual) == 1
