import os
import zipfile
from urllib.parse import urlencode

import pytest
import yaml
from fastapi.testclient import TestClient

from novel_review import cli, library, runner
from novel_review.config import load_config
from novel_review.state import State
from novel_review.web import create_app
from novel_review.web.insight_screens import ai_vs_you

H = {"content-type": "application/x-www-form-urlencoded"}


class Env:
    def __init__(self, tmp_path):
        self.lib = tmp_path / "lib"
        self.db = tmp_path / "t.db"
        self.cfgp = tmp_path / "config.yaml"
        self.cfgp.write_text(yaml.safe_dump({
            "categories": {"fantasy": {"genres": ["fantasy"]}, "sci-fi": {"genres": ["sci-fi"]}},
            "download": {"library_dir": str(self.lib)},
            "review": {"accept_at": 7.0},
        }), encoding="utf-8")
        self.downloads = []
        self.client = TestClient(create_app(
            self.db, self.cfgp, run_starter=lambda *a: None,
            downloader=lambda db, cfg, nid: self.downloads.append(nid)))

    def post(self, path, **data):
        return self.client.post(path, content=urlencode(data, doseq=True), headers=H,
                                follow_redirects=True)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def test_ai_vs_you_counts_agreement(env):
    assert "No decisions" in env.client.get("/ai-vs-you").text
    with State(env.db) as st:
        ids = [st.add_novel(url=f"https://x.com/{i}", site="x.com", title=f"Book <{i}>")
               for i in range(4)]
        st.add_decision(ids[0], "accept", ai_total=8.5)    # AI agrees
        st.add_decision(ids[1], "discard", ai_total=7.5)   # AI disagrees
        st.add_decision(ids[2], "approve", ai_total=4.0)   # superseded by the next line
        st.add_decision(ids[2], "reject", ai_total=4.0)    # AI agrees
        st.add_decision(ids[3], "accept")                  # no AI score: left out
        ctx_total = ai_vs_you(st, 7.0)
    assert (ctx_total["agree"], ctx_total["total"]) == (2, 3)
    r = env.client.get("/ai-vs-you")
    assert "<strong>2 of 3</strong>" in r.text and r.text.count("<circle") == 3
    assert "Book &lt;0&gt;" in r.text and "Book <0>" not in r.text
    assert "8.0</td><td>3 of 3" in r.text  # a threshold of 8 would match every decision


def test_dashboard_events_stream_ends_when_no_run_is_going(env):
    with State(env.db) as st:
        rid = st.start_run({"fantasy": 3})
        st.add_to_quota(rid, "fantasy")
        st.finish_run(rid, "short", "fantasy: found 1 of 3")
    r = env.client.get("/dashboard/events")
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.text.startswith("retry: 5000\n\nevent: dashboard\ndata: ")
    assert "data: <ul><li>fantasy 1 / 3</li></ul>" in r.text and r.text.endswith("\n\n")
    page = env.client.get("/dashboard").text
    assert 'sse-connect="/dashboard/events"' in page and "fantasy 1 / 3" in page
    assert "/static/htmx.min.js" in page and "/static/pico.min.css" in page
    for f in ("htmx.min.js", "sse.js", "pico.min.css"):
        assert env.client.get(f"/static/{f}").status_code == 200


def test_dashboard_events_resend_on_change_while_running(env, monkeypatch):
    import asyncio
    sleeps = []

    async def fake_sleep(secs):
        sleeps.append(secs)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    with State(env.db) as st:
        rid = st.start_run({"fantasy": 2})
    route = next(r for r in env.client.app.routes if getattr(r, "path", "") == "/dashboard/events")

    async def collect():
        resp = await route.endpoint(poll_seconds=0.01)
        chunks = []
        async for chunk in resp.body_iterator:
            chunks.append(chunk)
            if len(chunks) == 2:        # retry line + first event; now the run makes progress
                with State(env.db) as st:
                    st.add_to_quota(rid, "fantasy")
            if len(chunks) == 3:
                with State(env.db) as st:
                    st.finish_run(rid, "short")
        return chunks

    chunks = asyncio.run(collect())
    assert len(chunks) == 4
    assert sleeps and all(s == 1.0 for s in sleeps)
    assert "fantasy 0 / 2" in chunks[1] and "fantasy 1 / 2" in chunks[2] and "short" in chunks[3]


def test_the_dashboard_is_built_again_only_when_something_changed(env, monkeypatch):
    import asyncio

    from novel_review import progress
    from novel_review.web import run_screens

    async def fake_sleep(secs):
        pass

    built = []
    snapshot = progress.snapshot
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(run_screens.time, "time", lambda: 1e9)   # the minute does not turn in the test
    monkeypatch.setattr(progress, "snapshot", lambda *a, **k: built.append(1) or snapshot(*a, **k))
    with State(env.db) as st:
        rid = st.start_run({"fantasy": 2})
    route = next(r for r in env.client.app.routes if getattr(r, "path", "") == "/dashboard/events")

    async def collect():
        resp = await route.endpoint(poll_seconds=0.01)
        chunks = []
        async for chunk in resp.body_iterator:
            chunks.append(chunk)
            if len(chunks) == 5:        # three updates with nothing new, then the run ends
                with State(env.db) as st:
                    st.finish_run(rid, "short")
        return chunks

    chunks = asyncio.run(collect())
    assert len(chunks) == 6 and len(built) == 1          # the ended run is not active: no snapshot of it
    assert [("event: dashboard" in c) for c in chunks[1:]] == [True, False, False, False, True]
    assert all("event: tick" in c for c in chunks[1:])


def test_download_now(env):
    with State(env.db) as st:
        nid = st.add_novel(url="https://x.com/1", site="x.com", title="One")
        st.add_score(nid, "haiku", {}, 6.0, "ok")
        done = st.add_novel(url="https://x.com/2", site="x.com", title="Two")
        st.set_state(done, "rejected")
    assert "Download now" in env.client.get(f"/novel/{nid}").text
    assert "Download now" in env.client.get(f"/novel/{done}").text       # a rejected book can still be taken
    with State(env.db) as st:
        st.set_state(done, "inbox")
    assert "Download now" not in env.client.get(f"/novel/{done}").text   # one that has arrived cannot
    env.post(f"/novel/{nid}/action", action="download")
    assert env.downloads == [nid]
    with State(env.db) as st:
        assert st.get_novel(nid)["state"] == "approved"
        assert [(d["decision"], d["ai_total"]) for d in st.decisions(nid)] == [("approve", 6.0)]
    assert env.post(f"/novel/{done}/action", action="download").status_code == 400
    assert env.downloads == [nid]


def test_download_now_shows_started_and_result_status(env):
    from novel_review.web import app as web_app

    with State(env.db) as st:
        nid = st.add_novel(url="https://x.com/10", site="x.com", title="Status Book")
    r = env.post(f"/novel/{nid}/action", action="download")
    assert "Download started" in r.text

    # While in flight, status endpoint keeps polling.
    with web_app._DOWNLOADING_LOCK:
        web_app._DOWNLOADING.add(nid)
    try:
        assert "hx-get" in env.client.get(f"/novel/{nid}").text
        assert "Downloading" in env.client.get(f"/novel/{nid}/download-status").text
    finally:
        with web_app._DOWNLOADING_LOCK:
            web_app._DOWNLOADING.discard(nid)

    # Manual hold result.
    with State(env.db) as st:
        st.set_stage(nid, "manual", "hold", "no free copy on samlib")
    assert "no free copy on samlib" in env.client.get(f"/novel/{nid}/download-status").text

    # Error result.
    with State(env.db) as st:
        st.set_stage(nid, "error", "hold", "connection timed out")
    assert "connection timed out" in env.client.get(f"/novel/{nid}/download-status").text

    # Success result.
    with State(env.db) as st:
        st.clear_stages(nid, ["error", "manual"])
        st.set_state(nid, "inbox", file_path="C:/lib/Status Book.epub")
    ok = env.client.get(f"/novel/{nid}/download-status").text
    assert "Download succeeded" in ok and "Status Book.epub" in ok


def test_runner_download_now_moves_to_inbox_and_respects_lock(env, tmp_path):
    cfg = load_config(env.cfgp)
    with State(env.db) as st:
        nid = st.add_novel(url="x.com/1", site="x.com", title="One")
        seen = []

        def fake(url, out, rate_limit=None):
            seen.append(url)
            out.mkdir(parents=True, exist_ok=True)
            (out / "b.epub").write_bytes(b"epub")
            return out / "b.epub"

        lock = tmp_path / "run.lock"
        lock.write_text(str(os.getpid()))      # held by a live process
        with pytest.raises(runner.RunLocked):
            runner.download_now(st, cfg, nid, fake, lock_path=lock)
        assert lock.exists() and not seen
        assert st.get_stage(nid, "error") is None      # a lock refusal is not a download failure
        lock.unlink()
        runner.download_now(st, cfg, nid, fake, lock_path=lock)
        novel = st.get_novel(nid)
    assert seen == ["https://x.com/1"] and novel["state"] == "inbox"
    assert (env.lib / "en" / "_inbox" / "added by hand" / "One.epub").is_file() and not lock.exists()


def test_candidate_filters_category_stage_verdict(env):
    with State(env.db) as st:
        a = st.add_novel(url="https://x.com/a", site="x.com", title="Alpha", genres=["fantasy"])
        b = st.add_novel(url="https://x.com/b", site="x.com", title="Beta", genres=["sci-fi"])
        st.add_novel(url="https://x.com/c", site="x.com", title="Gamma", genres=["fantasy"])
        st.set_stage(a, "stage1", "pass")
        st.set_stage(a, "stage5", "reject", "weak prose")
        st.set_stage(b, "stage1", "reject", "low rating")

    def titles(**params):
        text = env.client.get("/candidates", params=params).text
        return {t for t in ("Alpha", "Beta", "Gamma") if f">{t}</a>" in text}

    assert titles(category="fantasy") == {"Alpha", "Gamma"}
    assert titles(stage="stage5") == {"Alpha"}
    assert titles(verdict="reject") == {"Alpha", "Beta"}
    assert titles(stage="stage1", verdict="reject") == {"Beta"}
    assert titles(category="sci-fi", verdict="pass") == set()
    assert titles() == {"Alpha", "Beta", "Gamma"}


def test_cover_from_epub_and_inbox_card(env):
    env.lib.mkdir()
    with_cover, without = env.lib / "a.epub", env.lib / "b.epub"
    with zipfile.ZipFile(with_cover, "w") as z:
        z.writestr("OEBPS/images/first.png", b"first")
        z.writestr("OEBPS/images/Cover.jpg", b"jpegdata")
    with zipfile.ZipFile(without, "w") as z:
        z.writestr("OEBPS/ch1.xhtml", "<p>hi</p>")
    assert library.cover_image(with_cover) == (b"jpegdata", "image/jpeg")
    assert library.cover_image(without) is None
    assert library.cover_image(env.lib / "missing.epub") is None
    with State(env.db) as st:
        a = st.add_novel(url="https://x.com/a", site="x.com", title="A")
        st.set_state(a, "inbox", file_path=str(with_cover))
        b = st.add_novel(url="https://x.com/b", site="x.com", title="B")
        st.set_state(b, "inbox", file_path=str(without))
    r = env.client.get(f"/cover/{a}")
    assert r.content == b"jpegdata" and r.headers["content-type"] == "image/jpeg"
    assert env.client.get(f"/cover/{b}").status_code == 404
    assert env.client.get("/cover/999").status_code == 404
    assert f'src="/cover/{a}"' in env.client.get("/inbox").text


def test_cli_status(env, capsys):
    args = ["--config", str(env.cfgp), "--db", str(env.db), "status"]
    assert cli.main(args) == 0
    assert "no runs yet" in capsys.readouterr().out
    with State(env.db) as st:
        rid = st.start_run({"fantasy": 3})
        st.add_to_quota(rid, "fantasy", 2)
        nid = st.add_novel(url="https://x.com/1", site="x.com", title="One")
        st.set_state(nid, "inbox")
    env.lib.mkdir(parents=True, exist_ok=True)
    (env.lib / "_run.lock").write_text(str(os.getpid()))     # the run is really going
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert f"run #{rid}: running" in out and "fantasy: 2 / 3" in out
    assert "novels: inbox 1" in out and "inbox: 1 waiting" in out


def test_candidates_total_counts_matches_after_the_filters(env):
    with State(env.db) as st:
        a = st.add_novel(url="https://x.com/a", site="x.com", title="Alpha")
        st.add_novel(url="https://x.com/b", site="x.com", title="Beta")
        st.set_stage(a, "stage5", "reject", "weak prose")
    assert env.client.get("/candidates").context["total"] == 2
    assert env.client.get("/candidates", params={"stage": "stage5"}).context["total"] == 1
    assert env.client.get("/candidates", params={"verdict": "pass"}).context["total"] == 0
    assert "<h1>Candidates (2)</h1>" in env.client.get("/candidates").text            # and the page shows it
    assert "<h1>Candidates (1)</h1>" in env.client.get("/candidates", params={"stage": "stage5"}).text
