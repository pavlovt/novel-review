"""A run can have a total number of books, shared by the categories that have no number of their own."""
import pytest
from fastapi.testclient import TestClient

from novel_review import runner
from novel_review.state import State
from novel_review.web import create_app
from tests.test_runner import FANTASY, SCIFI, FakeReviewer, World, cand


@pytest.mark.parametrize("total, numbers, free, expected", [
    (10, {}, ["a", "b", "c"], {"a": 4, "b": 3, "c": 3}),
    (10, {"a": 4}, ["b", "c"], {"a": 4, "b": 3, "c": 3}),
    (2, {}, ["a", "b", "c"], {"a": 1, "b": 1, "c": 0}),
    (5, {"a": 2, "b": 3}, [], {"a": 2, "b": 3}),
])
def test_the_rest_is_shared_out_equally(total, numbers, free, expected):
    assert runner.share_out(total, numbers, dict.fromkeys(free, 0)) == expected


@pytest.mark.parametrize("total, numbers, free, why", [
    (5, {"a": 6}, ["b"], "a cannot have 6 books: the total is 5"),
    (5, {"a": 3, "b": 3}, ["c"], "add up to 6, more than the total of 5"),
    (5, {"a": 5}, ["b"], "nothing of the total of 5 is left for b"),
    (5, {"a": 3}, [], "add up to 3, not to the total of 5"),
])
def test_numbers_that_do_not_fit_the_total_are_refused(total, numbers, free, why):
    with pytest.raises(ValueError, match=why):
        runner.share_out(total, numbers, dict.fromkeys(free, 0))


def test_accepted_books_count_when_the_total_is_shared_again():
    assert runner.share_out(9, {}, {"a": 5, "b": 0, "c": 0}) == {"a": 5, "b": 2, "c": 2}
    with pytest.raises(ValueError, match="too low"):
        runner.share_out(4, {}, {"a": 5, "b": 0})


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, [cand(t, "Fantasy", 9.5 - i / 10) for i, t in enumerate(FANTASY)]
              + [cand(t, "Sci-fi", 9.5 - i / 10) for i, t in enumerate(SCIFI)])
    yield w
    w.state.close()


@pytest.mark.parametrize("quotas, end", [
    ({"fantasy": 3, "sci-fi": 3}, {"fantasy": (5, 5), "sci-fi": (1, 1)}),       # sci-fi has one good book only
    ({"fantasy": 0, "sci-fi": 2}, {"fantasy": (1, 1), "sci-fi": (1, 1)}),       # one that had no place at first
])
def test_a_category_that_runs_out_passes_its_books_on(world, quotas, end):
    rv = FakeReviewer(reject=SCIFI[1:])
    s = world.run(quotas, rv, shared=["fantasy", "sci-fi"])
    assert s.quotas == end and world.state.get_run(s.run_id)["status"] == "finished"
    assert len(rv.reviewed) == len(set(rv.reviewed))


def test_a_number_you_gave_is_neither_raised_nor_lowered(world):
    s = world.run({"fantasy": 2, "sci-fi": 3}, FakeReviewer(reject=SCIFI), shared=["sci-fi"])
    assert s.quotas == {"fantasy": (2, 2), "sci-fi": (0, 3)}
    s = world.run({"fantasy": 1, "sci-fi": 3}, FakeReviewer(reject=SCIFI), shared=["fantasy"])
    assert s.quotas == {"fantasy": (1, 1), "sci-fi": (0, 3)}


def test_a_run_ends_short_when_no_category_has_more(world):
    s = world.run({"fantasy": 6, "sci-fi": 5}, FakeReviewer(), shared=["fantasy", "sci-fi"])
    assert sum(g for g, _ in s.quotas.values()) == len(FANTASY) + len(SCIFI)
    assert sum(w for _, w in s.quotas.values()) == 11 and world.state.get_run(s.run_id)["status"] == "short"


def test_the_total_of_an_unfinished_run_is_changed(world):
    st, cfg = world.state, world.cfg
    rid = st.start_run({"fantasy": 4, "sci-fi": 3, "horror": 3}, shared=["sci-fi", "horror"])
    st.add_to_quota(rid, "sci-fi", 2)
    st.finish_run(rid, "stopped", "x")

    def numbers():
        return {c: w for c, (_, w) in st.quota_status(rid).items()}

    assert runner.edit_run(st, cfg, rid, {}, 20).startswith("total 10 to 20")
    assert numbers() == {"fantasy": 4, "sci-fi": 8, "horror": 8}
    runner.edit_run(st, cfg, rid, {"fantasy": 10})                      # the total stays, the shares shrink
    assert numbers() == {"fantasy": 10, "sci-fi": 5, "horror": 5}
    runner.edit_run(st, cfg, rid, {"comedy": None})
    assert sum(numbers().values()) == 20 and "comedy" in st.shared_categories(rid)
    with pytest.raises(ValueError, match="cannot have 21 books: the total is 20"):
        runner.edit_run(st, cfg, rid, {"fantasy": 21})
    with pytest.raises(ValueError, match="total of 11 is too low"):
        runner.edit_run(st, cfg, rid, {}, 11)
    with pytest.raises(ValueError, match="cannot be removed"):
        runner.edit_run(st, cfg, rid, {"sci-fi": 0})
    assert runner.edit_run(st, cfg, rid, {}) == ""
    runner.edit_run(st, cfg, rid, {"sci-fi": 2, "horror": 1, "comedy": 0})   # every one has a number: no total
    assert numbers() == {"fantasy": 10, "sci-fi": 2, "horror": 1} and not st.shared_categories(rid)
    with pytest.raises(ValueError, match="enter a number for horror, or a total"):
        runner.edit_run(st, cfg, rid, {"horror": None})


@pytest.fixture
def web(tmp_path):
    (tmp_path / "config.yaml").write_text(
        "categories: {fantasy: {genres: [a]}, harem: {genres: [b]}, comedy: {genres: [c]}}\n"
        f"download: {{library_dir: '{tmp_path.as_posix()}'}}\n", encoding="utf-8")
    started = []
    app = create_app(tmp_path / "t.db", tmp_path / "config.yaml",
                     run_starter=lambda *a, **k: started.append((a[2], k)))
    return TestClient(app), started, tmp_path / "t.db"


def test_the_form_starts_a_run_with_a_total(web):
    client, started, _ = web
    three = {"cat": ["fantasy", "harem", "comedy"]}
    client.post("/run", data={**three, "total": "10", "n_fantasy": "4"})
    client.post("/run", data={"cat": "fantasy", "n_fantasy": "4"})       # no total, as before
    assert started == [({"fantasy": 4, "harem": 3, "comedy": 3}, {"shared": ["harem", "comedy"]}),
                       ({"fantasy": 4}, {})]
    assert "the total is 3" in client.post("/run", data={**three, "total": "3", "n_fantasy": "4"}).text
    assert "or a total" in client.post("/run", data={**three, "n_fantasy": "4"}).text
    assert "as the total" in client.post("/run", data={**three, "total": "0"}).text
    assert len(started) == 2


def test_the_edit_page_changes_the_total(web):
    client, _, db = web
    with State(db) as st:
        rid = st.start_run({"fantasy": 4, "harem": 6}, shared=["harem"])
        st.finish_run(rid, "stopped", "x")
    url = f"/run/{rid}/edit"
    page = client.get(url).text
    assert 'name="was_total" value="10"' in page and 'name="was_harem" value="share"' in page
    form = {"was_total": "10", "total": "10", "cat": ["fantasy", "harem"], "was_fantasy": "4", "n_fantasy": "4",
            "was_harem": "share", "n_harem": "", "was_comedy": "out", "n_comedy": ""}
    assert "nothing was changed" in client.post(url, data=form).text
    assert "total 10 to 12" in client.post(url, data={**form, "total": "12"}).text
    assert "or a total" in client.post(url, data={**form, "total": ""}).text
    client.post(url, data={**form, "cat": ["fantasy", "harem", "comedy"]})
    with State(db) as st:
        assert st.quota_status(rid) == {"fantasy": (0, 4), "harem": (0, 4), "comedy": (0, 4)}
        assert st.shared_categories(rid) == {"harem", "comedy"}
