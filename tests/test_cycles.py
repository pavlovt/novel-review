"""Cycles of the Russian sites: reading them from each site's own pages, and deciding on, downloading
and updating one as a whole. The pages in fixtures/cycles are cut from the real ones."""
import json
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from novel_review import (
    adding,
    cycle_store,
    cycles,
    favorites,
    library,
    runner,
    russian_sources,
    samlib,
    volumes,
)
from novel_review.cycles import (  # the real one: conftest replaces it in the module
    Cycle,
    Fetched,
    Part,
    find_cycle,
)
from novel_review.discovery import authortoday, ficbook, litmarket, litnet
from novel_review.filters import Candidate
from novel_review.state import State
from tests.test_runner import FakeReviewer
from tests.test_russian import RuWorld, WebEnv, ru_book

PAGES = Path(__file__).parent / "fixtures" / "cycles"


def page(name):
    return (PAGES / name).read_text(encoding="utf-8")


def site(pages):
    """An http_get that serves these pages, and says what was asked."""
    def get(url, headers=None, timeout=60, **kw):
        get.seen.append(url)
        hit = pages.get(url)
        return (200, {}, hit.encode()) if hit is not None else (404, {}, b"")
    get.seen = []
    return get


# --- every site shows its cycles in its own way --------------------------------------------------

def test_author_today_reads_the_numbered_list_only():
    get = site({"https://author.today/work/7": page("authortoday_book.html"),
                "https://author.today/work/series/1433": page("authortoday.html")})
    c = find_cycle("https://author.today/work/7", None, get)
    assert (c.title, c.author, c.url) == ("Звездная Кровь", "Роман Прокофьев", "https://author.today/work/series/1433")
    assert [p.title for p in c.parts] == ["Звездная Кровь", "Звездная Кровь-2. Фригольд", "Звездная Кровь-3. Земли Теней"]
    assert c.parts[0].url == "https://author.today/work/229856"     # no recommended book among them


def test_author_today_long_cycle_goes_on_on_further_pages():
    def listing(n, more=""):
        return ('<h1>Цикл «Длинный»</h1><div class="collection-work-list"><div class="book-row"><div class="book-title">'
                f'<a href="/work/{n}">Том {n}</a></div></div></div>{more}')
    url = "https://author.today/work/series/5"
    get = site({url: listing(1, '<ul class="pagination"><a href="/work/series/5?page=2">2</a></ul>'),
                url + "?page=2": listing(2)})
    assert [p.title for p in find_cycle("https://author.today/work/1", url, get).parts] == ["Том 1", "Том 2"]


def test_litmarket_loads_the_books_as_json():
    url = "https://litmarket.ru/zhanna-mechnikova-p1662649/cycles/severnyy-veter-3"
    data = json.loads(page("litmarket_books.json"))
    data["books"].reverse()                                               # ordered by their number
    data["books"].append({**data["books"][0], "slug": "audio", "name": "Аудио", "ebook": None})
    get = site({url: page("litmarket.html"), url.rsplit("/", 1)[0] + "/books-by-id/33202?page=1": json.dumps(data)})
    c = find_cycle("https://litmarket.ru/books/x", url, get)
    assert (c.title, c.author) == ("Северный ветер", "Жанна Мечникова")
    assert [p.url for p in c.parts] == ["https://litmarket.ru/books/sluzhanka-bezumnogo-knyazya",
                                       "https://litmarket.ru/books/zhena-bezumnogo-knyazya"]


def test_litnet_gives_the_books_at_its_data_address():
    book = "https://litnet.com/ru/book/x-b611509"
    get = site({book: page("litnet_book.html"),
                "https://superapi.litnet.com/v3/cycles/34103?limit=50&offset=0": page("litnet_cycle.json")})
    c = find_cycle(book, "https://litnet.com/ru/mariya-luneva-u244464/novels?sort=cycles", get)
    assert (c.title, c.author, len(c.parts)) == ("Генералы Драконов", "Мария Лунёва", 10)
    assert c.parts[0].title == "Трофей генерала драконов" and c.parts[9].url.endswith("-b611509")
    assert c.url.startswith("https://litnet.com/ru/mariya-luneva-u244464/novels?")
    # a book page without a cycle
    alone = page("litnet_book.html").replace('"cycle": {', '"other": {')
    assert find_cycle(book, None, site({book: alone})) is None


def test_ficbook_and_fanfics_series_pages():
    get = site({"https://ficbook.net/series/22752": page("ficbook.html"),
                "https://fanfics.me/fic88625": page("fanfics_book.html"), "https://fanfics.me/serie2166": page("fanfics.html")})
    c = find_cycle("https://ficbook.net/readfic/1", "https://ficbook.net/series/22752", get)
    assert (c.title, c.author, len(c.parts)) == ("Светлячки", "Anika Frey", 3)
    assert c.parts[1].title == "Светлячки. Реквием по жизни"
    c = find_cycle("https://fanfics.me/fic88625", None, get)              # only the book's page names it
    assert (c.title, c.author) == ("Сыновья Морлы", "Magnus Kervalen")
    assert [p.url for p in c.parts] == ["https://fanfics.me/fic88625", "https://fanfics.me/fic137553"]


def test_fb2_top_lists_the_newest_book_first():
    book = "https://fb2.top/pustoy-kniga-1-869287"
    get = site({book: page("fb2top_book.html"), "https://fb2.top/series/110010": page("fb2top.html")})
    c = find_cycle(book, None, get)
    assert (c.title, c.author) == ("Пустой [Скабер]", "Артемий Скабер")
    assert [p.title for p in c.parts] == ["Пустой I. Книга 1", "Пустой I. Книга 2", "Пустой II. Книга 1"]


def test_no_cycle_or_a_cycle_of_one_book_is_a_single_book():
    get = site({"https://fanfics.me/fic1": '<a href="/serie9">Чужая</a>', "https://ficbook.net/series/5":
                page("ficbook.html").split("</article>")[0] + "</article>"})
    assert find_cycle("https://fanfics.me/fic1", None, get) is None
    assert find_cycle("https://ficbook.net/readfic/1", "https://ficbook.net/series/5", get) is None
    n = len(get.seen)
    assert find_cycle("https://author.today/work/1", "", get) is None and len(get.seen) == n   # its card says so


def test_a_page_that_cannot_be_understood_is_an_error():
    get = site({"https://ficbook.net/series/5": "<h1>Новый вид</h1>"})
    with pytest.raises(cycles.CycleError):
        find_cycle("https://ficbook.net/readfic/1", "https://ficbook.net/series/5", get)


def test_listing_cards_name_the_cycle():
    at = ('<div class="book-row"><div class="book-title"><a href="/work/{0}">Книга</a></div><div class="book-details">{1}'
          "</div></div>")
    html = at.format(1, '<a href="/work/series/24004">Звездная Кровь</a>') + at.format(2, "")
    assert [i.candidate.cycle_url for i in authortoday.parse_listing(html, "https://author.today")] == [
        "https://author.today/work/series/24004", ""]
    html = ('<div class="card"><div class="card-title"><a href="/books/a">А</a></div>'
            '<a href="https://litmarket.ru/x-p1/cycles/y">Y #2</a></div>')
    assert litmarket.parse_listing(html, "https://litmarket.ru")[0].candidate.cycle_url.endswith("/cycles/y")
    html = ('<div class="book-card"><h4 class="book-card__title"><a href="/ru/book/a-b1">А</a></h4>'
            '<a class="book-card__cycle" href="/ru/x-u1/novels?sort=cycles">В ЦИКЛЕ</a></div>')
    assert "sort=cycles" in litnet.parse_listing(html, "https://litnet.com", free_only=False)[0].candidate.cycle_url
    assert ficbook.parse_listing(page("ficbook.html"), "https://ficbook.net")[0].candidate.cycle_url is not None


def test_roman_volume_numbers_are_numbers():
    assert samlib.title_score("Кодекс Охотника. Книга II", "Кодекс Охотника. Книга III") == 0
    assert samlib.title_score("Кодекс Охотника. Книга II", "Кодекс Охотника. Книга 2") == 100
    assert volumes._arabic("xiv") == "14" and volumes._arabic("ix") == "9" and volumes._arabic("mix") == "mix"


# --- a run decides on the whole cycle --------------------------------------------------------------

def epub(path, text="x", title="", chapters=1):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", '<container><rootfiles><rootfile full-path="c.opf"/></rootfiles></container>')
        items = "".join(f'<item id="c{i}" href="chapter_{i}.xhtml" media-type="application/xhtml+xml"/>' for i in range(chapters))
        spine = "".join(f'<itemref idref="c{i}"/>' for i in range(chapters))
        z.writestr("c.opf", '<package xmlns="http://www.idpf.org/2007/opf" xmlns:dc="http://purl.org/dc/elements/1.1/">'
                            f"<metadata><dc:title>{title}</dc:title></metadata><manifest>{items}</manifest>"
                            f"<spine>{spine}</spine></package>")
        for i in range(chapters):
            z.writestr(f"chapter_{i}.xhtml", f"<html><body><p>{text * 50}</p></body></html>")
    return path


TITLES = ["Звездная Кровь", "Звездная Кровь-2. Фригольд", "Звездная Кровь-3. Земли Теней"]


def the_cycle(n=3):
    titles = (TITLES + [f"Звездная Кровь-{i}. Новая" for i in range(4, 9)])[:n]
    return Cycle("https://author.today/work/series/24004", "Звездная Кровь",
                 [Part(t, f"https://author.today/work/{i}", "Роман Прокофьев") for i, t in enumerate(titles, 1)])


def part_card(n):
    p = the_cycle().parts[n - 1]
    return Candidate(url=p.url, title=p.title, author=p.author, genres=["Фэнтези"], status="completed", votes=900 - n,
                     synopsis=f"Книга номер {n} о ковчеге", cycle_url=the_cycle().url)


class CycleWorld(RuWorld):
    def __init__(self, tmp_path, books, monkeypatch, no_copy=(), fails=()):
        super().__init__(tmp_path, books)
        self.sampled, self.fetched, self.no_copy, self.fails = [], [], set(no_copy), set(fails)
        self.cycle = the_cycle()
        monkeypatch.setattr(cycles, "find_cycle", lambda url, link, get=None: self.cycle if link else None)
        monkeypatch.setattr(cycles, "fetch_cycle", lambda url, get=None: self.cycle)
        monkeypatch.setattr(russian_sources, "download_russian", self.download_russian)

    def sample(self, url, first=3, last=1):
        self.sampled.append(url)
        return super().sample(url)

    def download_russian(self, cfg, row, download_fn, tmp, cache_dir=None, get=None):
        self.fetched.append(row["title"])
        if row["title"] in self.no_copy:
            raise samlib.NoFreeCopy("nowhere")
        if row["title"] in self.fails:
            raise samlib.SamlibError("HTTP 500")
        return epub(tmp / "b.epub", title=row["title"])

    def row(self):
        rows = [n for n in self.state.all_novels() if n["cycle"]]
        assert len(rows) == 1
        return rows[0]


@pytest.fixture
def make(tmp_path, monkeypatch):
    worlds = []

    def build(books=None, **kw):
        worlds.append(CycleWorld(tmp_path, books or [part_card(2), part_card(1), part_card(3)], monkeypatch, **kw))
        return worlds[-1]
    yield build
    for w in worlds:
        w.state.close()


def test_a_cycle_is_reviewed_counted_and_downloaded_once(make):
    w = make()
    rv = FakeReviewer()
    s = w.run({"fantasy-ru": 1}, rv)
    row = w.row()
    assert s.quotas == {"fantasy-ru": (1, 1)} and row["state"] == "inbox"
    assert rv.reviewed == ["Звездная Кровь"] and set(w.sampled) == {"https://author.today/work/1"}
    folder = Path(row["file_path"])
    assert sorted(p.name for p in folder.iterdir()) == [f"{i:02d} - {t}.epub" for i, t in enumerate(TITLES, 1)]
    assert folder.name == "Звездная Кровь - Роман Прокофьев"
    singles = [n for n in w.state.all_novels() if not n["cycle"]]
    assert all(n["state"] == "rejected" and f"(#{row['id']})" in n["reason"] for n in singles)
    # nothing of it is taken up again
    w.run({"fantasy-ru": 1}, rv)
    assert len(rv.reviewed) == 1 and len(w.fetched) == 3


def test_a_rejected_cycle_rejects_every_book_of_it(make):
    w = make()
    rv = FakeReviewer(reject=["Звездная Кровь"])
    w.run({"fantasy-ru": 2}, rv)
    assert w.row()["state"] == "rejected" and rv.reviewed == ["Звездная Кровь"] and not w.fetched
    assert not [n for n in w.state.all_novels() if n["state"] != "rejected"]


def test_without_a_free_first_book_the_cycle_is_one_entry_of_the_manual_list(make):
    w = make(no_copy=[TITLES[0]])
    w.run({"fantasy-ru": 1}, FakeReviewer())
    assert w.fetched == [TITLES[0]]                       # the other books are not even looked for
    assert [n["id"] for n in runner.manual_books(w.state)] == [w.row()["id"]] and not w.row()["file_path"]


def test_a_later_book_without_a_free_copy_is_noted(make):
    w = make(no_copy=[TITLES[1]], fails=[TITLES[2]])
    s = w.run({"fantasy-ru": 1}, FakeReviewer())
    assert s.quotas == {"fantasy-ru": (1, 1)} and w.fetched == [*TITLES, TITLES[2]]     # one that failed is tried twice
    parts = w.state.cycle_parts(w.row()["id"])
    assert parts[0]["file_name"] and "no free copy" in parts[1]["note"] and parts[2]["note"].startswith("failed: ")


def test_books_you_already_have_stay_as_they_are(make):
    w = make()
    nid = adding.store(w.state, part_card(2))
    w.state.set_state(nid, "read")
    w.run({"fantasy-ru": 1}, FakeReviewer())
    assert w.state.get_novel(nid)["state"] == "read" and w.fetched == [TITLES[0], TITLES[2]]
    assert w.state.cycle_parts(w.row()["id"])[1]["own_id"] == nid


def test_a_cycle_whose_first_book_was_rejected_before_is_rejected(make):
    w = make()
    nid = adding.store(w.state, part_card(1))
    w.state.set_state(nid, "rejected", "reject by user", by_user=True)
    rv = FakeReviewer()
    w.run({"fantasy-ru": 1}, rv)
    assert w.row()["state"] == "rejected" and "first book" in w.row()["reason"] and not rv.reviewed


def test_a_cycle_that_cannot_be_read_does_not_let_its_books_be_judged_alone(make, monkeypatch):
    w = make()

    def broken(url, link, get=None):
        raise samlib.SamlibError("HTTP 500")
    monkeypatch.setattr(cycles, "find_cycle", broken)
    rv = FakeReviewer()
    w.run({"fantasy-ru": 1}, rv)
    assert not rv.reviewed and all(w.state.get_stage(n["id"], "error") for n in w.state.all_novels("candidate"))


def test_a_copy_on_another_site_is_a_duplicate_of_the_cycle(make):
    other = Candidate(url="https://ficbook.net/readfic/9", title=TITLES[2], author="Роман Прокофьев",
                      genres=["Фэнтези"], status="completed", votes=1, synopsis="Копия", cycle_url="")
    w = make([part_card(1), other, ru_book("Дракон Севера", "Пётр Иванов")])
    w.run({"fantasy-ru": 2}, FakeReviewer())
    copy = w.state.find_by_url("ficbook.net/readfic/9")
    assert copy["state"] == "rejected" and copy["reason"].startswith(f"duplicate of #{w.row()['id']}")


def test_a_worker_reports_the_book_it_is_at_and_stops_between_books(make, tmp_path):
    w = make()
    row = {**w.state.get_novel(cycle_store.store(w.state, w.cfg, w.cycle, part_card(1))["id"])}
    ctrl, at = runner.RunControl("ru"), []
    real = ctrl.set_cycle_progress

    def progress(nid, i, of, title):
        real(nid, i, of, title)
        at.append(ctrl.snapshot()["cycle_progress"][nid])
        if i == 2:
            ctrl.stop()
    ctrl.set_cycle_progress = progress
    with pytest.raises(runner.RunStopped):
        runner._download_worker(w.cfg, runner.with_parts(w.state, row), None, tmp_path / "t", threading.Event(), ctrl)
    assert [a[:2] for a in at] == [(1, 3), (2, 3)] and w.fetched == TITLES[:2]
    assert not ctrl.snapshot()["cycle_progress"]


# --- the library treats the folder as one book ----------------------------------------------------

def stored(w):
    w.run({"fantasy-ru": 1}, FakeReviewer())
    return w.row()["id"]


def test_the_folder_moves_as_a_whole(make):
    w = make()
    nid = stored(w)
    path = library.mark_read(w.state, w.cfg, nid)
    assert path.parent.name == "_read" and len(list(path.glob("*.epub"))) == 3
    path = library.undo_read(w.state, w.cfg, nid)
    batch = w.state.get_batch(w.row()["batch_id"])
    library.rename_batch(w.state, w.cfg, batch["id"], "новое имя")
    assert Path(w.row()["file_path"]).parent.name == "новое имя" and Path(w.row()["file_path"]).is_dir()
    path = library.discard(w.state, w.cfg, nid)
    (path / "my notes.txt").write_text("keep", encoding="utf-8")
    assert library.delete_discarded(w.state, w.cfg) == 1
    assert [p.name for p in path.iterdir()] == ["my notes.txt"] and w.row()["file_path"] is None


def test_only_a_cycles_own_folder_is_accepted(make):
    w = make()
    nid = stored(w)
    row = w.row()
    batch_folder = str(Path(row["file_path"]).parent)
    for bad in (batch_folder, w.cfg.download.library_dir, str(Path(w.cfg.download.library_dir).parent), ""):
        with pytest.raises(library.LibraryError):
            library.check_library_file(w.cfg, {**row, "file_path": bad})
    w.state.set_state(nid, "discarded", file_path=batch_folder)
    with pytest.raises(library.LibraryError):
        library.delete_discarded(w.state, w.cfg)
    assert len(list(Path(row["file_path"]).glob("*.epub"))) == 3


def test_import_library_knows_the_books_of_cycles(make, tmp_path):
    w = make(no_copy=[TITLES[1]])
    nid = stored(w)
    epub(tmp_path / "mine" / "a.epub", title=TITLES[1])
    epub(tmp_path / "mine" / "b.epub", title=TITLES[2])
    for f in (tmp_path / "mine").iterdir():       # the author has to match as well
        with zipfile.ZipFile(f) as z:
            title = TITLES[1] if f.name == "a.epub" else TITLES[2]
            assert title in z.read("c.opf").decode()
        with zipfile.ZipFile(f, "w") as z:
            z.writestr("META-INF/container.xml", '<container><rootfile full-path="c.opf"/></container>')
            z.writestr("c.opf", '<package xmlns:dc="http://purl.org/dc/elements/1.1/">'
                                f"<dc:title>{title}</dc:title><dc:creator>Роман Прокофьев</dc:creator></package>")
    assert library.import_library(w.state, w.cfg, tmp_path / "mine") == (1, 1)
    assert w.state.cycle_parts(nid)[1]["file_name"].startswith("02 - ") and (tmp_path / "mine" / "a.epub").is_file()
    assert library.import_library(w.state, w.cfg, w.cfg.download.library_dir)[0] == 0


# --- new books of a cycle you have -----------------------------------------------------------------

def test_check_downloads_the_new_books_of_a_cycle(make, tmp_path):
    w = make()
    nid = stored(w)
    w.cycle = the_cycle(5)
    w.fetched.clear()
    job = favorites.Job("check", 0.0)
    favorites.check_all(job, tmp_path / "s.db", {"ru": w.cfg}, count_fn=lambda c, r: 1)
    assert w.fetched == ["Звездная Кровь-4. Новая", "Звездная Кровь-5. Новая"] and job.done == job.total == 1
    assert "2 of 2 books downloaded" in job.messages[0][1]
    assert w.row()["cycle"] == 5 and len(list(Path(w.row()["file_path"]).glob("*.epub"))) == 5
    assert favorites.update_cycle(w.state, {"ru": w.cfg}, nid, lambda c, r: 1) == "no new books"


def test_check_leaves_new_books_for_later_while_a_run_is_going(make, tmp_path, monkeypatch):
    w = make()
    nid = stored(w)
    w.cycle = the_cycle(4)

    def locked(path):
        raise runner.RunLocked("busy")
    with monkeypatch.context() as m:
        m.setattr(runner, "_acquire", locked)
        job = favorites.Job("check", 0.0)
        favorites.check_all(job, tmp_path / "s.db", {"ru": w.cfg}, count_fn=lambda c, r: 1)
    assert "a run is going" in job.messages[0][1]
    assert [p["number"] for p in cycle_store.untried(w.state.cycle_parts(nid))] == [4]
    favorites.update_cycle(w.state, {"ru": w.cfg}, nid, lambda c, r: 1)
    assert not cycle_store.missing(w.state.cycle_parts(nid))


def test_check_fetches_new_chapters_of_the_latest_book_only_when_longer(make, monkeypatch):
    w = make()
    nid = stored(w)
    file = Path(w.row()["file_path"]) / w.state.cycle_parts(nid)[2]["file_name"]
    before = file.read_bytes()
    said = favorites.update_cycle(w.state, {"ru": w.cfg}, nid, lambda c, r: 9)
    assert said == "no new books"                          # the new download holds no more text: the file stays
    assert file.read_bytes() == before
    monkeypatch.setattr(russian_sources, "download_russian",
                        lambda cfg, row, fn, tmp, cache=None, get=None: epub(tmp / "b.epub", "longer ", chapters=9))
    said = favorites.update_cycle(w.state, {"ru": w.cfg}, nid, lambda c, r: 12)
    assert "new chapters of" in said and w.state.cycle_parts(nid)[2]["chapters"] == 12
    assert file.stat().st_size > len(before)


def test_books_without_a_copy_are_retried_only_when_you_ask(make):
    w = make(no_copy=[TITLES[1]])
    nid = stored(w)
    w.fetched.clear()
    favorites.update_cycle(w.state, {"ru": w.cfg}, nid, lambda c, r: 1)
    assert not w.fetched
    w.no_copy.clear()
    favorites.update_cycle(w.state, {"ru": w.cfg}, nid, lambda c, r: 1, all_missing=True)
    assert w.fetched == [TITLES[1]] and not cycle_store.missing(w.state.cycle_parts(nid))


# --- files you upload -------------------------------------------------------------------------------

def test_files_are_matched_by_title_or_number():
    parts = [{"title": t, "url": str(i), "number": i} for i, t in enumerate(TITLES, 1)]
    names = [["", "Прокофьев Р. - Звездная Кровь-3. Земли Теней"], ["Звездная Кровь 2", "file"], ["", "01"], ["Другая книга", "zzz"]]
    assert cycles.match_files(names, parts, "Звездная Кровь") == {0: "3", 1: "2", 2: "1"}
    romans = [{"title": f"Кодекс. Книга {r}", "url": r, "number": i} for i, r in enumerate(["I", "II", "III"], 1)]
    assert cycles.match_files([["", "Кодекс. Книга III"], ["", "Кодекс. Книга II"]], romans, "Кодекс") == {0: "III", 1: "II"}


@pytest.fixture
def web(tmp_path):
    env = WebEnv(tmp_path)
    cfg = SimpleNamespace(sites={}, dedup=SimpleNamespace(fuzzy_title_min=92, ask_from=80))
    with State(env.db) as st:
        env.nid = cycle_store.store(st, cfg, the_cycle(), part_card(1))["id"]
        st.set_state(env.nid, "approved")
        st.set_stage(env.nid, "manual", "hold", "book 1 of the cycle: no free copy")
    return env


def upload(env, *files):
    return env.client.post(f"/novel/{env.nid}/import", data={"batch_id": "hand"}, headers={"host": "testserver"},
                           files=[("file", (f.name, f.read_bytes(), "application/epub+zip")) for f in files])


def test_many_books_are_uploaded_for_a_cycle_at_once(web, tmp_path):
    page = web.client.get("/manual").text
    assert "cycle, 3 books" in page and "https://author.today/work/series/24004" in page
    assert "multiple" in web.client.get(f"/novel/{web.nid}").text
    bad = tmp_path / "up" / "note.epub"
    a, b = epub(tmp_path / "up" / "1.epub"), epub(tmp_path / "up" / "x.epub", title="Звездная Кровь-3. Земли Теней")
    odd = epub(tmp_path / "up" / "Рассказ.epub", title="Рассказ со стороны")
    bad.write_text("no book", encoding="utf-8")
    text = upload(web, a, b, odd, bad).text
    assert "imported 3 books" in text and "Рассказ" in text and "note.epub" in text
    with State(web.db) as st:
        row = st.get_novel(web.nid)
        assert row["state"] == "inbox" and not st.get_stage(web.nid, "manual")
        assert sorted(p.name for p in Path(row["file_path"]).iterdir()) == [
            "01 - Звездная Кровь.epub", "03 - Звездная Кровь-3. Земли Теней.epub", "Рассказ.epub"]
    # the missing one: listed, uploaded later into the same folder
    assert "1 of 3" in web.client.get("/manual").text
    upload(web, epub(tmp_path / "up" / "02 - Фригольд.epub"))
    assert "Cycles with missing books" not in web.client.get("/manual").text
    with State(web.db) as st:
        assert len(list(Path(st.get_novel(web.nid)["file_path"]).iterdir())) == 4
    assert web.client.get("/inbox").status_code == web.client.get("/favorites").status_code == 200


def test_missing_books_can_be_dismissed(web, tmp_path):
    upload(web, epub(tmp_path / "up" / "1.epub"))
    web.post("/manual/dismiss-missing", id=web.nid)
    assert "Cycles with missing books" not in web.client.get("/manual").text
    with State(web.db) as st:
        assert not cycle_store.missing(st.cycle_parts(web.nid))


def test_a_failed_filing_leaves_nothing_half_done(web, tmp_path, monkeypatch):
    with State(web.db) as st:
        cfg = SimpleNamespace(download=SimpleNamespace(library_dir=str(tmp_path / "lib")), language="ru", sites={},
                              off_sites={}, categories={})
        parts = st.cycle_parts(web.nid)
        files = {parts[0]["url"]: epub(tmp_path / "1.epub"), parts[1]["url"]: tmp_path / "gone.epub"}
        with pytest.raises(OSError):
            library.add_cycle_files(st, cfg, web.nid, Fetched(files))
        assert st.get_novel(web.nid)["state"] == "approved" and not any(p["file_name"] for p in st.cycle_parts(web.nid))
    assert not list((tmp_path / "lib").rglob("*.epub"))


def test_add_url_takes_the_page_of_a_cycle(make):
    w = make()
    nid, c = adding.queue_url(w.state, w.cfg, "https://author.today/work/series/24004", lambda cfg, url: part_card(1))
    assert c.title == "Звездная Кровь" and w.state.get_novel(nid)["cycle"] == 3
    assert not cycles.is_cycle_url("https://author.today/work/24004")


def test_a_read_cycle_without_files_is_downloaded_with_its_progress(make):
    from novel_review import read_downloads
    w, at = make(), []
    nid = cycle_store.store(w.state, w.cfg, w.cycle, part_card(1))["id"]
    w.state.set_state(nid, "read")
    read_downloads.download_read(w.state, {"ru": w.cfg}, nid, step=lambda i, of, title: at.append((i, of)))
    assert at == [(1, 3), (2, 3), (3, 3)] and w.row()["state"] == "read"
    assert len(list(Path(w.row()["file_path"]).glob("*.epub"))) == 3


@pytest.mark.parametrize("price,whole", [(0, True), (None, True), (199, False)])
def test_the_fragment_of_a_paid_litmarket_book_is_not_a_book(tmp_path, price, whole):
    blocks = [{"chunk": {"type": "chapter", "mods": [{"text": "Глава 1"}]}},
              {"chunk": {"type": "unstyled", "mods": [{"text": "Текст главы. " * 40}]}}]
    url = "https://litmarket.ru/books/kniga"
    get = site({url: "<h1>Книга</h1>", "https://litmarket.ru/reader/kniga": "<html></html>",
                "https://litmarket.ru/reader/data/kniga": json.dumps({"book": {
                    "ebookId": 5, "bookName": "Книга", "price": price, "ebookIsBought": False}}),
                "https://litmarket.ru/reader/blocks/5": json.dumps(blocks)})
    if whole:
        assert russian_sources.download_litmarket(url, tmp_path, "Книга", "Автор", get=get).is_file()
    else:
        with pytest.raises(samlib.NoFreeCopy, match="paid"):
            russian_sources.download_litmarket(url, tmp_path, "Книга", "Автор", get=get)
        assert russian_sources._litmarket_reader_data(url, get)[2]      # its chapters can still be sampled


def test_a_free_author_today_work_that_failed_to_download_is_tried_again(tmp_path, monkeypatch):
    cfg = SimpleNamespace(sites={}, download=SimpleNamespace(library_dir=str(tmp_path)))
    monkeypatch.setattr(russian_sources, "author_today_details", lambda url, get=None: {})
    monkeypatch.setattr(russian_sources, "author_today_is_free", lambda details: True)

    def nowhere(*a, **k):
        raise samlib.NoFreeCopy("nowhere")
    monkeypatch.setattr(russian_sources, "fetch_free_epub", nowhere)

    def broken(url, out, rate_limit=None):
        raise RuntimeError("HTTP 500")
    with pytest.raises(samlib.SamlibError, match="HTTP 500") as e:
        russian_sources.download_russian(cfg, {"url": "author.today/work/1", "title": "А", "author": "Б"}, broken, tmp_path)
    assert not isinstance(e.value, samlib.NoFreeCopy)


def test_the_dashboard_names_the_book_being_downloaded(make, monkeypatch):
    from novel_review import progress
    w = make()
    nid = cycle_store.store(w.state, w.cfg, w.cycle, part_card(1))["id"]
    w.state.set_state(nid, "approved")
    rid = w.state.start_run({"fantasy-ru": 1})
    ctrl = runner.RunControl("ru")
    ctrl.mark_download_started(nid)
    ctrl.set_cycle_progress(nid, 2, 3, TITLES[1])
    monkeypatch.setattr(runner, "live_info", lambda run_id: ctrl.snapshot())
    book = next(b for b in progress.snapshot(w.state, rid, cfgs=[w.cfg])["active"] if b["id"] == nid)
    assert (book["download_label"], book["download_title"], book["cycle"]) == ("Downloading book 2 of 3", TITLES[1], 3)


AUDIO_CYCLE = "https://litmarket.ru/x-p1/cycles/y"


def audio_cycle(slug):
    """A litmarket cycle that has audiobooks only."""
    data = json.loads(page("litmarket_books.json"))
    data["books"] = [{**data["books"][0], "slug": slug, "name": "Три прыжка", "ebook": None, "audio": {"price": 0}}]
    return site({AUDIO_CYCLE: page("litmarket.html"),
                 AUDIO_CYCLE.rsplit("/", 1)[0] + "/books-by-id/33202?page=1": json.dumps(data)})


@pytest.mark.parametrize("listed", [True, False])
def test_an_audiobook_in_a_cycle_without_text_is_set_aside(tmp_path, monkeypatch, listed):
    get = audio_cycle("tri" if listed else "drugaya")
    monkeypatch.setattr(cycles, "find_cycle", lambda url, link, g=None: find_cycle(url, link, get))
    book = Candidate(url="https://litmarket.ru/books/tri", title="Три прыжка", author="Юрий Мако", genres=["Фэнтези"],
                     status="completed", votes=500, synopsis="История о трёх прыжках богомола и его друзьях.",
                     cycle_url=AUDIO_CYCLE)
    w, rv = RuWorld(tmp_path, [book]), FakeReviewer(reject=["Три прыжка"])   # nothing is downloaded
    w.run({"fantasy-ru": 1}, rv)
    row = w.state.find_by_url("litmarket.ru/books/tri")
    assert not w.state.get_stage(row["id"], "error")
    if listed:
        assert row["state"] == "rejected" and "audiobook" in row["reason"] and not rv.reviewed
    else:                       # it has text, so it stands alone
        assert rv.reviewed == ["Три прыжка"]
    w.state.close()
