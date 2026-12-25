"""Favorites: the migration from shelves, the categories, the warning before a favorite is
deleted, the check for new chapters and the download of them."""
import sqlite3
import threading
import zipfile
from pathlib import Path
from urllib.parse import urlencode

import pytest
import yaml
from fastapi.testclient import TestClient

from novel_review import favorites, library, runner
from novel_review.config import load_config
from novel_review.library import FavoriteBook, LibraryError
from novel_review.state import MIGRATIONS, SCHEMA, State
from novel_review.web import create_app

H = {"content-type": "application/x-www-form-urlencoded"}


def epub(path: Path, chapters: int, mark: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for i in range(1, chapters + 1):
            z.writestr(f"OEBPS/chapter_{i:05}.xhtml", f"<p>{mark}{i}</p>")
    return path


def count(path) -> int:
    with zipfile.ZipFile(path) as z:
        return len(z.namelist())


class Source:
    """A fake source: what each book (by title) lists, or the error it gives, and the number of
    chapters a download of it delivers."""

    def __init__(self):
        self.listed, self.delivers, self.gate = {}, {}, None

    def count(self, cfg, row):
        if self.gate:
            assert self.gate.wait(10)
        value = self.listed[row["title"]]
        if isinstance(value, Exception):
            raise value
        return value

    def download(self, url, out_dir, **kw):
        title = url.rsplit("/", 1)[1]
        return epub(Path(out_dir) / "new.epub", self.delivers[title], "new")


class Env:
    def __init__(self, tmp_path):
        self.lib = tmp_path / "lib"
        self.db = tmp_path / "t.db"
        self.cfgp = tmp_path / "config.yaml"
        self.cfgp.write_text(yaml.safe_dump({
            "categories": {"fantasy": {"genres": ["fantasy"]}},
            "download": {"library_dir": str(self.lib)},
            "default_quota": {"fantasy": 3},
        }), encoding="utf-8")
        self.source, self.opened = Source(), []
        self.app = create_app(self.db, self.cfgp, opener=self.opened.append,
                              source_count=self.source.count, book_download=self.source.download)
        self.client = TestClient(self.app)

    def post(self, path, **data):
        return self.client.post(path, content=urlencode(data, doseq=True), headers=H)

    def book(self, title, *, listed=10, in_file=10, state="inbox", favorite=True):
        with State(self.db) as st:
            nid = st.add_novel(url=f"https://x.com/{title}", site="x.com", title=title, chapters=listed)
            path = None
            if in_file is not None:
                path = epub(self.lib / "en" / ("_read" if state == "read" else "_inbox") / f"{title}.epub",
                            in_file)
            st.set_state(nid, state, file_path=str(path) if path else None)
            if favorite:
                library.add_favorite(st, nid)
        return nid, path

    def finish(self):
        self.app.state.jobs.job.thread.join(10)
        assert not self.app.state.jobs.running()
        return self.app.state.jobs.job

    def check(self):
        self.post("/favorites/check")
        return self.finish()

    def update(self, *ids):
        self.post("/favorites/update", id=list(ids))
        return self.finish()

    def novel(self, nid):
        with State(self.db) as st:
            return st.get_novel(nid)

    def state_of(self, nid):
        with State(self.db) as st:
            book = next(b for b in st.favorites() if b["id"] == nid)
        return favorites.status(book)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(favorites, "_sleep", lambda s: None)
    return Env(tmp_path)


# the migration from shelves -----------------------------------------------------------------
def old_database(path, version):
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    for i, step in enumerate(MIGRATIONS[:version], 1):
        db.executescript(step + f"PRAGMA user_version={i};")
    db.execute("INSERT INTO shelves (id, name) VALUES (1, 'Best'), (2, 'Funny')")
    for nid, state, shelf in ((1, "inbox", None), (2, "shelved", 1), (3, "discarded", None),
                              (4, "shelved", None)):
        db.execute("INSERT INTO novels (id, url, site, title, state, shelf_id, file_path, created, updated)"
                   " VALUES (?,?,'x.com',?,?,?,?, 't', 't')",
                   (nid, f"x.com/{nid}", f"Book {nid}", state, shelf, f"/lib/{nid}.epub"))
    return db


def test_shelves_become_categories_and_their_books_favorites(tmp_path):
    db = old_database(tmp_path / "v8.db", 8)
    db.executemany("INSERT INTO novel_shelves VALUES (?,?,'/lib/copy.epub','2026-01-01')",
                   [(1, 1), (1, 2), (2, 1), (3, 2)])   # 3 is discarded: a leftover copy
    db.commit()
    db.close()
    with State(tmp_path / "v8.db") as st:
        best, funny = (next(c["id"] for c in st.categories() if c["name"] == n) for n in ("Best", "Funny"))
        assert st.favorite_ids() == {1, 2}
        assert st.categories_by_novel() == {1: {best, funny}, 2: {best}}
        states = {n["id"]: (n["state"], n["file_path"]) for n in st.all_novels()}
        assert states[2] == ("inbox", "/lib/2.epub") and states[4][0] == "inbox"
        assert states[3][0] == "discarded"
    with State(tmp_path / "v8.db") as st:   # opening again repeats nothing
        assert len(st.categories()) == 2


def test_a_database_from_before_many_shelves_per_book_migrates_too(tmp_path):
    db = old_database(tmp_path / "v7.db", 7)
    db.commit()
    db.close()
    with State(tmp_path / "v7.db") as st:
        assert st.db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert st.favorite_ids() == {2} and len(st.categories()) == 2


def test_a_migration_step_that_fails_leaves_nothing_behind(tmp_path, monkeypatch):
    old_database(tmp_path / "v8.db", 8).close()
    from novel_review import state as state_module
    monkeypatch.setattr(state_module, "MIGRATIONS",
                        [*MIGRATIONS[:8], MIGRATIONS[8] + " INSERT INTO no_such_table VALUES (1);"])
    with pytest.raises(sqlite3.OperationalError):
        State(tmp_path / "v8.db")
    monkeypatch.undo()
    with State(tmp_path / "v8.db") as st:   # the whole step runs again
        assert st.db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)


# categories ----------------------------------------------------------------------------------
def test_categories_have_two_levels_and_a_book_can_be_in_several(env):
    nid, _ = env.book("Tale")
    env.post("/categories/create", name="Фэнтези")
    env.post("/categories/create", name="Sci-fi")
    with State(env.db) as st:
        ids = {c["name"]: c["id"] for c in st.categories()}
    env.post("/categories/create", name="Isekai", parent=ids["Фэнтези"])
    with State(env.db) as st:
        sub = next(c["id"] for c in st.categories() if c["name"] == "Isekai")
        with pytest.raises(LibraryError, match="already exists"):
            library.create_category(st, "  фэнтези ")
        with pytest.raises(LibraryError, match="subcategories of its own"):
            library.create_category(st, "Deeper", sub)
        assert library.create_category(st, "Isekai", ids["Sci-fi"])   # same name, another parent
    env.post("/favorites/categories", id=nid, category=[sub, ids["Sci-fi"]])
    with State(env.db) as st:
        assert st.categories_by_novel() == {nid: {sub, ids["Sci-fi"]}}
    for chosen in (ids["Фэнтези"], sub, ids["Sci-fi"]):     # a category shows its subcategories' books
        assert "Tale.epub" not in env.client.get(f"/favorites?category={chosen}").text
        assert ">Tale</a>" in env.client.get(f"/favorites?category={chosen}").text
    assert ">Tale</a>" not in env.client.get("/favorites?category=none").text

    env.post(f"/categories/{ids['Фэнтези']}/rename", name="Fantasy")
    asked = env.post(f"/categories/{ids['Фэнтези']}/delete").text
    assert "stays a favorite" in asked and "Isekai" in asked
    env.post(f"/categories/{ids['Фэнтези']}/delete", confirm="yes")
    with State(env.db) as st:
        assert {c["name"] for c in st.categories()} == {"Sci-fi", "Isekai"}
        assert st.categories_by_novel() == {nid: {ids["Sci-fi"]}} and st.favorite_ids() == {nid}


# deleting a favorite -------------------------------------------------------------------------
def test_deleting_a_favorite_asks_first(env):
    fav, fav_file = env.book("Loved")
    other, other_file = env.book("Other", favorite=False)
    r = env.post("/inbox/action", action="discard", id=[fav, other])
    assert "Delete this favorite book?" in r.text and "Loved" in r.text
    assert fav_file.is_file() and other_file.is_file()      # nothing is deleted before the yes
    assert env.novel(other)["state"] == "inbox"
    env.post("/inbox/action", action="discard", id=[fav, other], drop_favorite="yes")
    assert env.novel(fav)["state"] == env.novel(other)["state"] == "discarded"
    with State(env.db) as st:
        assert st.favorite_ids() == set()
    env.post("/inbox/action", action="undo", id=fav)
    with State(env.db) as st:
        assert st.favorite_ids() == set()                   # undo does not bring the mark back


def test_the_library_refuses_to_delete_a_favorite_without_the_yes(env):
    fav, path = env.book("Loved", state="read")
    cfg = load_config(env.cfgp)
    with State(env.db) as st:
        with pytest.raises(FavoriteBook):
            library.discard(st, cfg, fav)
        with pytest.raises(FavoriteBook):
            library.reject(st, cfg, fav, ["weak prose"], "")
    assert path.is_file() and env.novel(fav)["state"] == "read"


def test_rejecting_a_favorite_needs_the_tick(env):
    fav, path = env.book("Loved")
    assert "drop_favorite" in env.client.get(f"/novel/{fav}/reject").text
    r = env.post(f"/novel/{fav}/reject", note="dull")
    assert "is in Favorites" in r.text and path.is_file()


def test_calling_a_favorite_a_duplicate_does_not_delete_it(env):
    env.book("First", favorite=False)
    second, path = env.book("Second")
    with State(env.db) as st:
        st.link_duplicates(second, second - 1, "possible", 90)
    r = env.post("/duplicates/resolve", a=second - 1, b=second, answer="same")
    assert "is in Favorites" in r.text and path.is_file()


def test_a_fileless_favorite_cannot_be_sent_back_to_review(env):
    nid, _ = env.book("Gone", in_file=None, state="read")
    assert env.client.post(f"/novel/{nid}/action", content="action=unread", headers=H).status_code == 400


# the check -----------------------------------------------------------------------------------
def test_the_check_reports_each_book_and_changes_no_count(env):
    new, _ = env.book("New")
    same, _ = env.book("Same")
    fewer, _ = env.book("Fewer")
    dead, _ = env.book("Dead")
    env.source.listed = {"New": 13, "Same": 10, "Fewer": 8, "Dead": OSError("site is down")}
    job = env.check()
    assert (job.done, job.total) == (4, 4)
    assert env.state_of(new) == ("new", 3) and env.state_of(same) == ("current", 0)
    assert env.state_of(fewer) == ("fewer", None) and env.state_of(dead) == ("error", None)
    assert all(env.novel(i)["chapters"] == 10 for i in (new, same, fewer, dead))
    page = env.client.get("/favorites").text
    assert "+3" in page and "site is down" in page and "Download all new chapters" in page


def test_a_book_of_unknown_count_is_counted_from_the_first_check(env):
    nid, _ = env.book("Unknown", listed=None)
    env.source.listed = {"Unknown": 40}
    env.check()
    assert env.state_of(nid) == ("unknown", None) and "the site lists 40" in env.client.get("/favorites").text
    env.source.listed = {"Unknown": 42}
    env.check()
    assert env.state_of(nid) == ("new", 2) and env.novel(nid)["chapters"] is None


def test_chapters_already_in_the_file_are_not_reported_as_new(env):
    """The count saved with a book can be older than its download (a novelfull listing read days
    before): the chapter numbers in the file settle what is already there."""
    with State(env.db) as st:
        nid = st.add_novel(url="novelfull.com/a.html", site="novelfull.com", title="Ahead", chapters=590)
        path = env.lib / "en" / "_inbox" / "ahead.epub"
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as z:
            for i, number in enumerate((591, 592), 1):
                z.writestr(f"EPUB/chapter_{i:05}.xhtml", f"<h1>Chapter {number}: a &amp; b</h1><p>x</p>")
        st.set_state(nid, "inbox", file_path=str(path))
        library.add_favorite(st, nid)
    env.source.listed = {"Ahead": 601}
    env.check()
    assert env.novel(nid)["chapters"] == 592 and env.state_of(nid) == ("new", 9)


def test_a_failure_is_reported_in_one_short_line(env):
    nid, _ = env.book("Cert")
    env.source.listed = {"Cert": OSError("gave up; transport failure (CertificateVerifyError) [retry " * 20)}
    env.check()
    assert "certificate is not accepted" in env.client.get("/favorites").text


def test_only_one_job_at_a_time_and_the_app_knows_it_is_busy(env):
    env.book("Slow")
    env.source.listed, env.source.gate = {"Slow": 10}, threading.Event()
    env.post("/favorites/check")
    assert env.client.get("/run-active").json() == {"active": True}
    assert "going already" in env.post("/favorites/check").text
    running = env.client.get("/favorites/job")
    assert "Checking for new chapters" in running.text and "hx-refresh" not in running.headers
    env.source.gate.set()
    env.finish()
    assert env.client.get("/run-active").json() == {"active": False}
    assert env.client.get("/favorites/job").headers["hx-refresh"] == "true"


def test_source_count_says_why_it_cannot_count(env, monkeypatch):
    cfg = load_config(env.cfgp)
    for row, why in (({"url": "file:///x.epub", "site": "local"}, "no source"),
                     ({"url": "fb2.top/b", "site": "fb2.top"}, "pages")):
        with pytest.raises(favorites.CheckError, match=why):
            favorites.source_count(cfg, row)
    from novel_review.discovery import Candidate
    blank = Candidate(url="https://x.com/a", title="")
    monkeypatch.setattr(favorites.adding, "fetch_candidate", lambda cfg, url: blank)
    with pytest.raises(favorites.CheckError, match="could not be read"):
        favorites.source_count(cfg, {"url": "x.com/a", "site": "x.com"})


# the download of new chapters ----------------------------------------------------------------
def test_an_update_replaces_the_file_and_moves_the_count(env):
    nid, path = env.book("Grow")
    env.source.listed, env.source.delivers = {"Grow": 13}, {"Grow": 13}
    env.check()
    job = env.update(nid)
    assert job.messages == [(True, "Grow: downloaded, 3 chapters added")]
    assert count(path) == 13 and env.novel(nid)["chapters"] == 13
    assert env.novel(nid)["file_path"] == str(path) and env.state_of(nid) == ("current", 0)
    assert not list(env.lib.rglob(".tmp-*"))


def test_a_partial_download_leaves_the_rest_to_be_found_again(env):
    nid, path = env.book("Partial", listed=100, in_file=100)
    env.source.listed, env.source.delivers = {"Partial": 110}, {"Partial": 107}
    env.update(nid)
    assert count(path) == 107 and env.novel(nid)["chapters"] == 107
    assert env.state_of(nid) == ("new", 3)


def test_a_download_with_nothing_more_keeps_your_file(env):
    nid, path = env.book("Stale", listed=10, in_file=13)
    before = path.read_bytes()
    env.source.listed, env.source.delivers = {"Stale": 13}, {"Stale": 13}
    job = env.update(nid)
    assert "your file was kept" in job.messages[0][1] and path.read_bytes() == before
    assert env.novel(nid)["chapters"] == 10
    assert "I already have them" in env.client.get("/favorites").text
    env.post("/favorites/uptodate", id=nid)
    assert env.novel(nid)["chapters"] == 13 and env.state_of(nid) == ("current", 0)


def test_a_read_book_without_a_file_gets_one(env):
    nid, _ = env.book("Lost", in_file=None, state="read")
    env.source.listed, env.source.delivers = {"Lost": 12}, {"Lost": 12}
    env.update(nid)
    novel = env.novel(nid)
    assert novel["state"] == "read" and Path(novel["file_path"]).parent == env.lib / "en" / "_read"
    assert novel["chapters"] == 12


def test_an_open_file_is_left_alone(env, monkeypatch):
    nid, path = env.book("Open")
    before = path.read_bytes()
    env.source.listed, env.source.delivers = {"Open": 12}, {"Open": 12}

    def locked(src, dst):
        raise PermissionError("in use")
    monkeypatch.setattr(library.os, "replace", locked)
    job = env.update(nid)
    assert not job.messages[0][0] and "close the book" in job.messages[0][1]
    assert path.read_bytes() == before and env.novel(nid)["chapters"] == 10


def test_an_update_waits_for_a_run(env):
    nid, path = env.book("Busy")
    env.source.listed, env.source.delivers = {"Busy": 12}, {"Busy": 12}
    lock = runner.lock_file(load_config(env.cfgp), "en")
    runner._acquire(lock)
    try:
        job = env.update(nid)
    finally:
        lock.unlink()
    assert "a run is going" in job.messages[0][1] and count(path) == 10


def test_a_book_deleted_during_the_download_stays_deleted(env):
    nid, _ = env.book("Deleted")
    cfg = load_config(env.cfgp)

    def download(url, out_dir, **kw):
        with State(env.db) as st:
            library.discard(st, cfg, nid, drop_favorite=True)
        return epub(Path(out_dir) / "new.epub", 12)
    with State(env.db) as st, pytest.raises(LibraryError, match="discarded during the download"):
        favorites.update_book(st, {"en": cfg}, nid, lambda c, r: 12, download)
    assert env.novel(nid)["state"] == "discarded" and count(env.novel(nid)["file_path"]) == 10
