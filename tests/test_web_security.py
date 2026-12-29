import pytest
from fastapi.testclient import TestClient

from novel_review import cli
from novel_review.state import State
from novel_review.web import create_app

FORM = {"content-type": "application/x-www-form-urlencoded"}


@pytest.fixture
def client(tmp_path):
    db = tmp_path / "t.db"
    with State(db) as st:
        st.add_novel(url="https://a.com/x", site="a.com", title="Alpha")
    return TestClient(create_app(db, tmp_path / "config.yaml"), base_url="http://127.0.0.1:8000")


def reject(client, **headers):
    return client.post("/novel/1/action", content="action=reject", headers={**FORM, **headers},
                       follow_redirects=False)


def state(client):
    with State(client.app.state.db_path) as st:
        return st.get_novel(1)["state"]


@pytest.mark.parametrize("headers", [
    {"Origin": "https://evil.example"},
    {"Origin": "null"},
    {"Origin": "http://localhost:8000"},                    # another name for the same machine
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
])
def test_cross_site_posts_are_refused_and_change_nothing(client, headers):
    assert reject(client, **headers).status_code == 403
    assert state(client) == "candidate"


@pytest.mark.parametrize("headers", [
    {},                                                     # curl, scripts, the test client
    {"Origin": "http://127.0.0.1:8000"},
    {"Origin": "http://127.0.0.1:8000", "Sec-Fetch-Site": "same-origin"},
    {"Sec-Fetch-Site": "none"},
])
def test_same_origin_and_non_browser_posts_work(client, headers):
    assert reject(client, **headers).status_code == 303
    assert state(client) == "rejected"


def test_reads_are_not_checked(client):
    assert client.get("/", headers={"Origin": "https://evil.example"}).status_code == 200


def test_host_check_is_off_by_default_and_on_when_asked(tmp_path):
    db = tmp_path / "t.db"
    open_app = TestClient(create_app(db, tmp_path / "c.yaml"), base_url="http://rebind.example")
    assert open_app.get("/").status_code == 200
    guarded = TestClient(create_app(db, tmp_path / "c.yaml", allowed_hosts=["127.0.0.1", "localhost"]),
                         base_url="http://rebind.example")
    assert guarded.get("/").status_code == 400
    ok = TestClient(create_app(db, tmp_path / "c.yaml", allowed_hosts=["127.0.0.1", "localhost"]),
                    base_url="http://localhost:8000")
    assert ok.get("/").status_code == 200


@pytest.mark.parametrize("host,expected", [("127.0.0.1", ["127.0.0.1", "localhost", "[::1]"]),
                                           ("localhost", ["127.0.0.1", "localhost", "[::1]"]),
                                           ("0.0.0.0", None), ("192.168.1.5", None)])
def test_serve_guards_hosts_only_on_loopback(monkeypatch, capsys, host, expected):
    import uvicorn
    seen = {}
    monkeypatch.setattr("novel_review.web.create_app",
                        lambda db, cfg, **kw: seen.update(kw) or "app")
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(run=kw))
    if expected is None:
        args = type("A", (), {"db": "d.db", "config": "c.yaml", "host": host, "port": 8000})()
        assert cli.cmd_serve(args, None) == 2
        assert "--allow-remote" in capsys.readouterr().out
        assert "run" not in seen
        args = type("A", (), {"db": "d.db", "config": "c.yaml", "host": host, "port": 8000,
                              "allow_remote": True})()
        assert cli.cmd_serve(args, None) == 0
        assert seen.get("allowed_hosts") is None and seen["run"]["host"] == host
        assert "no password" in capsys.readouterr().out
    else:
        args = type("A", (), {"db": "d.db", "config": "c.yaml", "host": host, "port": 8000})()
        assert cli.cmd_serve(args, None) == 0
        assert seen.get("allowed_hosts") == expected and seen["run"]["host"] == host
        assert "no password" not in capsys.readouterr().out


def _make_sec_env(tmp_path):
    import yaml

    lib = tmp_path / "lib"
    lib.mkdir(parents=True, exist_ok=True)
    db = tmp_path / "t.db"
    cfgp = tmp_path / "config.yaml"
    cfgp.write_text(yaml.safe_dump({
        "categories": {"fantasy": {"genres": ["fantasy"]}},
        "download": {"library_dir": str(lib)},
    }), encoding="utf-8")
    opened = []
    client = TestClient(create_app(db, cfgp, opener=opened.append), base_url="http://127.0.0.1:8000")
    return lib, db, cfgp, opened, client


def test_inbox_open_and_open_file_reject_bad_paths(tmp_path):
    from novel_review.library import LibraryError
    from novel_review.web.run_screens import open_file

    lib, db, _cfgp, opened, client = _make_sec_env(tmp_path)
    inside_epub = lib / "good.epub"
    inside_epub.write_bytes(b"epub")
    inside_txt = lib / "bad.txt"
    inside_txt.write_bytes(b"txt")
    outside_epub = tmp_path / "outside.epub"
    outside_epub.write_bytes(b"epub")

    with State(db) as st:
        n_ok = st.add_novel(url="https://a.com/ok", site="a.com", title="Ok")
        st.set_state(n_ok, "inbox", file_path=str(inside_epub))
        n_txt = st.add_novel(url="https://a.com/txt", site="a.com", title="Txt")
        st.set_state(n_txt, "inbox", file_path=str(inside_txt))
        n_out = st.add_novel(url="https://a.com/out", site="a.com", title="Out")
        st.set_state(n_out, "inbox", file_path=str(outside_epub))

    r_ok = client.post("/inbox/action", content=f"action=open&id={n_ok}", headers=FORM,
                       follow_redirects=False)
    assert r_ok.status_code == 303 and opened == [str(inside_epub)]

    for nid in (n_txt, n_out):
        r = client.post("/inbox/action", content=f"action=open&id={nid}", headers=FORM,
                        follow_redirects=False)
        assert r.status_code == 303 and "err=" in r.headers["location"]
    assert opened == [str(inside_epub)]

    for bad in ("", str(inside_txt), str(lib / "missing.epub")):
        with pytest.raises(LibraryError):
            open_file(bad)


def test_inbox_open_and_open_file_reject_symlinks(tmp_path):
    from novel_review.library import LibraryError
    from novel_review.web.run_screens import open_file

    lib, db, _cfgp, opened, client = _make_sec_env(tmp_path)
    target = tmp_path / "target.epub"
    target.write_bytes(b"epub")
    link = lib / "link.epub"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as e:
        pytest.skip(f"symlink creation not permitted: {e}")

    with pytest.raises(LibraryError):
        open_file(str(link))

    with State(db) as st:
        n_sym = st.add_novel(url="https://a.com/sym", site="a.com", title="Sym")
        st.set_state(n_sym, "inbox", file_path=str(link))
    r = client.post("/inbox/action", content=f"action=open&id={n_sym}", headers=FORM,
                    follow_redirects=False)
    assert r.status_code == 303 and "err=" in r.headers["location"]
    assert opened == []


@pytest.mark.parametrize("raw,expected", [
    (0, 1.0),
    (-5, 1.0),
    (999, 60.0),
    (float("nan"), 2.0),
])
def test_dashboard_events_clamps_poll_seconds_and_offloads_ctx(tmp_path, monkeypatch, raw, expected):
    import asyncio

    _lib, db, _cfgp, _opened, client = _make_sec_env(tmp_path)
    with State(db) as st:
        rid = st.start_run({"fantasy": 1})

    sleeps = []
    threaded = []
    orig_to_thread = asyncio.to_thread

    async def fake_sleep(secs):
        sleeps.append(secs)
        with State(db) as st:
            st.finish_run(rid, "short")

    async def spy_to_thread(fn, *args, **kwargs):
        threaded.append(fn.__name__)
        return await orig_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(asyncio, "to_thread", spy_to_thread)

    route = next(r for r in client.app.routes if getattr(r, "path", "") == "/dashboard/events")

    async def run():
        resp = await route.endpoint(poll_seconds=raw)
        return [chunk async for chunk in resp.body_iterator]

    chunks = asyncio.run(run())
    assert len(chunks) >= 2
    assert sleeps == [expected]
    assert threaded and all(name == "build" for name in threaded)   # it builds the page: off the loop
