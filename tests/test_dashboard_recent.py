"""The dashboard's Recent runs columns, and no inbox mention while the inbox is hidden."""

import yaml
from fastapi.testclient import TestClient

from novel_review import progress, runner
from novel_review.state import State
from novel_review.web.app import create_app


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
