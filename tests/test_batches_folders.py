"""Batches: one folder per run in the inbox, and a library folder per language (version 0.19)."""
import sqlite3
from datetime import date
from pathlib import Path
from urllib.parse import urlencode

import pytest
import yaml
from fastapi.testclient import TestClient

from novel_review import library, runner
from novel_review.config import load_config
from novel_review.state import MIGRATIONS, SCHEMA, State
from novel_review.web.app import create_app
from tests.test_runner import FANTASY, SCIFI, FakeReviewer, World, cand

TODAY = date.today().isoformat()
H = {"content-type": "application/x-www-form-urlencoded"}


@pytest.fixture
def world(tmp_path):
    books = [cand(t, "Fantasy", 9.5 - i * 0.1) for i, t in enumerate(FANTASY)]
    books += [cand(t, "Sci-fi", 9.5 - i * 0.1) for i, t in enumerate(SCIFI)]
    w = World(tmp_path, books)
    yield w
    w.state.close()


def folders(world, lang="en"):
    return sorted(p.name for p in library.inbox_dir(world.cfg, lang).iterdir() if p.is_dir())


def test_a_run_is_a_batch_with_its_own_folder_in_the_language_inbox(world):
    world.run({"fantasy": 2, "sci-fi": 1}, FakeReviewer())
    batch = world.state.batches("en")[0]
    assert batch["folder"] == f"{TODAY} fantasy 2, sci-fi 1" and batch["name"] == ""
    assert folders(world) == [batch["folder"]]
    inbox = world.state.all_novels("inbox")
    assert len(inbox) == 3 and {n["batch_id"] for n in inbox} == {batch["id"]}
    assert all(Path(n["file_path"]).parent == library.inbox_dir(world.cfg, "en", batch["folder"]) for n in inbox)
    assert world.state.get_run(1)["batch_id"] == batch["id"]
    assert not list((library.inbox_dir(world.cfg)).glob(".tmp-*"))    # the temp folders are gone


def test_you_can_name_a_batch_and_a_repeated_name_gets_a_number(world):
    world.run({"fantasy": 1}, FakeReviewer(), batch_name="Winter picks")
    world.run({"fantasy": 1}, FakeReviewer(), batch_name="Winter picks")
    assert [b["folder"] for b in world.state.batches("en")] == [f"{TODAY} Winter picks (2)", f"{TODAY} Winter picks"]
    assert world.state.batches("en")[1]["name"] == "Winter picks"


def test_a_book_from_an_earlier_batch_is_not_downloaded_again(world):
    world.run({"fantasy": 2}, FakeReviewer())
    first = {n["id"]: n["batch_id"] for n in world.state.all_novels("inbox")}
    downloads = list(world.downloads)
    assert len(first) == 2
    world.run({"fantasy": 2}, FakeReviewer())              # the next batch asks for two more
    inbox = world.state.all_novels("inbox")
    assert len(inbox) == 4 and len(set(world.downloads)) == 4 and len(world.downloads) == 4
    assert set(world.downloads[:2]) == set(downloads)      # nothing was fetched twice
    for nid, bid in first.items():                           # the first two stay in the first batch
        assert world.state.get_novel(nid)["batch_id"] == bid
    assert len({n["batch_id"] for n in inbox}) == 2


def test_a_discarded_or_read_book_from_an_earlier_batch_is_not_fetched_again(world):
    world.run({"fantasy": 2}, FakeReviewer())
    a, b = [n["id"] for n in world.state.all_novels("inbox")]
    library.discard(world.state, world.cfg, a)
    library.mark_read(world.state, world.cfg, b)
    world.run({"fantasy": 2}, FakeReviewer())
    urls = [world.state.get_novel(i)["url"] for i in (a, b)]
    assert not set(urls) & set(world.downloads[2:])


def test_a_top_up_goes_on_with_the_batch_it_finishes(world):
    world.run({"fantasy": 1}, FakeReviewer())
    batch = world.state.batches("en")[0]
    world.run({"fantasy": 1}, FakeReviewer(), batch_id=batch["id"])
    assert len(world.state.batches("en")) == 1
    assert {n["batch_id"] for n in world.state.all_novels("inbox")} == {batch["id"]}
    assert len(list(library.inbox_dir(world.cfg, "en", batch["folder"]).glob("*.epub"))) == 2
    assert world.state.get_run(2)["batch_id"] == batch["id"]
    with pytest.raises(ValueError):
        world.run({"fantasy": 1}, FakeReviewer(), batch_id=999)


def test_undo_puts_a_book_back_in_its_own_batch_folder(world):
    world.run({"fantasy": 1}, FakeReviewer())
    world.run({"fantasy": 1}, FakeReviewer())
    first = world.state.all_novels("inbox")[0]
    folder = world.state.get_batch(first["batch_id"])["folder"]
    library.discard(world.state, world.cfg, first["id"])
    assert library.undo_discard(world.state, world.cfg, first["id"]).parent.name == folder
    library.mark_read(world.state, world.cfg, first["id"])
    assert library.undo_read(world.state, world.cfg, first["id"]).parent.name == folder


def test_read_and_discarded_folders_are_flat_and_per_language(world):
    world.run({"fantasy": 1}, FakeReviewer())
    nid = world.state.all_novels("inbox")[0]["id"]
    assert library.discard(world.state, world.cfg, nid).parent == library.discarded_dir(world.cfg, "en")
    assert library.discarded_dir(world.cfg, "en").parent.name == "en"
    assert library.read_dir(world.cfg, "ru").parent.name == "ru"


def test_russian_books_have_their_own_inbox_and_batches(tmp_path):
    cfg = load_config("config.yaml")
    cfg.download.library_dir = str(tmp_path / "lib")
    ru = load_config("config.ru.yaml")
    ru.download.library_dir = str(tmp_path / "lib")
    with State(tmp_path / "s.db") as st:
        en_batch = library.new_batch(st, cfg, {"fantasy": 3})
        ru_batch = library.new_batch(st, ru, {"fantasy-ru": 3}, "мои книги")
        assert st.get_batch(en_batch)["language"] == "en" and st.get_batch(ru_batch)["language"] == "ru"
        nid = st.add_novel(url="https://author.today/work/1", site="author.today", title="Книга")
        st.assign_batch(nid, ru_batch)
        src = tmp_path / "x.epub"
        src.write_bytes(b"epub")
        path = library.add_to_inbox(st, ru, nid, src)
        assert path.parent == tmp_path / "lib" / "ru" / "_inbox" / st.get_batch(ru_batch)["folder"]
        assert library.discard(st, ru, nid).parent == tmp_path / "lib" / "ru" / "_discarded"
        assert [b["language"] for b in st.batches("ru")] == ["ru"]
        assert runner.lock_file(cfg) != runner.lock_file(ru)             # a lock per language


def test_a_shelf_belongs_to_a_language(tmp_path):
    cfg = load_config("config.yaml")
    cfg.download.library_dir = str(tmp_path / "lib")
    with State(tmp_path / "s.db") as st:
        ru_shelf = library.create_shelf(st, cfg, "Любимые", "ru")
        en_shelf = library.create_shelf(st, cfg, "Favourites")
        assert [s["name"] for s in st.shelves("ru")] == ["Любимые"] and (tmp_path / "lib/ru/Любимые").is_dir()
        nid = st.add_novel(url="https://novelfull.com/a", site="novelfull.com", title="A")
        src = tmp_path / "a.epub"
        src.write_bytes(b"epub")
        library.add_to_inbox(st, cfg, nid, src)
        with pytest.raises(library.LibraryError, match="is for ru books"):
            library.accept(st, cfg, nid, ru_shelf)
        assert library.accept(st, cfg, nid, en_shelf).parent == tmp_path / "lib" / "en" / "Favourites"
        library.rename_shelf(st, cfg, en_shelf, "Best")
        assert len(list((tmp_path / "lib/en/Best").glob("*.epub"))) == 1 and not (tmp_path / "lib/en/Favourites").exists()
        assert Path(st.novel_shelves(novel_id=nid)[0]["file_path"]).parent.name == "Best"
        assert Path(st.get_novel(nid)["file_path"]).parent == tmp_path / "lib" / "en" / "_inbox" / library.HAND_BATCH


def test_a_database_from_before_batches_gets_the_new_columns(tmp_path):
    db = sqlite3.connect(tmp_path / "old.db")
    db.executescript(SCHEMA)
    for i, step in enumerate(MIGRATIONS[:6], 1):
        db.executescript(step + f"PRAGMA user_version={i};")
    db.execute("INSERT INTO shelves (name) VALUES ('Old')")
    db.commit()
    db.close()
    with State(tmp_path / "old.db") as st:
        assert st.db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert [(s["name"], s["language"]) for s in st.shelves()] == [("Old", "en")]
        assert st.batches() == []


def test_migration_8_backfills_novel_shelves_from_shelved_rows(tmp_path):
    db = sqlite3.connect(tmp_path / "v7.db")
    db.executescript(SCHEMA)
    for i, step in enumerate(MIGRATIONS[:7], 1):
        db.executescript(step + f"PRAGMA user_version={i};")
    db.execute("INSERT INTO shelves (name, language) VALUES ('Fav', 'en')")
    sid = db.execute("SELECT id FROM shelves WHERE name='Fav'").fetchone()[0]
    db.execute(
        "INSERT INTO novels (url, site, title, state, shelf_id, file_path, created, updated) "
        "VALUES ('https://x.com/1', 'x.com', 'Old Shelved', 'shelved', ?, 'D:/lib/en/Fav/a.epub', '2026-01-01', '2026-01-02')",
        (sid,),
    )
    nid = db.execute("SELECT id FROM novels WHERE url='https://x.com/1'").fetchone()[0]
    db.commit()
    db.close()
    with State(tmp_path / "v7.db") as st:
        assert st.db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        ns = st.novel_shelves(novel_id=nid)
        assert len(ns) == 1 and ns[0]["shelf_id"] == sid and ns[0]["file_path"] == "D:/lib/en/Fav/a.epub"
        assert [b["id"] for b in st.shelf_books(sid)] == [nid]


# the move from the old flat library -----------------------------------------------------------
def old_library(tmp_path):
    cfg = load_config("config.yaml")
    cfg.download.library_dir = str(tmp_path / "lib")
    st = State(tmp_path / "s.db")
    lib = tmp_path / "lib"

    def book(n, site, folder, state, shelf_id=None):
        nid = st.add_novel(url=f"https://{site}/{n}", site=site, title=f"Book {n}")
        f = lib / folder / f"b{n}.epub"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"epub")
        st.set_state(nid, state, file_path=str(f), shelf_id=shelf_id)
        return nid
    en_shelf = st.add_shelf("Fav")
    ru_shelf = st.add_shelf("Мои")
    mixed = st.add_shelf("Mixed")
    ids = {"inbox_en": book(1, "novelfull.com", "_inbox", "inbox"),
           "inbox_ru": book(2, "author.today", "_inbox", "inbox"),
           "read": book(3, "novelfull.com", "_read", "read"),
           "gone": book(4, "novelfull.com", "_discarded", "discarded"),
           "shelf_en": book(5, "novelfull.com", "Fav", "shelved", en_shelf),
           "shelf_ru": book(6, "author.today", "Мои", "shelved", ru_shelf),
           "mix_a": book(7, "novelfull.com", "Mixed", "shelved", mixed),
           "mix_b": book(8, "author.today", "Mixed", "shelved", mixed)}
    return cfg, st, ids, lib


def test_migrate_dry_run_changes_nothing_and_apply_moves_into_language_folders(tmp_path):
    cfg, st, ids, lib = old_library(tmp_path)
    plan = library.plan_legacy_move(st, cfg)
    assert len(plan) == 8 and [e["id"] for e in plan if e["skip"]] == [ids["mix_a"], ids["mix_b"]]
    assert (lib / "_inbox" / "b1.epub").is_file() and not (lib / "en").exists()      # the plan only looks
    assert st.batches() == []

    moved, skipped = library.apply_legacy_move(st, cfg, plan)
    assert (moved, skipped) == (6, 2)
    where = {k: st.get_novel(v)["file_path"] for k, v in ids.items()}
    rel = {k: p.replace("\\", "/").split("/lib/")[1] for k, p in where.items()}
    assert rel["inbox_en"] == "en/_inbox/legacy/b1.epub" and rel["inbox_ru"] == "ru/_inbox/legacy/b2.epub"
    assert rel["read"] == "en/_read/b3.epub" and rel["gone"] == "en/_discarded/b4.epub"
    assert rel["shelf_en"] == "en/Fav/b5.epub" and rel["shelf_ru"] == "ru/Мои/b6.epub"
    assert (lib / "_inbox").exists() is False and (lib / "Fav").exists() is False   # emptied folders removed
    assert (lib / "Mixed" / "b7.epub").is_file()                                      # skipped: left alone
    assert {s["name"]: s["language"] for s in st.shelves()}["Мои"] == "ru"
    assert {b["language"] for b in st.batches()} == {"en", "ru"} and all(b["folder"] == "legacy" for b in st.batches())
    assert st.get_novel(ids["inbox_ru"])["batch_id"] == st.find_batch("ru", "legacy")["id"]
    assert all(Path(p).is_file() for k, p in where.items())
    assert [e["id"] for e in library.plan_legacy_move(st, cfg)] == [ids["mix_a"], ids["mix_b"]]   # only the skipped remain
    st.close()


def test_migrate_never_overwrites_a_file_already_in_the_new_place(tmp_path):
    cfg, st, ids, lib = old_library(tmp_path)
    (lib / "en" / "_inbox" / "legacy").mkdir(parents=True)
    (lib / "en" / "_inbox" / "legacy" / "b1.epub").write_bytes(b"other")
    library.apply_legacy_move(st, cfg, library.plan_legacy_move(st, cfg))
    assert (lib / "en/_inbox/legacy/b1.epub").read_bytes() == b"other"
    assert st.get_novel(ids["inbox_en"])["file_path"].endswith("b1 (2).epub")
    st.close()


# the web screens ---------------------------------------------------------------------------------
class Env:
    def __init__(self, tmp_path):
        self.db, self.lib = tmp_path / "t.db", tmp_path / "lib"
        cfgp = tmp_path / "config.yaml"
        cfgp.write_text(yaml.safe_dump({"categories": {"fantasy": {"genres": ["fantasy"]}},
                                        "download": {"library_dir": str(self.lib)}}), encoding="utf-8")
        (tmp_path / "config.ru.yaml").write_text(yaml.safe_dump({
            "language": "ru", "categories": {"fantasy-ru": {"genres": ["Фэнтези"]}},
            "download": {"library_dir": str(self.lib)}}), encoding="utf-8")
        self.started = []
        self.client = TestClient(create_app(self.db, cfgp, run_starter=lambda *a: self.started.append(a),
                                            missing=lambda st, rid: {"fantasy": 1}))

    def post(self, path, **data):
        return self.client.post(path, content=urlencode(data, doseq=True), headers=H, follow_redirects=True)


def inbox_books(env):
    ids = []
    with State(env.db) as st:
        for n, (site, lang, folder) in enumerate([("x.com", "en", "2026-12-20 fantasy 2"),
                                                  ("x.com", "en", "2026-12-22 winter"),
                                                  ("author.today", "ru", "2026-12-21 книги")], 1):
            batch = st.find_batch(lang, folder) or st.get_batch(st.add_batch(lang, "", folder))
            nid = st.add_novel(url=f"https://{site}/{n}", site=site, title=f"Title{n}")
            f = env.lib / lang / "_inbox" / folder / f"b{n}.epub"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"epub")
            st.set_state(nid, "inbox", file_path=str(f))
            st.assign_batch(nid, batch["id"])
            ids.append(nid)
    return ids


def test_the_inbox_has_language_and_batch_selectors(tmp_path):
    env = Env(tmp_path)
    inbox_books(env)
    page = env.client.get("/inbox").text
    assert "Title1" in page and "Title2" in page and "Title3" in page
    assert "Batch:" in page and "2026-12-22 winter (1)" in page
    en = env.client.get("/inbox?lang=en").text
    assert "Title1" in en and "Title3" not in en and "2026-12-21 книги" not in en.split("Batch:")[1].split("</p>")[0]
    with State(env.db) as st:
        winter = st.find_batch("en", "2026-12-22 winter")["id"]
    one = env.client.get(f"/inbox?lang=en&batch={winter}").text
    assert "Title2" in one and "Title1" not in one and "<strong>2026-12-22 winter (1)</strong>" in one
    assert "Title1" in env.client.get("/inbox?batch=99999").text                  # an unknown batch shows all


def test_the_new_run_form_takes_an_optional_batch_name(tmp_path):
    env = Env(tmp_path)
    env.post("/run", cat=["fantasy"], n_fantasy=2)
    assert env.started[-1][3:] == ([],)
    env.post("/run", cat=["fantasy"], n_fantasy=2, batch_name="Winter picks")
    assert env.started[-1][3:] == ([], "Winter picks")
    env.post("/run/ru", cat=["fantasy-ru"], **{"n_fantasy-ru": 1}, batch_name="Зимние")
    assert env.started[-1][3:] == ([], "Зимние")
    assert "batch_name" in env.client.get("/run").text


def test_top_up_route_is_removed_and_finished_runs_cannot_restart(tmp_path):
    env = Env(tmp_path)
    with State(env.db) as st:
        bid = st.add_batch("en", "", "2026-12-20 fantasy 2")
        rid = st.start_run({"fantasy": 2}, bid)
        st.finish_run(rid, "short")
    resp = env.client.post("/run/topup", content=f"run_id={rid}", headers={"content-type": "application/x-www-form-urlencoded"})
    assert resp.status_code == 404
    assert not env.started
    page = env.client.get("/dashboard").text
    assert "Top up" not in page
    assert "No run is currently active" in page


def test_a_shelf_is_made_in_the_chosen_language(tmp_path):
    env = Env(tmp_path)
    env.post("/shelves/create", name="Любимые", lang="ru")
    env.post("/shelves/create", name="Best")
    with State(env.db) as st:
        assert {s["name"]: s["language"] for s in st.shelves()} == {"Любимые": "ru", "Best": "en"}
    assert (env.lib / "ru" / "Любимые").is_dir() and (env.lib / "en" / "Best").is_dir()
    page = env.client.get("/shelves?lang=ru").text
    assert "Любимые" in page and "Best" not in page.split("</form>", 1)[1]
