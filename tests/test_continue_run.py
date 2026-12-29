"""A run that was paused, interrupted, stopped or failed can be continued."""
import pytest
from fastapi.testclient import TestClient

from novel_review import runner
from novel_review.state import State
from novel_review.web import create_app
from tests.test_runner import FANTASY, FakeReviewer, World, cand


@pytest.mark.parametrize("ended", ["paused", "failed", "stopped", "short"])
def test_a_run_goes_on_for_the_books_it_misses(tmp_path, ended):
    w = World(tmp_path, [cand(t, "Fantasy") for t in FANTASY[:2]])
    first = w.run({"fantasy": 4}, FakeReviewer(), sites=["novelfull.com"])
    st = w.state
    folder = st.get_run(first.run_id)["batch_id"]
    if ended == "paused":
        with st.db:
            st.db.execute("UPDATE runs SET status='paused', finished=NULL WHERE id=?", (first.run_id,))
    else:
        st.finish_run(first.run_id, ended, "x")

    w.books[:] = [cand(t, "Fantasy") for t in FANTASY]
    s = w.run({}, FakeReviewer(), resume_id=first.run_id)
    assert s.run_id == first.run_id and s.quotas == {"fantasy": (4, 4)}
    assert len(s.downloaded) == 2 and not set(s.downloaded) & set(first.downloaded)
    run = st.get_run(first.run_id)
    assert run["status"] == "finished" and run["finished"] and run["batch_id"] == folder
    assert st.run_sites(first.run_id) == ["novelfull.com"]
    with pytest.raises(ValueError, match="nothing left to do"):
        w.run({}, FakeReviewer(), resume_id=first.run_id)


def test_a_run_whose_folder_was_deleted_gets_a_new_one(tmp_path):
    w = World(tmp_path, [cand(t, "Fantasy") for t in FANTASY[:1]])
    old = w.state.start_run({"fantasy": 1})
    w.state.finish_run(old, "failed", "x")
    w.run({}, FakeReviewer(), resume_id=old)
    assert w.state.get_batch(w.state.get_run(old)["batch_id"])


@pytest.fixture
def web(tmp_path):
    cfg = tmp_path / "config.yaml"
    lib = (tmp_path / "lib").as_posix()
    cfg.write_text(f"categories: {{fantasy: {{genres: [fantasy]}}}}\ndownload: {{library_dir: '{lib}'}}\n",
                   encoding="utf-8")
    (tmp_path / "lib").mkdir()
    started = []
    app = create_app(tmp_path / "t.db", cfg, run_starter=lambda *a, **k: started.append((a, k)))
    return TestClient(app), tmp_path, started


@pytest.mark.parametrize("ended", ["paused", "failed", "stopped"])
def test_the_dashboard_continues_a_run_that_nothing_works_on(web, ended):
    client, tmp, started = web
    with State(tmp / "t.db") as st:
        rid = st.start_run({"fantasy": 3}, sites=["novelfull.com"])
        st.add_to_quota(rid, "fantasy")
        st.set_run_status(rid, "paused") if ended == "paused" else st.finish_run(rid, ended, "x")
    page = client.get("/dashboard").text
    assert "Continue</button>" in page and ("the app was closed" in page) is (ended == "paused")
    assert "2 more fantasy" in client.post(f"/run/{rid}/resume").text
    (args, kw), = started
    assert args[2:] == ({"fantasy": 2}, ["novelfull.com"]) and kw == {"resume_id": rid}


def test_no_continue_while_the_run_is_going_or_when_all_books_are_there(web):
    import os
    client, tmp, started = web
    with State(tmp / "t.db") as st:
        full = st.start_run({"fantasy": 1})
        st.add_to_quota(full, "fantasy")
        st.finish_run(full, "finished")
        rid = st.start_run({"fantasy": 1})
        st.finish_run(rid, "failed", "x")
    lock = tmp / "lib" / "_run.run-1-x.lock"       # this run goes in another process
    lock.write_text(f"{os.getpid()} {rid}")
    assert "Continue</button>" not in client.get("/dashboard").text
    assert "it is going already" in client.post(f"/run/{rid}/resume").text
    lock.unlink()
    assert "already has all its books" in client.post(f"/run/{full}/resume").text
    assert not started


def test_a_paused_run_can_be_stopped_after_a_restart(web):
    client, tmp, _ = web
    with State(tmp / "t.db") as st:
        rid = st.start_run({"fantasy": 1})
        st.set_run_status(rid, "paused")
    client.post(f"/run/{rid}/stop")
    with State(tmp / "t.db") as st:
        assert st.get_run(rid)["status"] == "stopped" and st.get_run(rid)["finished"]


def test_the_last_interrupted_run_becomes_paused_on_upgrade(tmp_path):
    with State(tmp_path / "t.db") as st:
        ids = [st.start_run({"fantasy": 1}) for _ in range(2)]
        for i in ids:
            st.finish_run(i, "failed", "interrupted: the run stopped before it finished")
        st.db.executescript("ALTER TABLE runs DROP COLUMN sites; ALTER TABLE novels DROP COLUMN confirmed;"
                            " ALTER TABLE novels DROP COLUMN run_id; ALTER TABLE run_quotas DROP COLUMN shared;"
                            " DROP TABLE cycle_parts; ALTER TABLE novels DROP COLUMN cycle; ALTER TABLE novels DROP COLUMN cycle_url; ALTER TABLE novels DROP COLUMN seen_run;"
                            " PRAGMA user_version=9;")
    with State(tmp_path / "t.db") as st:
        assert [st.get_run(i)["status"] for i in ids] == ["failed", "paused"]
        assert st.get_run(ids[1])["finished"] is None and runner.missing(st, ids[1]) == {"fantasy": 1}
