"""Failed books are put back into their run, on top of its numbers; a working run is not renamed."""
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from novel_review import engine, redirect, runner
from novel_review.config import Site, load_config
from novel_review.dedup import normalize_url
from novel_review.state import State
from novel_review.web import create_app
from tests.test_runner import FANTASY, FakeReviewer, World, cand


def failed(state, title, attempts=1, host="novelfull.com"):
    c = cand(title, "Fantasy", host=host)
    nid = state.add_novel(url=normalize_url(c.url), source_url=c.url, site=host, title=title, author=c.author, genres=c.genres,
                          chapters=200, rating=9.0, votes=500, status="completed", synopsis=c.synopsis)
    state.set_stage(nid, "error", "hold", "lncrawl timed out after 600s", {"attempts": attempts, "stage": "review"})
    return nid


@pytest.fixture
def world(tmp_path):
    """A run that ended with its one fantasy book."""
    w = World(tmp_path, [cand(FANTASY[0], "Fantasy")])
    w.first = w.run({"fantasy": 1}, FakeReviewer())
    assert w.state.quota_status(w.first.run_id) == {"fantasy": (1, 1)}
    return w


def test_failed_books_go_into_a_full_run_and_no_others(world):
    ids = [failed(world.state, t) for t in FANTASY[1:3]]
    world.books += [cand("Some Other Book", "Fantasy")]
    rid = world.first.run_id
    assert runner.failed_books(world.state, world.cfg, rid) == ids
    s = world.run({}, FakeReviewer(), resume_id=rid, retry=ids)
    assert sorted(s.downloaded) == sorted(FANTASY[1:3])
    assert world.state.quota_status(rid) == {"fantasy": (3, 3)} and world.state.get_run(rid)["status"] == "finished"
    batch = world.state.get_run(rid)["batch_id"]
    assert all(world.state.get_novel(i)["batch_id"] == batch and not world.state.get_stage(i, "error") for i in ids)


def test_a_book_tried_again_is_first_looked_for_on_another_site(world, monkeypatch):
    here, gone = [failed(world.state, t) for t in FANTASY[1:3]]
    world.cfg.sites["novelbin.com"] = Site(adapter="novelfull")
    copy = cand(FANTASY[1], "Fantasy", host="novelbin.com")
    monkeypatch.setattr(redirect, "find_copy", lambda cfg, row, **kw: copy if row["id"] == here else None)
    rid, st = world.first.run_id, world.state
    s = world.run({}, FakeReviewer(), resume_id=rid, retry=[here, gone])
    assert sorted(s.downloaded) == sorted(FANTASY[1:3]) and st.quota_status(rid) == {"fantasy": (3, 3)}
    assert st.get_novel(here)["site"] == "novelbin.com" and copy.url in world.downloads
    assert st.get_novel(gone)["site"] == "novelfull.com"      # no other site has it: its own site again


def test_a_book_that_is_not_accepted_gives_its_place_back(world, monkeypatch):
    ids = [failed(world.state, t) for t in FANTASY[1:3]]
    bad = normalize_url(cand(FANTASY[1], "Fantasy").url)
    calls = []

    def sample(url, first=3, last=1):
        calls.append(url)
        if normalize_url(url) == bad:
            raise engine.EngineError("no output file reported")
        return World.sample(world, url, first, last)

    monkeypatch.setattr(world, "sample", sample)
    rid = world.first.run_id
    s = world.run({}, FakeReviewer(), resume_id=rid, retry=ids)
    assert s.downloaded == [FANTASY[2]] and world.state.quota_status(rid) == {"fantasy": (2, 2)}
    assert sum(normalize_url(u) == bad for u in calls) == 2          # and a second try
    assert world.state.get_run(rid)["status"] == "finished"


def test_a_working_run_takes_them_when_asked(world):
    nid = failed(world.state, FANTASY[2])
    world.books = [cand(FANTASY[1], "Fantasy")]
    ctrl = runner.RunControl()
    real = world.download

    def download(url, out_dir, rate_limit=None):
        ctrl.request_retry([nid])
        ctrl.request_retry([nid])
        return real(url, out_dir, rate_limit)

    world.state.set_state(nid, "candidate")
    world.state.set_stage(nid, "error", "hold", "x", {"attempts": 1, "stage": "review"})
    s = world.run({"fantasy": 1}, FakeReviewer(), download=download, control=ctrl)
    assert FANTASY[2] in s.downloaded


def test_replaced_books_give_way_to_new_ones(world):
    ids = [failed(world.state, t) for t in FANTASY[1:3]]
    world.books += [cand("Some Other Book", "Fantasy"), cand("Yet One More", "Fantasy")]
    rid, st = world.first.run_id, world.state
    assert runner.replace_failed(st, world.cfg, rid, ids) == 2
    assert st.quota_status(rid) == {"fantasy": (1, 3)} and runner.failed_books(st, world.cfg, rid) == []
    s = world.run({}, FakeReviewer(), resume_id=rid)
    assert sorted(s.downloaded) == ["Some Other Book", "Yet One More"] and st.quota_status(rid) == {"fantasy": (3, 3)}


def test_a_short_run_replaces_into_the_places_it_lacks_first(world):
    rid, st = world.first.run_id, world.state
    st.raise_quota(rid, "fantasy", 2)
    ids = [failed(st, t) for t in FANTASY[1:4]]
    assert runner.replace_failed(st, world.cfg, rid, ids) == 3
    assert st.quota_status(rid) == {"fantasy": (1, 4)}


def test_a_working_run_looks_for_new_books_in_their_place(world, monkeypatch):
    world.books = [cand(FANTASY[1], "Fantasy"), cand("Some Other Book", "Fantasy")]
    replaced = []

    def sample(url, first=3, last=1):
        if not replaced:   # you press the button while the run reviews its first book
            rid = world.state.db.execute("SELECT MAX(id) FROM runs").fetchone()[0]
            replaced.extend(failed(world.state, t) for t in FANTASY[2:4])   # one place is free
            assert runner.replace_failed(world.state, world.cfg, rid, replaced) == 2
        return World.sample(world, url, first, last)

    monkeypatch.setattr(world, "sample", sample)
    s = world.run({"fantasy": 1}, FakeReviewer(), control=runner.RunControl())
    assert sorted(s.downloaded) == sorted([FANTASY[1], "Some Other Book"])
    assert world.state.quota_status(s.run_id) == {"fantasy": (2, 2)}


def test_which_books_can_be_tried_again(world):
    cfg, st, rid = world.cfg, world.state, world.first.run_id
    cfg.off_sites = {"off.com": Site(enabled=False)}
    ok = failed(st, FANTASY[1])
    failed(st, "Gave Up", attempts=99)
    failed(st, "Site Is Off", host="off.com")
    romance = failed(st, "Another Kind")
    st.db.execute("UPDATE novels SET genres='[\"Cooking\"]' WHERE id=?", (romance,))
    assert runner.failed_books(st, cfg, rid) == [ok]


@pytest.fixture
def web(tmp_path):
    started = []
    path = tmp_path / "config.yaml"
    cfg = load_config("config.yaml")
    path.write_text(Path("config.yaml").read_text(encoding="utf-8").replace(
        str(cfg.download.library_dir), (tmp_path / "lib").as_posix()), encoding="utf-8")
    app = create_app(tmp_path / "t.db", path, run_starter=lambda *a, **k: started.append((a, k)))
    return NS(client=TestClient(app), db=tmp_path / "t.db", started=started, config=path)


def test_the_button_continues_a_full_run_with_its_failed_books(web):
    with State(web.db) as st:
        batch = st.add_batch("en", "One", "One")
        rid = st.start_run({"fantasy": 1}, batch)
        st.add_to_quota(rid, "fantasy")
        assert "no failed books" in web.client.post(f"/run/{rid}/retry-failed").text
        nid = failed(st, FANTASY[1])
        st.finish_run(rid, "finished", "")
    assert f"/run/{rid}/retry-failed" in web.client.get("/dashboard").text
    assert "tries 1 failed book again" in web.client.post(f"/run/{rid}/retry-failed").text
    assert web.started[0][1] == {"resume_id": rid, "retry": [nid]}


def test_the_button_shows_only_on_a_run_that_has_books_to_try(web):
    with State(web.db) as st:
        rid = st.start_run({"fantasy": 1}, st.add_batch("en", "One", "One"))
        st.finish_run(rid, "finished", "")
        other = failed(st, "Another Kind")
        st.db.execute("UPDATE novels SET genres='[\"Cooking\"]' WHERE id=?", (other,))
        st.db.commit()
    page = web.client.get("/dashboard").text
    assert f"/run/{rid}/retry-failed" not in page
    assert "it fits none of the categories in Config" in page and "1 cannot be tried as things are" in page


def test_the_replace_button_continues_the_run_for_new_books(web):
    with State(web.db) as st:
        rid = st.start_run({"fantasy": 1}, st.add_batch("en", "One", "One"))
        st.add_to_quota(rid, "fantasy")
        nid = failed(st, FANTASY[1])
        st.finish_run(rid, "finished", "")
    assert f"/run/{rid}/replace-failed" in web.client.get("/dashboard").text
    page = web.client.post(f"/run/{rid}/replace-failed").text
    assert "new books in place of 1 failed book" in page and f"/run/{rid}/replace-failed" not in page
    assert "you replaced it" in page and web.started[0][1] == {"resume_id": rid}
    with State(web.db) as st:
        assert st.quota_status(rid) == {"fantasy": (1, 2)} and st.get_stage(nid, "error")["data"]["replaced"]
    assert "no failed books" in web.client.post(f"/run/{rid}/replace-failed").text


def test_failed_books_say_what_they_wait_for(web):
    with State(web.db) as st:
        failed(st, FANTASY[1])
        failed(st, "Site Is Off", host="novelcool.com")
        failed(st, "Gave Up", attempts=99)
    text = Path(web.config).read_text(encoding="utf-8")
    assert "novelcool" in text
    page = web.client.get("/dashboard").text
    assert "1 will be tried again by a later run that covers it" in page
    assert "not while novelcool.com is switched off in Config" in page
    assert "by an English run that includes fantasy" in page and "1 failed too often" in page


def test_a_working_run_cannot_be_renamed(web):
    with State(web.db) as st:
        batch = st.add_batch("en", "One", "One")
        rid = st.start_run({"fantasy": 1}, batch)
    page = web.client.get("/batches").text
    assert "still working" in page and "disabled>Rename" in page
    assert "rename it when it has finished" in web.client.post(f"/batches/{batch}/rename", data={"name": "Two"}).text
    with State(web.db) as st:
        assert st.get_batch(batch)["folder"] == "One"
        st.finish_run(rid, "finished", "")
    assert "disabled>Rename" not in web.client.get("/batches").text


def test_candidates_can_be_shown_by_run(web):
    with State(web.db) as st:
        legacy, new = st.add_batch("en", "legacy", "legacy"), st.add_batch("en", "Newer", "Newer")
        for title, batch, state in (("In Legacy", legacy, "rejected"), ("Before Runs", None, "rejected"),
                                    ("In Newer", new, "rejected"), ("Kept Legacy", legacy, "inbox")):
            nid = failed(st, title)
            st.db.execute("UPDATE novels SET state=?, batch_id=? WHERE id=?", (state, batch, nid))
        st.db.commit()
    page = web.client.get(f"/candidates?run={legacy}&state=rejected").text
    assert "Candidates (2)" in page and "In Legacy" in page and "Before Runs" in page and "did not finish in 10 min" in page
    assert "Candidates (1)" in web.client.get(f"/candidates?run={new}").text
    assert "Candidates (4)" in web.client.get("/candidates").text and "Candidates (0)" in web.client.get("/candidates?run=99").text
