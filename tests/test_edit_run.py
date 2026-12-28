"""The categories and numbers of a run can be changed until it is finished."""
import threading

import pytest
from fastapi.testclient import TestClient

from novel_review import runner
from novel_review.config import load_config
from novel_review.state import State
from novel_review.web import create_app
from tests.test_runner import FANTASY, SCIFI, FakeReviewer, World, cand


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, [cand(t, "Fantasy", 9.5 - i / 10) for i, t in enumerate(FANTASY)]
              + [cand(t, "Sci-fi", 9.5 - i / 10) for i, t in enumerate(SCIFI)])
    yield w
    w.state.close()


class Editing(FakeReviewer):
    """Changes the run from another thread's connection while the given book is reviewed."""

    def __init__(self, world, at, changes, reject=()):
        super().__init__(reject)
        self.world, self.at, self.changes, self.said = world, at, changes, ""

    def review(self, title, category, chapters, defer=False):
        if title == self.at:
            self.at = None
            with State(self.world.db) as st:
                rid = st.db.execute("SELECT MAX(id) FROM runs").fetchone()[0]
                self.said = runner.edit_run(st, self.world.cfg, rid, self.changes)
        return super().review(title, category, chapters, defer)


@pytest.fixture(autouse=True)
def _db(world, tmp_path):
    world.db = tmp_path / "s.db"


def test_a_category_is_added_while_the_run_goes(world):
    rv = Editing(world, FANTASY[0], {"sci-fi": 2})
    s = world.run({"fantasy": 1}, rv)
    assert rv.said == "sci-fi added (2)"
    assert s.quotas == {"fantasy": (1, 1), "sci-fi": (2, 2)}
    assert world.state.get_run(s.run_id)["status"] == "finished"


def test_a_category_that_was_already_worked_through_is_raised(world):
    rv = Editing(world, SCIFI[0], {"fantasy": 4}, reject=FANTASY[:1])
    s = world.run({"fantasy": 1, "sci-fi": 1}, rv)
    assert s.quotas == {"fantasy": (4, 4), "sci-fi": (1, 1)}
    assert len(rv.reviewed) == len(set(rv.reviewed))      # the further pass pays for no book twice


def test_a_further_pass_does_not_use_up_the_tries_of_a_failed_book(world):
    seen = []

    def download(url, out_dir, rate_limit=None):
        seen.append(url)
        if "dragon" in url:
            raise RuntimeError("site hiccup")
        return world.download(url, out_dir)

    s = world.run({"fantasy": 2, "sci-fi": 1}, Editing(world, SCIFI[0], {"fantasy": 3}), download=download)
    assert s.quotas["fantasy"] == (3, 3)
    assert sum("dragon" in u for u in seen) <= 2


def test_a_category_not_reached_yet_is_removed(world):
    s = world.run({"fantasy": 1, "sci-fi": 2}, Editing(world, FANTASY[0], {"sci-fi": 0}))
    assert s.quotas == {"fantasy": (1, 1)} and not set(s.downloaded) & set(SCIFI)


def test_the_book_under_review_is_kept_for_later_when_its_category_is_removed(world):
    s = world.run({"fantasy": 1, "sci-fi": 1}, Editing(world, FANTASY[0], {"fantasy": 0}))
    assert s.quotas == {"sci-fi": (1, 1)} and s.downloaded == SCIFI[:1]
    kept = world.state.all_novels("approved")
    assert [n["title"] for n in kept] == FANTASY[:1]


def test_a_number_cannot_go_below_the_books_on_their_way(world):
    going, go_on, said = threading.Event(), threading.Event(), []

    def download(url, out_dir, rate_limit=None):
        going.set()
        assert go_on.wait(10)
        return world.download(url, out_dir)

    def edit():
        assert going.wait(10)
        with State(world.db) as st:
            for changes in ({"fantasy": 0}, {"fantasy": 1}):
                try:
                    said.append(runner.edit_run(st, world.cfg, 1, changes))
                except ValueError as e:
                    said.append(str(e))
        go_on.set()

    t = threading.Thread(target=edit)
    t.start()
    s = world.run({"fantasy": 1, "sci-fi": 1}, FakeReviewer(), download=download)
    t.join()
    assert said == ["fantasy cannot be removed: it already has 1 accepted book (0 downloaded, 1 on the way)", ""]
    assert s.quotas["fantasy"] == (1, 1)


def test_a_stopped_run_is_changed_and_then_continued(world):
    first = world.run({"fantasy": 2}, FakeReviewer(reject=FANTASY[1:]))
    st, rid = world.state, first.run_id
    assert first.quotas == {"fantasy": (1, 2)}
    with pytest.raises(ValueError, match="fantasy cannot be removed: it already has 1 accepted book$"):
        runner.edit_run(st, world.cfg, rid, {"fantasy": 0})
    with pytest.raises(ValueError, match="not a category"):
        runner.edit_run(st, world.cfg, rid, {"fantasy-ru": 3})
    assert runner.edit_run(st, world.cfg, rid, {"sci-fi": 2}) == "sci-fi added (2)"
    s = world.run({}, FakeReviewer(), resume_id=rid)
    assert s.quotas["sci-fi"] == (2, 2)
    assert runner.edit_run(st, world.cfg, rid, {"fantasy": 1}) == "fantasy 2 to 1"
    assert st.get_run(rid)["status"] == "finished"        # nothing is left to look for
    with pytest.raises(ValueError, match="is finished"):
        runner.edit_run(st, world.cfg, rid, {"fantasy": 9})


def test_an_approved_book_that_waits_for_its_download_counts(world):
    st = world.state
    rid = world.run({"fantasy": 1}, FakeReviewer(reject=FANTASY)).run_id
    nid = st.add_novel(url="https://novelfull.com/w.html", site="novelfull.com", title="Waiting", author="W",
                       genres=["Fantasy"])
    st.set_state(nid, "approved")
    st.assign_batch(nid, st.get_run(rid)["batch_id"])
    with pytest.raises(ValueError, match="1 on the way"):
        runner.edit_run(st, world.cfg, rid, {"fantasy": 0, "sci-fi": 1})


def test_the_last_category_cannot_be_removed(world):
    rid = world.run({"fantasy": 1}, FakeReviewer(reject=FANTASY)).run_id
    with pytest.raises(ValueError, match="at least one category"):
        runner.edit_run(world.state, world.cfg, rid, {"fantasy": 0})
    assert world.state.quota_status(rid) == {"fantasy": (0, 1)}


def test_a_run_goes_on_after_one_of_its_categories_left_the_config(world):
    rid = world.state.start_run({"fantasy": 1, "apocalypse": 2})
    assert runner._own_unfinished(world.state, world.cfg) == [rid]
    s = world.run({}, FakeReviewer(), resume_id=rid)
    assert s.quotas == {"fantasy": (1, 1), "apocalypse": (0, 2)}
    assert runner.edit_run(world.state, world.cfg, rid, {"apocalypse": 0}) == "apocalypse removed"
    assert world.state.get_run(rid)["status"] == "finished"


def test_russian_runs_are_not_claimed_by_the_english_config(world):
    world.state.start_run({"fantasy-ru": 1, "gone-ru": 1})
    assert runner._own_unfinished(world.state, world.cfg) == []


@pytest.fixture
def web(tmp_path):
    (tmp_path / "lib").mkdir()
    for name, lang, cats in (("config.yaml", "en", "fantasy: {genres: [fantasy]}, harem: {genres: [harem]}"),
                             ("config.ru.yaml", "ru", "fantasy-ru: {genres: [x]}, humour-ru: {genres: [y]}")):
        (tmp_path / name).write_text(f"language: {lang}\ncategories: {{{cats}}}\n"
                                     f"download: {{library_dir: '{(tmp_path / 'lib').as_posix()}'}}\n", encoding="utf-8")
    assert load_config(tmp_path / "config.ru.yaml").language == "ru"
    with State(tmp_path / "t.db") as st:
        rid = st.start_run({"fantasy": 3})
        st.add_to_quota(rid, "fantasy", 2)
        st.set_run_status(rid, "paused")
    return TestClient(create_app(tmp_path / "t.db", tmp_path / "config.yaml")), tmp_path / "t.db", rid


def test_the_page_changes_a_paused_run(web):
    client, db, rid = web
    assert f"/run/{rid}/edit" in client.get("/dashboard").text
    page = client.get(f"/run/{rid}/edit").text
    assert '<option value="harem">' in page and "humour-ru" not in page and '"accepted": 2' in page
    url = f"/run/{rid}/edit"
    assert "enter 2 or more" in client.post(url, data={"cat": "fantasy", "n_fantasy": "1", "was_fantasy": "3"}).text
    assert "cannot be removed" in client.post(url, data={"n_fantasy": "", "was_fantasy": "3"}).text
    assert "whole number" in client.post(url, data={"cat": "fantasy", "n_fantasy": "\u00b2", "was_fantasy": "3"}).text
    assert "nothing was changed" in client.post(url, data={"cat": "fantasy", "n_fantasy": "3", "was_fantasy": "3"}).text
    r = client.post(url, data={"cat": "fantasy", "n_fantasy": "5", "was_fantasy": "3", "n_harem": "4", "was_harem": "out"})
    assert "fantasy 3 to 5, harem added (4)" in r.text
    # an old page: only what you changed on it is applied
    client.post(url, data={"cat": "fantasy", "n_fantasy": "3", "was_fantasy": "3", "n_harem": "4", "was_harem": "4"})
    with State(db) as st:
        assert st.quota_status(rid) == {"fantasy": (2, 5)}


def test_the_page_offers_a_russian_run_its_own_categories(web):
    client, db, _ = web
    with State(db) as st:
        rid = st.start_run({"fantasy-ru": 2})
        st.finish_run(rid, "stopped", "x")
    page = client.get(f"/run/{rid}/edit").text
    assert "humour-ru" in page and 'value="harem"' not in page
    assert "not a category" in client.post(f"/run/{rid}/edit", data={"n_harem": "2", "was_harem": "out"}).text


def test_a_paused_run_with_all_its_books_can_be_closed(web):
    client, db, rid = web
    with State(db) as st:
        st.add_to_quota(rid, "fantasy")
    assert f'action="/run/{rid}/stop"' in client.get("/dashboard").text
    client.post(f"/run/{rid}/stop")
    with State(db) as st:
        assert st.get_run(rid)["status"] == "finished"


def test_a_finished_or_uncontrolled_run_is_refused(web):
    client, db, rid = web
    with State(db) as st:
        st.set_run_status(rid, "running")
    data = {"cat": "fantasy", "n_fantasy": "9", "was_fantasy": "3"}
    assert "not controlled" in client.post(f"/run/{rid}/edit", data=data).text
    with State(db) as st:
        st.finish_run(rid, "finished")
    assert "is finished" in client.get(f"/run/{rid}/edit").text
    assert client.post(f"/run/{rid}/edit", data=data, headers={"Origin": "https://evil.example"}).status_code == 403
