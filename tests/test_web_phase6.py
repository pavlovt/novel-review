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


RU_CFG = {
    "language": "ru",
    "categories": {"fantasy-ru": {"genres": ["Фэнтези"]}},
    "default_quota": {"fantasy-ru": 3},
    "sites": {"author.today": {"adapter": "authortoday"}},
}


def test_config_ru_get_absent_and_present(tmp_path):
    c, _, _ = make(tmp_path)
    r = c.get("/config?lang=ru")
    assert r.status_code == 200
    assert "does not exist yet" in r.text
    assert "Edit config.ru.yaml" in r.text
    assert 'name="lang" value="ru"' in r.text

    ru_path = tmp_path / "config.ru.yaml"
    ru_path.write_text(yaml.safe_dump(RU_CFG, allow_unicode=True), encoding="utf-8")
    r = c.get("/config?lang=ru")
    assert r.status_code == 200
    assert "fantasy-ru" in r.text
    assert "does not exist yet" not in r.text
    assert "Edit config.ru.yaml" in r.text


def test_config_ru_post_saves_and_writes_bak_without_touching_en(tmp_path):
    c, cp, _ = make(tmp_path)
    en_before = cp.read_text(encoding="utf-8")
    ru_path = tmp_path / "config.ru.yaml"

    first = yaml.safe_dump(RU_CFG, allow_unicode=True)
    r1 = post(c, "/config", lang="ru", yaml=first)
    assert "configuration saved" in r1.text
    assert ru_path.exists()
    assert not (tmp_path / "config.ru.yaml.bak").exists()

    second = yaml.safe_dump({**RU_CFG, "default_quota": {"fantasy-ru": 5}}, allow_unicode=True)
    r2 = post(c, "/config", lang="ru", yaml=second)
    assert "configuration saved" in r2.text
    assert yaml.safe_load(ru_path.read_text(encoding="utf-8"))["default_quota"] == {"fantasy-ru": 5}
    assert (tmp_path / "config.ru.yaml.bak").read_text(encoding="utf-8") == first
    assert not (tmp_path / "config.ru.yaml.tmp").exists()
    assert cp.read_text(encoding="utf-8") == en_before
    assert not (tmp_path / "config.yaml.bak").exists()


def test_config_ru_rejects_english_language(tmp_path):
    c, cp, _ = make(tmp_path)
    en_before = cp.read_text(encoding="utf-8")
    ru_path = tmp_path / "config.ru.yaml"

    r = post(c, "/config", lang="ru", yaml=yaml.safe_dump(CFG))
    assert "config.ru.yaml must set language: ru" in r.text
    assert not ru_path.exists()
    assert cp.read_text(encoding="utf-8") == en_before


def test_config_invalid_lang_falls_back_to_en(tmp_path):
    c, cp, _ = make(tmp_path)
    r = c.get("/config?lang=../secret")
    assert r.status_code == 200
    assert "Edit config.yaml" in r.text
    assert 'name="lang" value="en"' in r.text

    new_en = yaml.safe_dump({**CFG, "default_quota": {"fantasy": 9}})
    r2 = post(c, "/config", lang="fr", yaml=new_en)
    assert "configuration saved" in r2.text
    assert yaml.safe_load(cp.read_text(encoding="utf-8"))["default_quota"] == {"fantasy": 9}
    assert not (tmp_path / "config.ru.yaml").exists()
