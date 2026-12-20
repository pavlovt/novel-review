"""The Russian flow: language profiles, the author.today listing, samlib.ru lookup and download,
the manual list, and the web run button. No network and no AI: pages and replies are fakes."""
import io
import zipfile
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
import yaml
from fastapi.testclient import TestClient

from novel_review import runner, samlib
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
    def fetch_epub(row, tmp, cache_dir=None):
        if row["title"] == "Хроники Пустоши":
            raise samlib.NoFreeCopy("no complete work called 'Хроники Пустоши' on samlib.ru")
        tmp.mkdir(parents=True, exist_ok=True)
        f = tmp / "b.epub"
        f.write_bytes(_epub())
        return f
    monkeypatch.setattr(runner.samlib, "fetch_epub", fetch_epub)
    rv = FakeReviewer()
    s = ru_world.run({"fantasy-ru": 2}, rv)
    assert s.quotas == {"fantasy-ru": (2, 2)}                 # a manual book counts: the run found it
    assert s.manual == ["Хроники Пустоши"] and "manual list" in s.text()
    inbox = ru_world.state.all_novels("inbox")
    assert [n["title"] for n in inbox] == ["Дракон Севера"] and inbox[0]["file_path"]
    manual = runner.manual_books(ru_world.state)
    assert [n["title"] for n in manual] == ["Хроники Пустоши"] and manual[0]["state"] == "approved"
    # the next run neither searches samlib for it again nor reviews it again
    calls = []
    monkeypatch.setattr(runner.samlib, "fetch_epub", lambda *a, **k: calls.append(a))
    ru_world.run({"fantasy-ru": 3}, rv)
    assert all(a[0]["title"] != "Хроники Пустоши" for a in calls) and rv.reviewed.count("Хроники Пустоши") == 1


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
        self.cfgp, self.started, self.short = cfgp, [], {"fantasy-ru": 1}
        self.client = TestClient(create_app(self.db, cfgp, run_starter=lambda *a: self.started.append(a),
                                            missing=lambda st, rid: self.short))

    def post(self, path, **data):
        return self.client.post(path, content=urlencode(data, doseq=True), headers=H, follow_redirects=True)


def test_run_page_has_a_separate_russian_button(tmp_path):
    env = WebEnv(tmp_path)
    page = env.client.get("/run").text
    assert "Start run" in page and "Start Russian run" in page and "fantasy-ru" in page
    r = env.post("/run/ru", cat=["fantasy-ru"], **{"n_fantasy-ru": 4})
    assert "Russian run started" in r.text
    _, cfg_path, quotas, sites = env.started[-1]
    assert cfg_path.name == "config.ru.yaml" and quotas == {"fantasy-ru": 4} and sites == []
    assert "tick at least one Russian" in env.post("/run/ru").text
    assert "whole number" in env.post("/run/ru", cat=["fantasy"], n_fantasy=2).text   # an English category is refused
    assert len(env.started) == 1


def test_run_page_without_a_russian_config(tmp_path):
    env = WebEnv(tmp_path, with_ru=False)
    page = env.client.get("/run").text
    assert "config.ru.yaml not found" in page and "Start Russian run" not in page
    assert "not found" in env.post("/run/ru", cat=["x"]).text and not env.started


def test_topup_of_a_russian_run_uses_the_russian_config(tmp_path):
    env = WebEnv(tmp_path)
    with State(env.db) as st:
        rid = st.start_run({"fantasy-ru": 2})
    env.post("/run/topup", run_id=rid)
    assert env.started[-1][1].name == "config.ru.yaml" and env.started[-1][2] == {"fantasy-ru": 1}


def test_manual_list_page_and_dismiss(tmp_path):
    env = WebEnv(tmp_path)
    with State(env.db) as st:
        nid = st.add_novel(url="https://author.today/work/9", site="author.today", title="Книга <b>Два</b>",
                           author="Иван Петров")
        st.set_state(nid, "approved", "AI 8.0")
        st.set_stage(nid, "manual", "hold", "no complete work on samlib.ru")
        other = st.add_novel(url="https://author.today/work/10", site="author.today", title="Обычная")
        st.set_state(other, "approved", "AI 8.0")      # approved, but not waiting for a manual download
    page = env.client.get("/manual").text
    assert "Книга &lt;b&gt;Два&lt;/b&gt;" in page and "no complete work" in page and "Обычная" not in page
    assert 'href="/manual"' in env.client.get("/dashboard").text
    assert "dismissed: 1" in env.post("/manual/dismiss", id=[nid, other]).text
    with State(env.db) as st:
        assert st.get_novel(nid)["state"] == "rejected" and st.get_novel(other)["state"] == "approved"
    assert "Nothing waits" in env.client.get("/manual").text
