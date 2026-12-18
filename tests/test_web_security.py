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
    args = type("A", (), {"db": "d.db", "config": "c.yaml", "host": host, "port": 8000})()
    assert cli.cmd_serve(args, None) == 0
    assert seen.get("allowed_hosts") == expected and seen["run"]["host"] == host
    assert ("no password" in capsys.readouterr().out) == (expected is None)
