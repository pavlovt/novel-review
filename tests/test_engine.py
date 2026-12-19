import subprocess
import zipfile
from pathlib import Path

import pytest

from novel_review import engine

FIX = Path(__file__).parent / "fixtures" / "engine"


@pytest.fixture
def fake_lncrawl(tmp_path, monkeypatch):
    """Mock subprocess.run; lncrawl 'produces' a zip built from the trimmed real fixtures."""
    calls = []

    def run(cmd, **kw):
        calls.append((cmd, kw))
        # Real lncrawl 4.14: with both options, --last wins and --first is ignored.
        if "--last" in cmd:
            names = {"015/01432.json"}
        elif "--first" in cmd:
            names = {"001/00001.json", "001/00002.json", "001/00003.json"}
        else:
            names = set()
        out = tmp_path / f"run{len(calls)}.json.zip"
        with zipfile.ZipFile(out, "w") as zf:
            zf.write(FIX / "meta.json", "meta.json")
            for name, arc in [("ch1", "001/00001.json"), ("ch2", "001/00002.json"),
                              ("ch3", "001/00003.json"), ("ch_last", "015/01432.json")]:
                if arc in names or not names:
                    zf.writestr(arc, b"\xef\xbb\xbf" + (FIX / f"{name}.json").read_bytes())
        return subprocess.CompletedProcess(cmd, 0, f"banner\njson (1.0 KB): {out}\n", "")

    monkeypatch.setattr(engine.subprocess, "run", run)
    return calls


def test_sample_returns_first_and_last(fake_lncrawl):
    meta, chapters = engine.sample("https://x/novel", first=3, last=1, exe="lncrawl")
    assert [c.serial for c in chapters] == [1, 2, 3, 1432]
    assert meta.tags and meta.synopsis and meta.chapter_count == 1432
    assert chapters[0].text and "<p>" not in chapters[0].text
    # one crawl per option: lncrawl ignores --first when --last is also given
    assert len(fake_lncrawl) == 2
    first_cmd, last_cmd = fake_lncrawl[0][0], fake_lncrawl[1][0]
    assert first_cmd[:3] == ["lncrawl", "crawl", "https://x/novel"]
    assert first_cmd[first_cmd.index("--first") + 1] == "3" and "--last" not in first_cmd
    assert last_cmd[last_cmd.index("--last") + 1] == "1" and "--first" not in last_cmd
    for cmd in (first_cmd, last_cmd):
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


def test_download_finds_the_epub_path_lncrawl_prints(tmp_path, monkeypatch):
    # real lncrawl 4.14 line for --format epub: the artifact is a .epub, not a .zip
    epub = make_epub(tmp_path / "Shadow Slave.epub", 3)
    out = f"banner\n3 volumes, 3 chapters\nChapters: 100%|##########| 3/3\nepub (59.3 KB): {epub}\n"
    monkeypatch.setattr(engine.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, out, ""))
    got = engine.download("https://x/novel", tmp_path / "inbox", exe="lncrawl")
    assert got.name == "Shadow Slave.epub" and got.read_bytes() == epub.read_bytes()


def make_epub(path, chapters: int):
    """A zip shaped like lncrawl's EPUB: front matter plus one chapter_NNNNN.xhtml per chapter."""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("EPUB/cover.xhtml", "<html/>")
        for i in range(1, chapters + 1):
            z.writestr(f"EPUB/chapter_{i:05d}.xhtml", "<html/>")
    return path


def lncrawl_says(monkeypatch, *answers):
    """Each lncrawl call returns the next (stdout, stderr); the commands are recorded."""
    calls, queue = [], list(answers)

    def run(cmd, **kw):
        calls.append(cmd)
        out, err = queue.pop(0) if len(queue) > 1 else queue[0]
        return subprocess.CompletedProcess(cmd, 0, out, err)

    monkeypatch.setattr(engine.subprocess, "run", run)
    return calls


def test_all_chapters_already_cached_builds_the_book_without_resume(tmp_path, monkeypatch):
    # real lncrawl 4.14: with --resume and a complete cache it names no file and exits 0
    epub = make_epub(tmp_path / "Shadow Slave.epub", 3)
    cached = ("banner\n1 volumes, 3 chapters\nAll selected chapters are already downloaded\n", "")
    built = (f"banner\n1 volumes, 3 chapters\nepub (1 KB): {epub}\n", "")
    calls = lncrawl_says(monkeypatch, cached, built)
    got = engine.download("https://x/novel", tmp_path / "inbox", exe="lncrawl")
    assert got.name == "Shadow Slave.epub"
    assert "--resume" in calls[0] and "--resume" not in calls[1] and "--all" in calls[1]


def test_a_truncated_book_is_not_handed_over(tmp_path, monkeypatch):
    epub = make_epub(tmp_path / "Shadow Slave.epub", 40)      # lncrawl listed 3273 chapters
    lncrawl_says(monkeypatch, (f"banner\n33 volumes, 3273 chapters\nepub (441 KB): {epub}\n", ""))
    with pytest.raises(engine.EngineError, match="incomplete download: 40 of 3273"):
        engine.download("https://x/novel", tmp_path / "inbox", exe="lncrawl", attempts=1)
    assert not (tmp_path / "inbox").exists()                   # nothing was copied


def test_a_failed_attempt_is_retried_with_resume_and_then_succeeds(tmp_path, monkeypatch):
    half = make_epub(tmp_path / "half.epub", 40)
    full = make_epub(tmp_path / "full.epub", 100)
    calls = lncrawl_says(monkeypatch,
                         (f"x\n1 volumes, 100 chapters\nepub (1 KB): {half}\n", ""),
                         (f"x\n1 volumes, 100 chapters\nepub (1 KB): {full}\n", ""))
    got = engine.download("https://x/novel", tmp_path / "inbox", exe="lncrawl", retry_wait=0)
    assert got.name == "full.epub" and len(calls) == 2 and all("--resume" in c for c in calls)


def test_a_timeout_and_a_missing_lncrawl_are_not_retried(tmp_path, monkeypatch):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(engine.subprocess, "run", run)
    with pytest.raises(engine.EngineError, match="timed out"):
        engine.download("https://x/novel", tmp_path / "inbox", exe="lncrawl", retry_wait=0)
    assert len(calls) == 1


def test_a_book_far_shorter_than_the_site_lists_is_refused(tmp_path):
    # libread.com via lncrawl 4.14: 40 chapters, and lncrawl itself says the novel has 40
    short = make_epub(tmp_path / "Shadow Slave.epub", 40)
    with pytest.raises(engine.EngineError, match="truncated download: 40 chapters .* lists 3275"):
        engine.check_against_site(short, 3275)
    # the site's number is only roughly right: novelcool lists 82 for a book that has 46
    engine.check_against_site(make_epub(tmp_path / "Congratulation Empress.epub", 46), 82)
    engine.check_against_site(short, None)                      # nothing to compare with
    engine.check_against_site(short, 0)
    (tmp_path / "x.epub").write_bytes(b"not a zip")
    engine.check_against_site(tmp_path / "x.epub", 5000)        # not an EPUB we can count: left alone


def test_an_unreadable_epub_is_an_engine_error(tmp_path, monkeypatch):
    bad = tmp_path / "bad.epub"
    bad.write_bytes(b"not a zip")
    lncrawl_says(monkeypatch, (f"x\nepub (1 KB): {bad}\n", ""))
    with pytest.raises(engine.EngineError, match="unreadable EPUB"):
        engine.download("https://x/novel", tmp_path / "inbox", exe="lncrawl", attempts=1)


def test_failure_raises(monkeypatch):
    monkeypatch.setattr(engine.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "boom"))
    with pytest.raises(engine.EngineError, match="boom"):
        engine.sample("https://x/novel", exe="lncrawl")


def test_missing_executable(monkeypatch):
    monkeypatch.setattr(engine.shutil, "which", lambda *a, **k: None)
    with pytest.raises(engine.EngineError, match="not found"):
        engine.find_lncrawl()


def test_missing_output_line_reports_lncrawls_stderr(monkeypatch):
    err = "Chapters:  10%|#   | 3/30\rChapters: 10%|#  | 4/30\nERROR: too many failed chapters, giving up\n"
    monkeypatch.setattr(engine.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "banner box\n", err))
    with pytest.raises(engine.EngineError, match="too many failed chapters") as e:
        engine.download("https://x/novel", "out", exe="lncrawl", attempts=1)
    assert "Chapters:" not in str(e.value)
