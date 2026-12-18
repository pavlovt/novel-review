import subprocess
import zipfile
from pathlib import Path

import pytest

from novel_review import engine

FIX = Path(__file__).parent / "fixtures" / "engine"


@pytest.fixture
def fake_lncrawl(tmp_path, monkeypatch):
    """Mock subprocess.run; lncrawl 'produces' a zip built from the trimmed real fixtures."""
    zpath = tmp_path / "Lord Of The Mysteries.json.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.write(FIX / "meta.json", "meta.json")
        for name, arc in [("ch1", "001/00001.json"), ("ch2", "001/00002.json"),
                          ("ch3", "001/00003.json"), ("ch_last", "015/01432.json")]:
            zf.writestr(arc, b"\xef\xbb\xbf" + (FIX / f"{name}.json").read_bytes())
    calls = []

    def run(cmd, **kw):
        calls.append((cmd, kw))
        return subprocess.CompletedProcess(
            cmd, 0, f"banner\njson (1.0 KB): {zpath}\n", "")

    monkeypatch.setattr(engine.subprocess, "run", run)
    return calls


def test_sample_returns_first_and_last(fake_lncrawl):
    meta, chapters = engine.sample("https://x/novel", first=3, last=1, exe="lncrawl")
    assert [c.serial for c in chapters] == [1, 2, 3, 1432]
    assert meta.tags and meta.synopsis and meta.chapter_count == 1432
    assert chapters[0].text and "<p>" not in chapters[0].text
    cmd = fake_lncrawl[0][0]
    assert cmd[:3] == ["lncrawl", "crawl", "https://x/novel"]
    assert cmd[cmd.index("--first") + 1] == "3" and cmd[cmd.index("--last") + 1] == "1"
    assert "--noin" in cmd and cmd[cmd.index("--format") + 1] == "json"


def test_sample_ignores_cached_extra_chapters(fake_lncrawl):
    _, chapters = engine.sample("https://x/novel", first=1, last=0, exe="lncrawl")
    assert [c.serial for c in chapters] == [1]


def test_info(fake_lncrawl):
    meta = engine.info("https://x/novel", exe="lncrawl")
    assert meta.title == "Lord Of The Mysteries" and meta.domain == "freewebnovel.com"
    assert "--first" in fake_lncrawl[0][0]


def test_download_copies_epub_and_passes_rate_limit(fake_lncrawl, tmp_path):
    out = engine.download("https://x/novel", tmp_path / "inbox", rate_limit=0.5, exe="lncrawl")
    assert out.parent == tmp_path / "inbox" and out.is_file()
    cmd = fake_lncrawl[0][0]
    assert "--all" in cmd and "--resume" in cmd
    assert cmd[cmd.index("--rate-limit") + 1] == "0.5"
    assert cmd[cmd.index("--format") + 1] == "epub"


def test_failure_raises(monkeypatch):
    monkeypatch.setattr(engine.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "boom"))
    with pytest.raises(engine.EngineError, match="boom"):
        engine.sample("https://x/novel", exe="lncrawl")


def test_missing_executable(monkeypatch):
    monkeypatch.setattr(engine.shutil, "which", lambda *a, **k: None)
    with pytest.raises(engine.EngineError, match="not found"):
        engine.find_lncrawl()
