import logging
import pathlib
from types import SimpleNamespace

import anthropic
import pytest
import yaml

from novel_review import cli, config, discovery, runner
from novel_review.ai_review import AIFatal, Reviewer
from novel_review.config import ConfigError, load_config, parse_config
from novel_review.state import State
from tests.test_ai_review import CFG, FakeClient


def raw():
    return yaml.safe_load(open("config.yaml", encoding="utf-8"))


def problems(**changes):
    r = raw()
    for path, value in changes.items():
        node = r
        *head, last = path.split("__")
        for k in head:
            node = node.setdefault(k, {})
        node[last] = value
    with pytest.raises(ConfigError) as e:
        parse_config(r)
    return str(e.value)


def test_the_shipped_config_is_valid():
    parse_config(raw())


def test_unknown_top_level_key_is_reported():
    assert "unknown key 'filter'" in problems(filter={"min_chapters": 10})


@pytest.mark.parametrize("change,expect", [
    ({"review__weights": {"prose": 1, "plot": 2}}, "review.weights: unknown criterion 'plot'"),
    ({"review__sample": {"first": 3, "middle": 1}}, "review.sample: unknown key 'middle'"),
    ({"review__sample": {"first": 0, "last": 0}}, "review.sample: first and last cannot both be 0"),
    ({"review__screen_model": ""}, "review.screen_model: must be a model name"),
    ({"review__borderline_model": 5}, "review.borderline_model: must be a model name"),
    ({"review__use_batches": "yes"}, "review.use_batches: must be true or false"),
    ({"sites__x.com": {"adapter": "nope"}}, "sites.x.com.adapter: unknown adapter 'nope'"),
    ({"filters__min_rating_by_genre": {"Comedy": "high"}}, "filters.min_rating_by_genre.Comedy: must be a number"),
    ({"filters__min_rating_by_genre": ["Comedy"]}, "filters.min_rating_by_genre: must be a mapping"),
])
def test_config_value_checks(change, expect):
    assert expect in problems(**change)


def test_adapter_names_match_the_discovery_layouts():
    assert set(config.ADAPTERS) == set(discovery.LAYOUTS)


def test_missing_credentials_error_is_fatal_not_per_novel():
    def parse(**kw):
        raise TypeError("Could not resolve authentication method. Expected one of api_key, auth_token")

    r = Reviewer(SimpleNamespace(messages=SimpleNamespace(parse=parse)), CFG)
    with pytest.raises(AIFatal, match="ANTHROPIC_API_KEY"):
        r.screen("T", "s", "fantasy")

    def other(**kw):
        raise TypeError("unexpected keyword argument")

    with pytest.raises(TypeError):
        Reviewer(SimpleNamespace(messages=SimpleNamespace(parse=other)), CFG).screen("T", "s", "fantasy")
    assert FakeClient({})


def test_bad_config_is_a_message_not_a_traceback(tmp_path, capsys):
    bad = tmp_path / "c.yaml"
    bad.write_text("filter: {}\ncategories: {}\n", encoding="utf-8")
    assert cli.main(["--config", str(bad), "--db", str(tmp_path / "t.db"), "status"]) == 2
    out = capsys.readouterr().out
    assert "unknown key 'filter'" in out and "Traceback" not in out
    assert cli.main(["--config", str(tmp_path / "missing.yaml"), "--db", str(tmp_path / "t.db"), "status"]) == 2
    assert "cannot read" in capsys.readouterr().out
    bad.write_text("a: [unclosed", encoding="utf-8")
    assert cli.main(["--config", str(bad), "--db", str(tmp_path / "t.db"), "status"]) == 2
    assert "invalid YAML" in capsys.readouterr().out


@pytest.fixture
def cfg_file(tmp_path):
    r = raw()
    r["download"]["library_dir"] = str(tmp_path / "lib")
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(r), encoding="utf-8")
    return p


@pytest.fixture
def clean_logging():
    yield
    log = logging.getLogger("novel_review")
    for h in list(log.handlers):
        log.removeHandler(h)
        h.close()


def patched_run(monkeypatch, status):
    monkeypatch.setattr(anthropic, "Anthropic", lambda: object())

    def fake_run(state, cfg, quotas, reviewer, **kw):
        rid = state.start_run(quotas)
        state.finish_run(rid, status, "fantasy: found 0 of 1")
        return runner.RunSummary(rid, {"fantasy": (0, 1)}, errors=["#1 review: boom"])

    monkeypatch.setattr(runner, "run", fake_run)


@pytest.mark.parametrize("status,code", [("finished", 0), ("short", 0), ("failed", 1)])
def test_run_exit_code_follows_the_run_status(tmp_path, cfg_file, monkeypatch, clean_logging, status, code):
    patched_run(monkeypatch, status)
    assert cli.main(["--config", str(cfg_file), "--db", str(tmp_path / "t.db"), "run"]) == code


def test_run_without_a_library_dir_is_refused(tmp_path, monkeypatch, capsys):
    r = raw()
    r["download"]["library_dir"] = ""
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(r), encoding="utf-8")
    patched_run(monkeypatch, "finished")
    assert cli.main(["--config", str(p), "--db", str(tmp_path / "t.db"), "run"]) == 2
    assert "library_dir" in capsys.readouterr().out


def test_run_and_serve_log_to_a_file_next_to_the_database(tmp_path, cfg_file, monkeypatch, clean_logging):
    patched_run(monkeypatch, "short")
    db = tmp_path / "t.db"
    cli.main(["--config", str(cfg_file), "--db", str(db), "run"])
    text = (tmp_path / "novel_review.log").read_text(encoding="utf-8")
    assert "run #1 short" in text and "fantasy: found 0 of 1" in text and "boom" in text
    assert State(db) and logging.getLogger("novel_review").handlers


def test_pydantic_is_a_declared_dependency():
    assert '"pydantic"' in pathlib.Path("pyproject.toml").read_text(encoding="utf-8")


def test_loading_the_shipped_config_still_works():
    assert load_config("config.yaml").categories
    assert anthropic
