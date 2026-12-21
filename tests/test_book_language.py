"""One rule for the language of a book (library.book_language) across the library and the web
screens, and the Russian categories in the rejection chat, My rules, the candidates list and Add
URL. No network and no AI: the chat and the URL fetch are fakes."""
from urllib.parse import urlencode

import pytest
import yaml
from fastapi.testclient import TestClient

from novel_review import library
from novel_review.ai_review import ChatTurn, Reviewer
from novel_review.config import load_config
from novel_review.filters import Candidate
from novel_review.state import State
from novel_review.web import create_app
from tests.test_library import make_epub

H = {"content-type": "application/x-www-form-urlencoded"}


class Env:
    """config.yaml (English) and, unless `ru` is None or "broken", config.ru.yaml next to it."""

    def __init__(self, tmp_path, ru="ok", turns=()):
        self.db, self.lib = tmp_path / "t.db", tmp_path / "lib"
        cfgp = tmp_path / "config.yaml"
        cfgp.write_text(yaml.safe_dump({
            "categories": {"fantasy": {"genres": ["Fantasy"]}},
            "sites": {"novelfull.com": {"adapter": "novelfull"}},
            "download": {"library_dir": str(self.lib)}}), encoding="utf-8")
        ru_path = tmp_path / "config.ru.yaml"
        if ru == "ok":
            ru_path.write_text(yaml.safe_dump({
                "language": "ru", "categories": {"fantasy-ru": {"genres": ["Фэнтези"]}},
                "sites": {"author.today": {"adapter": "authortoday"}},
                "download": {"library_dir": str(self.lib)}}), encoding="utf-8")
        elif ru == "broken":
            ru_path.write_text("language: ru\ncategories: [oops\n", encoding="utf-8")
        self.turns, self.asked, self.fetched = list(turns), [], []
        self.client = TestClient(create_app(self.db, cfgp, chatter=self.chatter, fetch=self.fetch))

    def chatter(self, cfg, rules, novel, category, tags, note, transcript, categories):
        self.asked.append({"language": cfg.language, "category": category, "categories": categories})
        return self.turns.pop(0) if self.turns else ChatTurn()

    def fetch(self, cfg, url):
        self.fetched.append((cfg.language, url))
        return Candidate(url=url, title="Added Book", site="x")

    def post(self, path, **data):
        return self.client.post(path, content=urlencode(data, doseq=True), headers=H, follow_redirects=True)

    def book(self, n, site, title, state="inbox", genres=()):
        """A book with a file in the inbox (no batch: its site tells the language)."""
        with State(self.db) as st:
            nid = st.add_novel(url=f"https://{site}/{n}", site=site, title=title, genres=list(genres))
            f = self.lib / "x" / f"b{n}.epub"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"epub")
            st.set_state(nid, state, file_path=str(f))
        return nid


def ru_cfg(tmp_path):
    c = load_config("config.ru.yaml")
    c.download.library_dir = str(tmp_path / "lib")
    return c


# part 1: the language of a book ------------------------------------------------------------------

def test_import_with_a_russian_config_makes_russian_books(tmp_path):
    cfg = ru_cfg(tmp_path)
    src = tmp_path / "old" / "_inbox"
    make_epub(src / "a.epub", "Дракон Севера", "Пётр Иванов")
    make_epub(src / "b.epub", "Хроники Пустоши", "Олег Смирнов")
    with State(tmp_path / "s.db") as st:
        assert library.import_library(st, cfg, tmp_path / "old") == (2, 0)
        a, b = sorted(st.all_novels("inbox"), key=lambda n: n["title"])
        batch = st.get_batch(a["batch_id"])
        assert (batch["language"], batch["folder"]) == ("ru", library.HAND_BATCH) and b["batch_id"] == batch["id"]
        assert library.book_language(st, a) == "ru" and a["site"] == "local"
        shelf = library.create_shelf(st, cfg, "Любимые", "ru")
        assert library.accept(st, cfg, a["id"], shelf).parent == tmp_path / "lib" / "ru" / "Любимые"
        assert library.discard(st, cfg, b["id"]).parent == tmp_path / "lib" / "ru" / "_discarded"


def test_an_imported_russian_book_is_listed_under_russian(tmp_path):
    env = Env(tmp_path)
    make_epub(tmp_path / "old" / "_inbox" / "a.epub", "Imported Tale", "Ann")
    with State(env.db) as st:
        library.import_library(st, ru_cfg(tmp_path), tmp_path / "old")
    assert "Imported Tale" in env.client.get("/inbox?lang=ru").text
    assert "Imported Tale" not in env.client.get("/inbox?lang=en").text


def test_an_imported_book_without_a_batch_goes_by_its_title(tmp_path):
    with State(tmp_path / "s.db") as st:
        ru = st.add_novel(url="file:///D:/old/a.epub", site="local", title="Дракон Севера", author="Пётр")
        en = st.add_novel(url="file:///D:/old/b.epub", site="local", title="Dragon of the North", author="Ann")
        assert library.book_language(st, st.get_novel(ru)) == "ru"
        assert library.book_language(st, st.get_novel(en)) == "en"
        web = st.add_novel(url="https://author.today/work/1", site="author.today", title="Latin Title")
        assert library.book_language(st, st.get_novel(web), [load_config("config.yaml")]) == "ru"


def _cards(page):
    """Card html by book title: the first /novel/ link with text (the cover link has none)."""
    import re
    return {re.search(r'<a href="/novel/\d+">([^<]+)</a>', c).group(1): c
            for c in page.split('<div class="card">')[1:]}


def test_each_inbox_card_offers_the_shelves_of_its_own_language(tmp_path):
    env = Env(tmp_path)
    env.book(1, "novelfull.com", "English Book")
    env.book(2, "author.today", "Русская Книга")
    env.post("/shelves/create", name="Best")
    env.post("/shelves/create", name="Любимые", lang="ru")
    page = env.client.get("/inbox").text
    cards = _cards(page)
    assert "Любимые" in cards["Русская Книга"] and "Best" not in cards["Русская Книга"]
    assert "Best" in cards["English Book"] and "Любимые" not in cards["English Book"]
    bulk = page.split('id="bulk"')[1].split("</form>")[0]
    assert "Best (en)" in bulk and "Любимые (ru)" in bulk            # under All: every shelf, labelled
    ru_bulk = env.client.get("/inbox?lang=ru").text.split('id="bulk"')[1].split("</form>")[0]
    assert "Любимые" in ru_bulk and "Best" not in ru_bulk


def test_a_bulk_accept_onto_a_shelf_of_the_other_language_says_why(tmp_path):
    env = Env(tmp_path)
    en, ru = env.book(1, "novelfull.com", "English Book"), env.book(2, "author.today", "Русская Книга")
    env.post("/shelves/create", name="Любимые", lang="ru")
    with State(env.db) as st:
        shelf = st.shelves("ru")[0]["id"]
    r = env.post("/inbox/action", action="accept", id=[en, ru], shelf=shelf)
    assert r.status_code == 200 and "accept: 1 done" in r.text
    assert "is for ru books, this book is en" in r.text
    with State(env.db) as st:
        assert st.get_novel(ru)["state"] == "inbox" and st.get_novel(en)["state"] == "inbox"
        assert [e["shelf_id"] for e in st.novel_shelves(novel_id=ru)] == [shelf]
        assert st.novel_shelves(novel_id=en) == []


def test_the_detail_page_offers_the_shelves_of_the_book_language(tmp_path):
    env = Env(tmp_path)
    make_epub(tmp_path / "old" / "_inbox" / "a.epub", "Imported Tale", "Ann")
    with State(env.db) as st:
        library.import_library(st, ru_cfg(tmp_path), tmp_path / "old")
        nid = st.all_novels("inbox")[0]["id"]
    env.post("/shelves/create", name="Best")
    env.post("/shelves/create", name="Любимые", lang="ru")
    page = env.client.get(f"/novel/{nid}").text
    assert "Любимые" in page and "Best (en)" not in page


def test_a_batch_whose_books_were_all_discarded_stays_in_the_inbox_bar(tmp_path):
    env = Env(tmp_path)
    nid = env.book(1, "novelfull.com", "Gone Book")
    with State(env.db) as st:
        bid = st.add_batch("en", "", "2026-12-20 winter")
        st.assign_batch(nid, bid)
    env.post("/inbox/action", action="discard", id=[nid])
    page = env.client.get("/inbox").text
    assert "2026-12-20 winter" in page.split("Batch:")[1].split("</p>")[0]
    one = env.client.get(f"/inbox?batch={bid}").text
    assert "<strong>en: 2026-12-20 winter (1)</strong>" in one and "Gone Book" in one


# part 2: Russian categories ------------------------------------------------------------------------

def test_rejecting_a_russian_book_uses_the_russian_config(tmp_path):
    env = Env(tmp_path, turns=[ChatTurn(question="Почему?"), ChatTurn(rule="Нет гаремов.", scope="fantasy-ru")])
    nid = env.book(1, "author.today", "Русская Книга", genres=["Фэнтези"])
    env.post(f"/novel/{nid}/reject", tag="weak prose")
    assert env.asked[0] == {"language": "ru", "category": "fantasy-ru", "categories": ["fantasy-ru"]}
    with State(env.db) as st:
        rid = st.rejection_of(nid)["id"]
        assert st.rejection_of(nid)["category"] == "fantasy-ru"
    page = env.post(f"/rejection/{rid}/answer", text="Гарем").text
    assert env.asked[1]["language"] == "ru"
    assert '<option value="fantasy-ru" selected>fantasy-ru only (Russian)</option>' in page
    assert "rule saved" in env.post(f"/rejection/{rid}/rule", action="save", text="Нет гаремов.",
                                    scope="fantasy-ru").text
    with State(env.db) as st:
        assert st.rules()[0]["scope"] == "fantasy-ru"


def test_an_english_book_is_still_rejected_with_the_english_config(tmp_path):
    env = Env(tmp_path)
    nid = env.book(1, "novelfull.com", "English Book", genres=["Fantasy"])
    env.post(f"/novel/{nid}/reject", tag="weak prose")
    assert env.asked[0] == {"language": "en", "category": "fantasy", "categories": ["fantasy"]}


def test_my_rules_take_a_scope_of_either_language(tmp_path):
    env = Env(tmp_path)
    page = env.client.get("/rules").text
    assert "fantasy only (English)" in page and "fantasy-ru only (Russian)" in page
    assert "rule added" in env.post("/rules/add", text="Нет гаремов", scope="fantasy-ru").text
    with State(env.db) as st:
        rid = st.rules()[0]["id"]
    assert "rule saved" in env.post(f"/rules/{rid}/update", action="save", text="No harems", scope="fantasy").text
    assert "rule saved" in env.post(f"/rules/{rid}/update", action="save", text="Нет", scope="fantasy-ru").text
    with State(env.db) as st:
        assert st.rules()[0]["scope"] == "fantasy-ru"
    assert "write the rule" in env.post("/rules/add", text="x", scope="western").text


@pytest.mark.parametrize("ru", [None, "broken"])
def test_my_rules_without_a_usable_russian_config(tmp_path, ru):
    env = Env(tmp_path, ru=ru)
    page = env.client.get("/rules").text
    assert "fantasy only</option>" in page and "fantasy-ru" not in page
    assert "write the rule" in env.post("/rules/add", text="x", scope="fantasy-ru").text
    assert "rule added" in env.post("/rules/add", text="x", scope="fantasy").text
    nid = env.book(1, "author.today", "Русская Книга", genres=["Фэнтези"])
    env.post(f"/novel/{nid}/reject", tag="weak prose")          # the English config is used, as before
    assert env.asked[0] == {"language": "en", "category": None, "categories": ["fantasy"]}


def test_a_russian_scoped_rule_reaches_the_russian_review():
    rv = Reviewer(None, load_config("config.ru.yaml"), [("fantasy-ru", "Нет гаремов.", False),
                                                        ("fantasy", "No harems.", False)])
    assert "Нет гаремов." in rv.exclusions("fantasy-ru") and "No harems." not in rv.exclusions("fantasy-ru")


@pytest.mark.parametrize("ru", ["ok", None, "broken"])
def test_the_candidates_page_filters_by_the_categories_of_both_languages(tmp_path, ru):
    env = Env(tmp_path, ru=ru)
    with State(env.db) as st:
        st.add_novel(url="https://novelfull.com/a", site="novelfull.com", title="English Book", genres=["Fantasy"])
        st.add_novel(url="https://author.today/work/1", site="author.today", title="Русская Книга",
                     genres=["Фэнтези"])
    page = env.client.get("/").text
    assert '<option value="fantasy"' in page and ('<option value="fantasy-ru"' in page) == (ru == "ok")
    en = env.client.get("/?category=fantasy").text
    assert "English Book" in en and "Русская Книга" not in en
    ru_page = env.client.get("/?category=fantasy-ru").text
    assert "English Book" not in ru_page and ("Русская Книга" in ru_page) == (ru == "ok")


@pytest.mark.parametrize("ru", ["ok", None, "broken"])
def test_add_url_uses_the_config_that_has_the_site(tmp_path, ru):
    env = Env(tmp_path, ru=ru)
    assert "queued #" in env.post("/add", url="https://author.today/work/7").text
    assert "queued #" in env.post("/add", url="https://novelfull.com/b.html").text
    assert "queued #" in env.post("/add", url="https://unknown.example/c").text
    assert env.fetched == [("ru" if ru == "ok" else "en", "https://author.today/work/7"),
                           ("en", "https://novelfull.com/b.html"), ("en", "https://unknown.example/c")]
