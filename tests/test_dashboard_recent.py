"""The dashboard's Recent runs columns, and no inbox mention while the inbox is hidden."""

import re

import yaml
from fastapi.testclient import TestClient

from novel_review import progress, runner
from novel_review.state import State
from novel_review.web.app import create_app
from novel_review.web.run_screens import short_run


def test_duration():
    assert progress.duration("2026-12-20T08:00:00+00:00", "2026-12-20T09:05:30+00:00") == "1h05m"
    assert progress.duration("2026-12-20T08:00:00+00:00", "2026-12-20T08:20:00+00:00") == "20m"
    assert progress.duration("bad") == "?"


def test_inbox_is_mentioned_only_when_shown(tmp_path):
    cfgp = tmp_path / "config.yaml"
    db = tmp_path / "t.db"
    with State(db) as st:
        nid = st.add_novel(url="https://novelfull.com/a", site="novelfull.com", title="A")
        st.set_state(nid, "inbox", "")
    client = TestClient(create_app(db, cfgp))
    for show in (False, True):
        cfgp.write_text(yaml.safe_dump({"categories": {"fantasy": {"genres": ["fantasy"]}},
                                        "ui": {"show_inbox": show}}) + "#" * show, encoding="utf-8")
        page = client.get("/dashboard").text
        assert ("1 waiting" in page) is show
        assert ('state-inbox' in page) is show


def test_recent_runs_offer_pause_then_resume(tmp_path):
    db = tmp_path / "t.db"
    client = TestClient(create_app(db, tmp_path / "config.yaml"))
    with State(db) as st:
        rid = st.start_run({"fantasy": 1})
    pause, resume = (f'action="/run/{rid}/{a}"' for a in ("pause", "resume"))

    def recent() -> str:
        return client.get("/dashboard").text.split("<h2>Recent runs</h2>")[1]

    assert "<th>Duration</th>" in recent()
    assert pause not in recent()  # not controlled by this server
    ctrl = runner.RunControl(language="en", sites=[])
    runner.register_control(rid, ctrl)
    try:
        assert pause in recent() and resume not in recent()
        ctrl.pause()
        assert resume in recent() and pause not in recent()
        ctrl.stop()
        assert resume not in recent() and pause not in recent()
    finally:
        runner.unregister_control(rid, ctrl)


def test_detail_page_has_a_back_button_at_the_top(tmp_path):
    db = tmp_path / "t.db"
    with State(db) as st:
        nid = st.add_novel(url="https://novelfull.com/a", site="novelfull.com", title="A")
    client = TestClient(create_app(db, tmp_path / "config.yaml"))
    page = client.get(f"/novel/{nid}").text
    assert page.index('class="back') < page.index("<h1>")
    assert "/static/back.js" in page
    assert client.get("/static/back.js").status_code == 200


def test_two_active_runs_start_folded_and_one_starts_open(tmp_path):
    db = tmp_path / "n.db"
    with State(db) as st:
        first = st.start_run({"fantasy": 3})
    client = TestClient(create_app(db))
    html = client.get("/dashboard").text
    assert f'data-run="{first}" open>' in html

    with State(db) as st:
        second = st.start_run({"fantasy-ru": 5})
    html = client.get("/dashboard").text
    for rid, wanted in ((first, 3), (second, 5)):
        assert f'data-run="{rid}">' in html
        summary = html.split(f'<summary id="run-fold-{rid}">')[1].split("</summary>")[0]
        assert f"<strong>0 / {wanted}</strong> books" in summary   # a folded run still says how far it is


def test_help_page_is_in_the_menu_and_its_links_work(tmp_path):
    client = TestClient(create_app(tmp_path / "n.db"))
    html = client.get("/help").text
    assert '<a href="/help">Help</a></nav>' in html
    assert "pipx" not in html and "novel-review run" not in html   # the app is already installed
    body = html.split('<div class="help">')[1]
    for target in set(re.findall(r'href="#([^"]+)"', body)):
        assert f'id="{target}"' in body
    for path in set(re.findall(r'href="(/[^"#]*)', body)):
        assert client.get(path).status_code == 200, path


def test_long_run_names_are_shortened_in_every_dropdown(tmp_path):
    long = "2026-12-28 fantasy-ru 17, sci-fi-ru 17, litrpg-ru 17, popadantsy-ru 17, apocalypse-ru 16"
    assert short_run("2026-12-28 fantasy 5") == "2026-12-28 fantasy 5"
    assert len(short_run(long)) <= 48 and short_run(long).endswith("\u2026")
    assert short_run(long + " (2)").endswith("\u2026 (2)") and len(short_run(long + " (2)")) <= 48

    db = tmp_path / "n.db"
    with State(db) as st:
        bids = [st.add_batch("en", name, name) for name in (long, long + " (2)")]
        nid = st.add_novel(url="https://novelfull.com/a", site="novelfull.com", title="A")
        st.set_state(nid, "rejected", "")
        st.assign_batch(nid, bids[0])
        other = st.add_novel(url="https://novelfull.com/b", site="novelfull.com", title="B")
        st.set_state(other, "inbox", "")
        st.assign_batch(other, bids[0])
    client = TestClient(create_app(db))
    for path in ("/batches", "/candidates", f"/novel/{nid}"):
        options = re.findall(r"<option[^>]*>[^<]*fantasy-ru 17[^<]*</option>", client.get(path).text)
        assert options, path
        for option in options:
            assert f'title="{long}' in option and long not in option.split(">", 1)[1], path
