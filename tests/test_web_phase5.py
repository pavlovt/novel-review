from urllib.parse import urlencode

import pytest
import yaml
from fastapi.testclient import TestClient

from novel_review.state import State
from novel_review.web import create_app

H = {"content-type": "application/x-www-form-urlencoded"}


class Env:
    def __init__(self, tmp_path):
        self.lib = tmp_path / "lib"
        self.db = tmp_path / "t.db"
        cfgp = tmp_path / "config.yaml"
        cfgp.write_text(yaml.safe_dump({
            "categories": {"fantasy": {"genres": ["fantasy"]}, "apocalypse": {"genres": ["apocalypse"]}},
            "download": {"library_dir": str(self.lib)},
            "default_quota": {"fantasy": 3},
        }), encoding="utf-8")
        self.started, self.opened = [], []
        self.client = TestClient(create_app(
            self.db, cfgp, run_starter=lambda *a: self.started.append(a),
            opener=self.opened.append))

    def post(self, path, **data):
        body = urlencode(data, doseq=True)
        return self.client.post(path, content=body, headers=H, follow_redirects=True)

    def inbox_book(self, st, n=1, title=None):
        nid = st.add_novel(url=f"https://x.com/{n}", site="x.com", title=title or f"Book {n}")
        f = self.lib / "en" / "_inbox" / f"book{n}.epub"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"epub")
        st.set_state(nid, "inbox", file_path=str(f))
        return nid, f


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def test_inbox_card_and_accept(env):
    with State(env.db) as st:
        nid, f = env.inbox_book(st, title="Tale <b>x</b>")
        st.add_score(nid, "haiku", {}, 8.5, "great <i>prose</i>")
    r = env.client.get("/inbox")
    assert "book1.epub" in r.text and "8.5" in r.text and "x.com" in r.text
    assert "<b>x</b>" not in r.text and "&lt;i&gt;prose" in r.text
    env.post("/shelves/create", name="Fav")
    with State(env.db) as st:
        sid = st.shelves()[0]["id"]
    r = env.post("/inbox/action", action="accept", id=nid, shelf=sid)
    assert "accept: 1 done" in r.text
    # Book stays in its batch folder AND in the inbox UI with a shelf badge.
    assert f.is_file() and (env.lib / "en" / "Fav" / "book1.epub").is_file()
    assert "Fav" in r.text and "book1.epub" in r.text
    with State(env.db) as st:
        assert st.get_novel(nid)["state"] == "inbox"
        assert [e["shelf_id"] for e in st.novel_shelves(novel_id=nid)] == [sid]


def test_discard_bulk_undo_and_delete_needs_confirm(env):
    with State(env.db) as st:
        a, b = env.inbox_book(st, 1)[0], env.inbox_book(st, 2)[0]
    env.post("/inbox/action", action="discard", id=[a, b])
    assert (env.lib / "en" / "_discarded" / "book1.epub").is_file() and (env.lib / "en" / "_discarded" / "book2.epub").is_file()
    env.post("/inbox/action", action="undo", id=a)
    assert (env.lib / "en" / "_inbox" / "added by hand" / "book1.epub").is_file()
    assert "Yes, delete" in env.client.get("/inbox/delete-discarded").text
    env.post("/inbox/delete-discarded")  # no confirmation
    assert (env.lib / "en" / "_discarded" / "book2.epub").is_file()
    r = env.post("/inbox/delete-discarded", confirm="yes")
    assert "deleted 1" in r.text and not (env.lib / "en" / "_discarded" / "book2.epub").exists()


def test_accept_without_shelf_and_open(env):
    with State(env.db) as st:
        nid, f = env.inbox_book(st)
    assert "choose a shelf" in env.post("/inbox/action", action="accept", id=nid).text
    env.post("/inbox/action", action="open", id=nid)
    assert env.opened == [str(f)]
    assert "no novel with id 99" in env.post("/inbox/action", action="discard", id=99).text


def test_shelves_crud_and_errors(env):
    assert "Fav" in env.post("/shelves/create", name="Fav").text
    assert "already exists" in env.post("/shelves/create", name="fav").text
    assert "must not be empty" in env.post("/shelves/create", name="_x").text
    with State(env.db) as st:
        sid = st.shelves()[0]["id"]
        nid, f = env.inbox_book(st)
    env.post("/shelves/create", name="Other")
    with State(env.db) as st:
        other = next(s["id"] for s in st.shelves() if s["name"] == "Other")
    env.post("/inbox/action", action="accept", id=nid, shelf=sid)
    assert "Book 1" in env.client.get("/shelves").text
    assert "is not empty" in env.post(f"/shelves/{sid}/delete").text
    assert "book moved" in env.post("/shelves/move", id=nid, shelf=other, from_shelf=sid).text
    assert (env.lib / "en" / "Other" / "book1.epub").is_file()
    assert f.is_file()
    assert "shelf renamed" in env.post(f"/shelves/{other}/rename", name="Renamed").text
    assert (env.lib / "en" / "Renamed" / "book1.epub").is_file()
    assert "shelf deleted" in env.post(f"/shelves/{sid}/delete").text
    assert "no shelf" in env.post("/shelves/999/delete").text


def test_multi_shelf_copy_and_remove_in_web(env):
    env.post("/shelves/create", name="First")
    env.post("/shelves/create", name="Second")
    with State(env.db) as st:
        shelves = {s["name"]: s["id"] for s in st.shelves()}
        nid, f = env.inbox_book(st, title="Dual Tale")
        bid = st.add_batch("en", "", "2026-12-20 dual")
        st.set_novel_batch(nid, bid)

    r1 = env.post("/inbox/action", action="accept", id=nid, shelf=shelves["First"])
    assert "accept: 1 done" in r1.text
    r2 = env.post("/inbox/action", action="accept", id=nid, shelf=shelves["Second"])
    assert "accept: 1 done" in r2.text
    r_dup = env.post("/inbox/action", action="accept", id=nid, shelf=shelves["First"])
    assert "already on shelf" in r_dup.text

    # Batch file and both shelf copies exist.
    assert f.is_file()
    assert (env.lib / "en" / "First" / "book1.epub").is_file()
    assert (env.lib / "en" / "Second" / "book1.epub").is_file()

    # Inbox shows both shelf badges.
    inbox_html = env.client.get("/inbox").text
    assert "Dual Tale" in inbox_html
    assert '<span class="state state-shelved">First</span>' in inbox_html
    assert '<span class="state state-shelved">Second</span>' in inbox_html

    # Shelves page lists the book under both shelves and batch bar counts it once.
    shelves_html = env.client.get("/shelves").text
    assert shelves_html.count("Dual Tale") == 2
    assert "2026-12-20 dual (1)" in shelves_html

    # Remove from First deletes only First's copy.
    rem = env.post("/shelves/remove", id=nid, shelf=shelves["First"])
    assert "removed from shelf" in rem.text
    assert not (env.lib / "en" / "First" / "book1.epub").exists()
    assert (env.lib / "en" / "Second" / "book1.epub").is_file()
    assert f.is_file()


def test_duplicates_same_and_different(env):
    with State(env.db) as st:
        ids = [st.add_novel(url=f"https://s.com/{i}", site=f"s{i}.com", title=f"T{i}",
                            synopsis="syn <b>", chapters=10 + i) for i in range(4)]
        st.link_duplicates(ids[0], ids[1], "possible")
        st.link_duplicates(ids[2], ids[3], "possible")
    r = env.client.get("/duplicates")
    assert "T0" in r.text and "T3" in r.text and "s1.com" in r.text and "syn &lt;b&gt;" in r.text
    env.post("/duplicates/resolve", a=ids[0], b=ids[1], answer="same")
    env.post("/duplicates/resolve", a=ids[2], b=ids[3], answer="different")
    with State(env.db) as st:
        assert st.get_link(ids[0], ids[1]) == "same" and st.get_link(ids[2], ids[3]) == "different"
        assert st.get_novel(ids[1])["state"] == "rejected"
        assert st.get_novel(ids[0])["state"] == "candidate"
        assert st.get_novel(ids[3])["state"] == "candidate"
    assert "No possible duplicates" in env.client.get("/duplicates").text
    assert "invalid" in env.post("/duplicates/resolve", a=1, b=2, answer="x").text


def test_dashboard_progress_and_no_topup(env):
    with State(env.db) as st:
        rid = st.start_run({"fantasy": 3, "apocalypse": 2})
        st.add_to_quota(rid, "fantasy", 2)
        env.inbox_book(st)
    r = env.client.get("/dashboard")
    assert "fantasy 2 / 3" in r.text and "apocalypse 0 / 2" in r.text
    assert "waiting</a>" not in r.text  # the inbox is hidden by default
    assert "Top up" not in r.text
    assert env.client.post("/run/topup", content=f"run_id={rid}", headers=H).status_code == 404
    assert not env.started


def test_dashboard_without_runner(tmp_path):
    db = tmp_path / "t.db"
    with State(db) as st:
        st.start_run({"fantasy": 3})
    c = TestClient(create_app(db, tmp_path / "config.yaml"))
    r = c.get("/dashboard")
    assert r.status_code == 200 and "Top up" not in r.text


def test_new_run_calls_starter(env):
    r = env.client.get("/run")
    assert 'value="en" selected' in r.text
    assert "fantasy" in r.text and "apocalypse" in r.text
    assert 'name="n_fantasy"' not in r.text and 'data-run-quotas hidden' in r.text
    r = env.post("/run", cat=["fantasy", "apocalypse"], n_fantasy="4", n_apocalypse="2", site=["x.com"])
    assert env.started[-1][2:] == ({"fantasy": 4, "apocalypse": 2}, ["x.com"])
    assert "run started" in r.text and "Dashboard" in r.text
    n = len(env.started)
    assert "tick at least one" in env.post("/run").text
    assert "whole number" in env.post("/run", cat="fantasy", n_fantasy="abc").text
    assert len(env.started) == n


def test_missing_config_is_message_not_500(tmp_path):
    db = tmp_path / "t.db"
    c = TestClient(create_app(db, tmp_path / "nope.yaml"))
    assert c.get("/run").status_code == 200
    r = c.post("/shelves/create", content="name=A", headers=H)
    assert r.status_code == 200 and "cannot load config" in r.text


def test_inbox_shows_stage_progress_and_detail_shows_stage_data(env):
    with State(env.db) as st:
        nid, _ = env.inbox_book(st)
        st.set_stage(nid, "stage1", "pass")
        st.set_stage(nid, "stage2_ai", "pass", "fits", {"fits_category": True, "unsure": False})
        st.set_stage(nid, "stage4", "pass", data={"metrics": {"mtl_score": 0.1234, "chapters": 4}})
        st.set_stage(nid, "stage5", "pass", "good prose", {"total": 7.5, "model": "m"})
    html = env.client.get("/inbox").text
    assert html.count('class="stage stage-pass"') == 7  # 6 pipeline stages (two inferred) + download
    detail = env.client.get(f"/novel/{nid}").text
    assert "Text checks" in detail and "mtl_score" in detail and "0.12" in detail
    assert "fits_category" in detail and "good prose" in detail


def test_stage_without_result_is_not_run(env):
    with State(env.db) as st:
        nid = st.add_novel(url="https://x.com/9", site="x.com", title="Fresh")
        st.set_stage(nid, "stage1", "reject", "only 3 chapters")
    detail = env.client.get(f"/novel/{nid}").text
    assert "only 3 chapters" in detail and "not run" in detail


def test_default_run_starter_passes_the_ticked_sites(env, tmp_path, monkeypatch):
    import anthropic

    from novel_review import runner
    from novel_review.web import run_screens as screens
    calls = []
    monkeypatch.setattr(anthropic, "Anthropic", lambda: object())
    monkeypatch.setattr(runner, "run", lambda st, cfg, quotas, reviewer, **kw: calls.append((quotas, kw)))

    class Now:  # runs the thread body at once
        def __init__(self, target, daemon=None):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(screens.threading, "Thread", Now)
    cfgp = tmp_path / "config.yaml"
    screens.default_run_starter(env.db, cfgp, {"fantasy": 2}, ["x.com"])
    screens.default_run_starter(env.db, cfgp, {"fantasy": 2}, [])
    assert calls == [({"fantasy": 2}, {"sites": ["x.com"], "batch_name": "", "batch_id": None}),
                     ({"fantasy": 2}, {"sites": None, "batch_name": "", "batch_id": None})]


def test_detail_shows_the_kept_chapters_of_a_rejected_book_and_lets_you_take_it(env):
    with State(env.db) as st:
        nid = st.add_novel(url="https://x.com/9", site="x.com", title="Second Thoughts")
        st.save_samples(nid, [(1, "The Start", "Line one <b>bold</b>"), (400, "", "Late chapter")])
        st.set_state(nid, "rejected", "stage5: AI 3.9")
    r = env.client.get(f"/novel/{nid}")
    assert "Sample chapters" in r.text and "Chapter 1: The Start" in r.text and "Chapter 400" in r.text
    assert "Line one &lt;b&gt;bold&lt;/b&gt;" in r.text                  # shown as text, not markup
    assert "Approve" in r.text and "Download now" in r.text
    env.post(f"/novel/{nid}/action", action="approve")
    with State(env.db) as st:
        assert st.get_novel(nid)["state"] == "approved"


def test_detail_without_samples_says_so(env):
    with State(env.db) as st:
        nid = st.add_novel(url="https://x.com/8", site="x.com", title="Never Sampled")
        st.set_state(nid, "rejected", "stage1: only 19 chapters")
    assert "None kept" in env.client.get(f"/novel/{nid}").text


def test_dashboard_snapshots_only_active_runs(env, monkeypatch):
    from novel_review.web import run_screens as screens
    calls = []
    real = screens.progress.snapshot
    monkeypatch.setattr(screens.progress, "snapshot",
                        lambda st, rid, **kw: calls.append(rid) or real(st, rid, **kw))
    with State(env.db) as st:
        st.finish_run(st.start_run({"fantasy": 1}), "done")
    assert env.client.get("/dashboard").status_code == 200
    assert calls == []
    with State(env.db) as st:
        rid = st.start_run({"fantasy": 1})
    assert env.client.get("/dashboard").status_code == 200
    assert calls == [rid]
