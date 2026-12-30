"""A new run from the web page starts at once, whatever other runs there are, or says why it did not."""
import os
import threading
import time

import pytest
from fastapi.testclient import TestClient

from novel_review import runner
from novel_review.state import State
from novel_review.web import create_app


@pytest.fixture
def web(tmp_path, monkeypatch):
    """The app with its real run starter; the run itself is a stand-in that waits until it is stopped."""
    cfg_path = tmp_path / "config.yaml"
    lib = (tmp_path / "lib").as_posix()
    cfg_path.write_text(f"categories: {{fantasy: {{genres: [fantasy]}}}}\ndownload: {{library_dir: '{lib}'}}\n",
                        encoding="utf-8")
    (tmp_path / "lib").mkdir()
    monkeypatch.setattr("novel_review.ai_review.make_client", lambda: None)

    def body(state, cfg, quotas, reviewer, discover_fn, sample_fn, download_fn, hcfg, pages, limit, sites,
             search_fn, batch_id, run_id, ctrl, resumed=False):
        try:
            while not ctrl.is_stopped():
                ctrl.checkpoint(state, run_id)
                time.sleep(0.02)
        except runner.RunStopped:
            pass
        state.finish_run(run_id, "stopped", "stopped by user")
        return runner.RunSummary(run_id)

    monkeypatch.setattr(runner, "_run_body", body)
    client = TestClient(create_app(tmp_path / "t.db", cfg_path))
    before = set(threading.enumerate())
    yield client, tmp_path / "t.db"
    with runner._ACTIVE_LOCK:
        controls = list(runner._ACTIVE_RUNS.values())
    for c in controls:
        c.stop()
    for t in set(threading.enumerate()) - before:
        t.join(5)


def start(client):
    return client.post("/run", data={"cat": "fantasy", "n_fantasy": "1"}).text


def runs(db):
    with State(db) as st:
        return [(r[0], r[1]) for r in st.db.execute("SELECT id, status FROM runs ORDER BY id")]


def test_the_new_run_is_on_the_dashboard_when_you_get_there(web):
    client, db = web
    page = start(client)
    (rid, status), = runs(db)
    assert status == "running" and f"#{rid}" in page and "run started" in page


@pytest.mark.parametrize("paused", [False, True])
def test_the_new_run_goes_beside_one_that_is_there(web, paused):
    client, db = web
    start(client)
    (first, _), = runs(db)
    if paused:
        client.post(f"/run/{first}/pause")
    page = start(client)
    (_, old), (second, new) = runs(db)
    assert (old, new) == ("paused" if paused else "running", "running")
    assert f'data-run="{first}"' in page and f'data-run="{second}"' in page and "run started" in page
    assert runner.get_control(first) and runner.get_control(second)


def test_a_paused_run_can_still_be_resumed_beside_the_new_one(web):
    client, db = web
    start(client)
    (first, _), = runs(db)
    client.post(f"/run/{first}/pause")
    start(client)
    assert f"resumed run #{first}" in client.post(f"/run/{first}/resume").text


def test_a_download_outside_a_run_does_not_hold_the_new_run_up(web, tmp_path):
    client, db = web
    (tmp_path / "lib" / "_run.lock").write_text(str(os.getpid()))
    assert "run started" in start(client)
    assert [status for _, status in runs(db)] == ["running"]


def test_a_run_that_cannot_begin_is_reported(web, monkeypatch):
    client, db = web

    def broken(*a, **k):
        raise OSError("the library folder cannot be written")

    monkeypatch.setattr(runner, "_mark_run", broken)
    page = start(client)
    assert "could not start the run" in page and "cannot be written" in page and "run started" not in page
    assert runs(db) == []


def test_the_form_says_it_is_starting_and_loads_the_script_that_shows_it(web):
    client, _ = web
    page = client.get("/run").text
    assert 'data-busy="Starting the run' in page and "/static/busy.js" in page
    assert client.get("/static/busy.js").status_code == 200
