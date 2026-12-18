import json
from urllib.parse import urlencode

import yaml
from fastapi.testclient import TestClient

from novel_review.filters import Candidate
from novel_review.state import State
from novel_review.web import create_app

H = {"content-type": "application/x-www-form-urlencoded"}
CFG = {"categories": {"fantasy": {"genres": ["fantasy"]}}, "default_quota": {"fantasy": 3},
       "sites": {"novelfull.com": {"adapter": "novelfull"}}}


def make(tmp_path, cfg=None, fetch=None):
    cp = tmp_path / "config.yaml"
    cp.write_text(yaml.safe_dump(cfg or CFG), encoding="utf-8")
    db = tmp_path / "t.db"
    return TestClient(create_app(db, cp, fetch=fetch)), cp, db


def post(c, path, **data):
    return c.post(path, content=urlencode(data), headers=H)


def test_add_url_queues(tmp_path):
    seen = []

    def fetch(cfg, url):
        seen.append(url)
        return Candidate(url=url, title="Injected Book", site="x.com")

    c, _, db = make(tmp_path, fetch=fetch)
    assert c.get("/add").status_code == 200
    r = post(c, "/add", url="https://x.com/book/1")
    assert "queued #" in r.text and "Injected Book" in r.text
    assert seen == ["https://x.com/book/1"]
    with State(db) as st:
        assert [n["title"] for n in st.all_novels()] == ["Injected Book"]


def test_add_url_errors(tmp_path):
    def boom(cfg, url):
        raise RuntimeError("site down")

    c, _, db = make(tmp_path, fetch=boom)
    assert "site down" in post(c, "/add", url="https://x.com/b").text
    assert "full http" in post(c, "/add", url="nonsense").text
    with State(db) as st:
        assert st.all_novels() == []


def test_config_save_writes_yaml_and_bak(tmp_path):
    c, cp, _ = make(tmp_path)
    old = cp.read_text(encoding="utf-8")
    new = yaml.safe_dump({**CFG, "default_quota": {"fantasy": 7}})
    r = post(c, "/config", yaml=new)
    assert "configuration saved" in r.text
    assert yaml.safe_load(cp.read_text(encoding="utf-8"))["default_quota"] == {"fantasy": 7}
    assert (tmp_path / "config.yaml.bak").read_text(encoding="utf-8") == old
    assert not (tmp_path / "config.yaml.tmp").exists()


def test_config_invalid_rejected_unchanged(tmp_path):
    c, cp, _ = make(tmp_path)
    old = cp.read_text(encoding="utf-8")
    bad_re = yaml.safe_dump({**CFG, "exclude": {"title_regex": ["(unclosed"]}})
    assert "bad pattern" in post(c, "/config", yaml=bad_re).text
    assert "invalid YAML" in post(c, "/config", yaml="a: [1, 2").text
    assert cp.read_text(encoding="utf-8") == old
    assert not (tmp_path / "config.yaml.bak").exists()


def test_config_site_list(tmp_path):
    idx = tmp_path / "_index.json"
    idx.write_text(json.dumps({"crawlers": [
        {"base_urls": ["https://www.novelfull.com/"], "language": "en"},
        {"base_urls": ["https://other.example/"], "language": "en", "can_search": True}]}),
        encoding="utf-8")
    c, _, _ = make(tmp_path, {**CFG, "lncrawl_index": str(idx)})
    t = c.get("/config").text
    assert "other.example" in t and "novelfull.com" in t
    assert "<td>novelfull</td>" in t and "<td>no</td>" in t
    assert "fantasy" in t


def test_config_site_list_missing_index(tmp_path):
    c, _, _ = make(tmp_path)
    assert "lncrawl_index" in c.get("/config").text
    c, _, _ = make(tmp_path, {**CFG, "lncrawl_index": str(tmp_path / "nope.json")})
    assert "Cannot read lncrawl index" in c.get("/config").text
