from types import SimpleNamespace

import pytest

from novel_review import calibrate
from novel_review.ai_review import Reviewer
from novel_review.config import load_config
from novel_review.discovery import Candidate
from novel_review.heuristics import HeuristicsConfig
from novel_review.state import State
from tests.test_ai_review import FakeClient, review_result
from tests.test_heuristics import good

CFG = load_config("config.yaml")
H = HeuristicsConfig(min_chars=300, min_total_chars=600)


def write(tmp_path, body):
    p = tmp_path / "c.yaml"
    p.write_text(body, encoding="utf8")
    return p


def fetch(cfg, url):
    return Candidate(url=url, title=url.rsplit("/", 1)[-1], synopsis="s")


def sample(url, first, last):
    return None, [SimpleNamespace(text=good(0)), SimpleNamespace(text=good(1))]


def test_load_set_validates(tmp_path):
    ok = write(tmp_path, "novels:\n  - {url: https://x.com/a, verdict: good, category: fantasy}\n")
    assert calibrate.load_set(ok, CFG)[0].verdict == "good"
    bad = write(tmp_path, "novels:\n  - {url: https://x.com/a, verdict: meh, category: nope}\n")
    with pytest.raises(calibrate.CalibrationError):
        calibrate.load_set(bad, CFG)


def test_run_report_and_cache(tmp_path):
    entries = [calibrate.Entry("https://x.com/a", "good", "fantasy"),
               calibrate.Entry("https://x.com/b", "bad", "fantasy"),
               calibrate.Entry("https://x.com/c", "good", "fantasy")]
    client = FakeClient({"claude-haiku-5-5": [review_result(9), review_result(8), review_result(2)]})
    with State(tmp_path / "t.db") as s:
        res = calibrate.run_calibration(s, CFG, entries, Reviewer(client, CFG), sample, fetch, H)
        text = calibrate.report(res, CFG)
        assert "agree 1/3" in text and "you said bad: 1, AI disagreed on 1" in text
        assert "c: you good, AI 2.0" in text
        assert calibrate.best_threshold(res)[0] in (2.0, 8.0, 9.0)
        calls = len(client.calls)
        calibrate.run_calibration(s, CFG, entries, Reviewer(client, CFG), sample, fetch, H)
        assert len(client.calls) == calls          # scores reused, no new AI spend
        client.answers["claude-haiku-5-5"] = [review_result(9)]
        calibrate.run_calibration(s, CFG, entries[:1], Reviewer(client, CFG), sample, fetch, H,
                                  force=True)
        assert len(client.calls) == calls + 1      # --force pays for a fresh review


def test_text_check_failure_is_reported_not_scored(tmp_path):
    junk = lambda url, first, last: (None, [SimpleNamespace(text="")])
    with State(tmp_path / "t.db") as s:
        res = calibrate.run_calibration(s, CFG, [calibrate.Entry("https://x.com/a", "bad", "fantasy")],
                                        Reviewer(FakeClient({}), CFG), junk, fetch, H)
    assert res[0].total is None and "text checks" in calibrate.report(res, CFG)


def test_calibration_samples_the_original_url(tmp_path):
    urls = []

    def spy(url, first, last):
        urls.append(url)
        return sample(url, first, last)

    entries = [calibrate.Entry("http://www.x.com/a", "good", "fantasy")]
    client = FakeClient({"claude-haiku-5-5": [review_result(9)]})
    with State(tmp_path / "t.db") as s:
        calibrate.run_calibration(s, CFG, entries, Reviewer(client, CFG), spy, fetch, H)
    assert urls == ["http://www.x.com/a"]


@pytest.mark.parametrize(("config", "language"), [("config.yaml", None), ("config.ru.yaml", "ru")])
def test_text_checks_use_the_configs_language(tmp_path, monkeypatch, config, language):
    seen = []
    monkeypatch.setattr(calibrate.heuristics, "check_chapters",
                        lambda texts, hcfg: seen.append(hcfg) or SimpleNamespace(passed=False, reasons=["x"]))
    cfg = load_config(config)
    cat = next(iter(cfg.categories))
    with State(tmp_path / "t.db") as s:
        calibrate.run_calibration(s, cfg, [calibrate.Entry("https://x.com/a", "bad", cat)],
                                  Reviewer(FakeClient({}), cfg), sample, fetch)
    assert (seen[0].language if seen[0] else None) == language


def test_default_sampler_is_native_russian_and_cli_uses_runner_sampler(tmp_path, monkeypatch):
    import inspect

    from novel_review import cli, runner, russian_sources

    sig = inspect.signature(calibrate.run_calibration)
    assert sig.parameters["sample_fn"].default is russian_sources.sample_russian

    captured = {}

    def fake_run_cal(state, cfg, entries, reviewer, **kw):
        captured["sample_fn"] = kw.get("sample_fn")
        return []

    cal_file = write(tmp_path, "novels:\n  - {url: https://x.com/a, verdict: good, category: fantasy}\n")
    monkeypatch.setattr(calibrate, "run_calibration", fake_run_cal)
    monkeypatch.setattr(cli, "_reviewer", lambda state, cfg: None)
    args = SimpleNamespace(file=str(cal_file), db=str(tmp_path / "c.db"), force=False)
    assert cli.cmd_calibrate(args, CFG) == 0
    assert captured["sample_fn"] is runner.sample_novel
