"""Approve and Download now on a book a run rejected: it goes back into that run and is downloaded."""
from pathlib import Path

from fastapi.testclient import TestClient

from novel_review import progress, runner
from novel_review.web import create_app
from tests.test_runner import FANTASY, SCIFI, FakeReviewer, World, cand

FORM = {"content-type": "application/x-www-form-urlencoded"}


def make(tmp_path, titles=FANTASY[:3]):
    return World(tmp_path, [cand(t, "Fantasy", 9.5 - i * 0.1) for i, t in enumerate(titles)])


def book(world, title):
    return next(n for n in world.state.all_novels() if n["title"] == title)


def web(world, asked):
    """The app, with a downloader that only notes what it was asked for."""
    path = Path(world.state.db.execute("PRAGMA database_list").fetchone()["file"])
    return TestClient(create_app(path, path.parent / "config.yaml",
                                 downloader=lambda db, config, nid: asked.append(nid)))


def press(client, nid, action):
    return client.post(f"/novel/{nid}/action", content=f"action={action}", headers=FORM,
                       follow_redirects=False)


def rejected_in_a_run(world, wanted=2):
    """A finished run that rejected the best book and took the others."""
    s = world.run({"fantasy": wanted}, FakeReviewer(reject=[FANTASY[0]]))
    return s.run_id, book(world, FANTASY[0])["id"]


def fetch_for_run(world, nid, **kw):
    runner.download_for_run(world.state, world.cfg, nid, kw.pop("download", world.download),
                            cfgs=[world.cfg], wait=0.01, **kw)


def test_approve_and_download_put_the_book_back_into_its_run(tmp_path):
    for action in ("approve", "download"):
        (tmp_path / action).mkdir()
        world = make(tmp_path / action)
        run_id, nid = rejected_in_a_run(world)
        folder = world.state.get_run(run_id)["batch_id"]
        asked = []
        r = press(web(world, asked), nid, action)
        assert r.status_code == 303 and f"run+%23{run_id}" in r.headers["location"]
        assert asked == [nid]
        row = world.state.get_novel(nid)
        assert (row["state"], row["run_id"], row["batch_id"]) == ("approved", run_id, folder)

        fetch_for_run(world, nid)
        row = world.state.get_novel(nid)
        assert row["state"] == "inbox" and Path(row["file_path"]).is_file()
        assert world.state.quota_status(run_id) == {"fantasy": (3, 3)}   # on top of a full run
        listed = progress.snapshot(world.state, run_id, cfgs=[world.cfg])["accepted"]
        assert nid in [a["id"] for a in listed]
        world.state.close()


def test_it_fills_the_place_a_short_run_was_missing(tmp_path):
    world = make(tmp_path)
    run_id, nid = rejected_in_a_run(world, wanted=3)
    assert world.state.get_run(run_id)["status"] == "short"
    press(web(world, []), nid, "approve")
    fetch_for_run(world, nid)
    assert world.state.quota_status(run_id) == {"fantasy": (3, 3)}
    assert world.state.get_run(run_id)["status"] == "finished"


def test_a_rejection_outside_every_run_is_approved_as_before(tmp_path):
    world = make(tmp_path)
    _, _ = rejected_in_a_run(world)
    nid = world.state.add_novel(url="https://novelfull.com/z.html", site="novelfull.com", title="Zed")
    press(web(world, []), nid, "reject")   # by hand ...
    with world.state.db:   # ... long after the run
        world.state.db.execute("UPDATE novels SET updated='2099-01-01T00:00:00+00:00' WHERE id=?", (nid,))
    asked = []
    press(web(world, asked), nid, "approve")
    row = world.state.get_novel(nid)
    assert (row["state"], row["run_id"], asked) == ("approved", None, [])


def test_rejecting_it_again_takes_it_out_of_the_run(tmp_path):
    world = make(tmp_path)
    _, nid = rejected_in_a_run(world)
    client = web(world, [])
    press(client, nid, "approve")
    press(client, nid, "reject")
    assert world.state.get_novel(nid)["run_id"] is None


def test_a_working_run_downloads_it_for_the_earlier_run(tmp_path):
    world = make(tmp_path, FANTASY[:3])
    old, nid = rejected_in_a_run(world)
    world.books += [cand(t, "Sci-fi") for t in SCIFI[:2]]

    class Asks(FakeReviewer):
        def review(self, title, category, chapters, defer=False):
            if not self.reviewed:   # you press Approve while this run works
                press(web(world, []), nid, "approve")
                live = runner._live_run(old, "en")
                assert live is not None
                live.request_download(nid)
            return super().review(title, category, chapters, defer)

    new = world.run({"sci-fi": 2}, Asks())
    assert world.state.get_novel(nid)["state"] == "inbox"
    assert world.state.quota_status(old) == {"fantasy": (3, 3)}
    assert new.quotas == {"sci-fi": (2, 2)}                       # it took no place of the new run
    assert len(world.downloads) == len(set(world.downloads))


def test_the_next_run_downloads_what_was_left_waiting(tmp_path):
    world = make(tmp_path)
    old, nid = rejected_in_a_run(world)
    press(web(world, []), nid, "approve")   # the app is closed before the download starts
    world.books += [cand(SCIFI[0], "Sci-fi")]
    new = world.run({"sci-fi": 1}, FakeReviewer())                # not even its category
    assert world.state.get_novel(nid)["state"] == "inbox"
    assert world.state.quota_status(old) == {"fantasy": (3, 3)}
    assert new.quotas == {"sci-fi": (1, 1)}


def test_a_duplicate_you_approve_is_downloaded_all_the_same(tmp_path):
    world = make(tmp_path)
    _, nid = rejected_in_a_run(world)
    other = book(world, FANTASY[1])
    world.state.db.execute("UPDATE novels SET title=?, author=? WHERE id=?",
                           (other["title"], other["author"], nid))
    world.state.set_stage(nid, "dedup", "reject", "same title and author")
    press(web(world, []), nid, "approve")
    world.run({"fantasy": 1}, FakeReviewer())
    assert world.state.get_novel(nid)["state"] == "inbox"


def test_it_waits_while_the_lock_is_held(tmp_path, monkeypatch):
    world = make(tmp_path)
    _, nid = rejected_in_a_run(world)
    press(web(world, []), nid, "approve")
    real, tries = runner.download_now, []

    def locked_twice(*a, **kw):
        tries.append(1)
        if len(tries) < 3:
            raise runner.RunLocked("a run holds the lock")
        real(*a, **kw)

    monkeypatch.setattr(runner, "download_now", locked_twice)
    fetch_for_run(world, nid)
    assert len(tries) == 3 and world.state.get_novel(nid)["state"] == "inbox"
