"""Targeted tests for Package J review findings (M1-M5 and m1, m3)."""
from __future__ import annotations

import argparse
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
import yaml
from fastapi.testclient import TestClient

from novel_review import (
    cli,
    discovery,
    heuristics,
    library,
    pipeline,
    runner,
    russian_sources,
    samlib,
)
from novel_review.ai_review import ReviewResult, ScreenResult, Verdict
from novel_review.config import load_config
from novel_review.dedup import normalize_url
from novel_review.engine import Chapter, NovelInfo
from novel_review.filters import Candidate
from novel_review.state import State
from novel_review.web import create_app
from tests.test_library import make_epub

FORM_HEADERS = {"content-type": "application/x-www-form-urlencoded"}
_GOOD_PROSE = (
    "<p>The lantern flickered along the wet cobblestones as Rowan stepped beneath the stone arch. "
    "Far beyond the harbor wall, dark clouds gathered above the lighthouse while fishermen hauled "
    "their nets onto the pier. He adjusted the leather satchel slung across his shoulder and "
    "checked the brass compass inside his coat pocket before turning toward the old guildhall.</p>"
    "<p>Inside the courtyard, a clerk was stacking ledgers beside a brazier of glowing coals. "
    "Every merchant in the district knew that winter shipments arrived late when northern winds "
    "swept through the strait, yet tonight the manifests were thicker than usual. Rowan greeted "
    "the clerk quietly and asked whether the courier from Highgate had left a sealed parcel.</p>"
)


def _post(client: TestClient, path: str, **data):
    return client.post(path, content=urlencode(data, doseq=True), headers=FORM_HEADERS, follow_redirects=True)


def _write_two_configs(tmp_path: Path, *, ru_lib: Path | None = None, ru_site: str = "custom-ru.example"):
    lib_en = tmp_path / "lib_en"
    lib_en.mkdir(exist_ok=True)
    lib_ru = ru_lib or lib_en
    lib_ru.mkdir(exist_ok=True)
    en_path = tmp_path / "config.yaml"
    ru_path = tmp_path / "config.ru.yaml"
    en_path.write_text(yaml.safe_dump({
        "language": "en",
        "categories": {"fantasy": {"genres": ["Fantasy"]}},
        "sites": {"novelfull.com": {"adapter": "novelfull"}},
        "download": {"library_dir": str(lib_en)},
    }), encoding="utf-8")
    ru_path.write_text(yaml.safe_dump({
        "language": "ru",
        "categories": {"fantasy-ru": {"genres": ["Фэнтези"]}},
        "sites": {ru_site: {"adapter": "litmarket"}},
        "download": {"library_dir": str(lib_ru)},
    }), encoding="utf-8")
    return en_path, ru_path, lib_en, lib_ru


class _OkReviewer:
    def __init__(self, decision="accept", defer_verdict=False):
        self.decision = decision
        self.defer_verdict = defer_verdict
        self.collected_batches: list[str] = []

    def screen(self, title, synopsis, category):
        return ScreenResult(fits_category=True, exclusions_hit=[], reason="ok")

    def review(self, title, category, texts, defer=False):
        r = ReviewResult(
            category_fit=8, prose=8, grammar_translation=8, pacing=8,
            characters=8, originality=8, reason="good",
        )
        if self.defer_verdict:
            return Verdict("pending", 7.2, "sonnet", "borderline", [("sonnet", r, 7.2)], prompt="p")
        return Verdict(self.decision, 8.0, "sonnet", "good", [("sonnet", r, 8.0)])

    def collect_batch(self, bid):
        self.collected_batches.append(bid)

    def submit_batch(self, chunk):
        return "batch-new"


# M1 ---------------------------------------------------------------------------

def test_m1_non_ru_host_russian_site_accepted_onto_ru_shelf_via_web(tmp_path):
    en_path, _ru_path, lib, _ = _write_two_configs(tmp_path)
    db = tmp_path / "t.db"
    epub = lib / "ru" / "_inbox" / "tmp" / "book.epub"
    make_epub(epub, "Тест", "Автор")
    with State(db) as st:
        nid = st.add_novel(url="https://custom-ru.example/book/1", site="custom-ru.example", title="Тест")
        st.set_state(nid, "inbox", file_path=str(epub))
        ru_shelf = library.create_shelf(st, load_config(en_path), "Любимые", "ru")

    client = TestClient(create_app(db, en_path))
    resp = _post(client, "/inbox/action", action="accept", id=str(nid), shelf=str(ru_shelf))
    assert resp.status_code == 200
    assert "accept: 1 done" in resp.text
    with State(db) as st:
        novel = st.get_novel(nid)
        assert novel["state"] == "inbox"
        assert epub.is_file()
        ns = st.novel_shelves(novel_id=nid)
        assert len(ns) == 1 and Path(ns[0]["file_path"]).parent == lib / "ru" / "Любимые"


def test_m1_english_run_does_not_hijack_batched_ru_book_from_custom_site(tmp_path):
    en_path, ru_path, _lib, _ = _write_two_configs(tmp_path)
    en_cfg = load_config(en_path)
    ru_cfg = load_config(ru_path)
    db = tmp_path / "t.db"
    downloaded: list[str] = []

    with State(db) as st:
        ru_batch = library.new_batch(st, ru_cfg, {"fantasy-ru": 1})
        # Book 1: pending in an Opus batch, from non-RU_HOSTS site, assigned to Russian batch
        nid_pending = st.add_novel(
            url="https://custom-ru.example/pending/1", site="custom-ru.example",
            title="Ожидающая книга", genres=["Fantasy"],
        )
        st.assign_batch(nid_pending, ru_batch)
        st.add_pending(nid_pending, "prompt")
        st.set_batch([nid_pending], "ru-opus-batch")

        # Book 2: approved without file, from non-RU_HOSTS site, assigned to Russian batch
        nid_approved = st.add_novel(
            url="https://custom-ru.example/approved/2", site="custom-ru.example",
            title="Одобренная книга", genres=["Fantasy"],
        )
        st.assign_batch(nid_approved, ru_batch)
        st.set_state(nid_approved, "approved", "AI 8.5")

        reviewer = _OkReviewer()
        runner.run(
            st, en_cfg, {"fantasy": 1}, reviewer,
            discover_fn=lambda *a, **kw: [],
            download_fn=lambda url, out, **kw: downloaded.append(url) or (out / "x.epub"),
            pages=1,
        )
        assert "ru-opus-batch" not in reviewer.collected_batches
        assert downloaded == []
        assert st.get_novel(nid_approved)["file_path"] is None


def test_m1_download_now_uses_cfgs_for_lock_and_inbox(tmp_path):
    en_path, ru_path, lib, _ = _write_two_configs(tmp_path)
    en_cfg, ru_cfg = load_config(en_path), load_config(ru_path)
    db = tmp_path / "t.db"
    with State(db) as st:
        nid = st.add_novel(url="https://custom-ru.example/book/9", site="custom-ru.example", title="Книга")

        # Holding the Russian lock must block download_now for a custom-ru.example book
        ru_lock = runner.lock_file(en_cfg, "ru")
        ru_lock.write_text(str(os.getpid()), encoding="utf-8")
        try:
            with pytest.raises(runner.RunLocked):
                runner.download_now(st, en_cfg, nid, cfgs=[en_cfg, ru_cfg])
        finally:
            ru_lock.unlink(missing_ok=True)

        def fake_dl(url, out_dir, **kw):
            out = Path(out_dir) / "book.epub"
            make_epub(out, "Книга", "Автор")
            return out

        runner.download_now(st, en_cfg, nid, download_fn=fake_dl, cfgs=[en_cfg, ru_cfg])
        novel = st.get_novel(nid)
        assert novel["state"] == "inbox"
        assert (lib / "ru" / "_inbox") in Path(novel["file_path"]).parents


# M2 ---------------------------------------------------------------------------

def test_m2_sweep_tmp_matches_run_id_and_legacy_names(tmp_path):
    en_path, _, _lib, _ = _write_two_configs(tmp_path)
    cfg = load_config(en_path)
    inbox = library.inbox_dir(cfg)
    for name in (".tmp-12", ".tmp-3-12", ".tmp-keep", "batch-dir"):
        d = inbox / name
        d.mkdir(parents=True)
        (d / "file.txt").write_text("x", encoding="utf-8")
    assert library.sweep_tmp(cfg) == 2
    assert not (inbox / ".tmp-12").exists()
    assert not (inbox / ".tmp-3-12").exists()
    assert (inbox / ".tmp-keep").is_dir()
    assert (inbox / "batch-dir").is_dir()


def test_m2_worker_writing_after_abort_cleans_up_tmp_dir(tmp_path):
    en_path, _, _lib, _ = _write_two_configs(tmp_path)
    cfg = load_config(en_path)
    cfg.filters.min_rating = 0.0
    cfg.filters.min_votes = 0
    cfg.filters.min_chapters = 1
    db = tmp_path / "t.db"

    started = threading.Event()
    allow_finish = threading.Event()
    worker_done = threading.Event()

    def slow_download(url, out_dir, **kw):
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "partial.bin").write_bytes(b"part1")
        started.set()
        allow_finish.wait(timeout=5)
        # Simulate worker writing after main thread already aborted and rmtree'd `out`
        try:
            out.mkdir(parents=True, exist_ok=True)
            p = out / "late.epub"
            make_epub(p, "Book 1", "Author")
            return p
        finally:
            worker_done.set()

    c1 = Candidate(url="https://novelfull.com/lantern-harbor", site="novelfull.com",
                   title="Lantern of the Harbor",
                   genres=["Fantasy"], rating=4.5, rating_scale=5.0, votes=100, chapters=50)
    c2 = Candidate(url="https://novelfull.com/clockwork-citadel", site="novelfull.com",
                   title="Clockwork Citadel",
                   genres=["Fantasy"], rating=4.4, rating_scale=5.0, votes=100, chapters=50)

    class _AbortOnSecond(_OkReviewer):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def screen(self, title, synopsis, category):
            self.calls += 1
            if self.calls == 2:
                assert started.wait(timeout=5)
                raise KeyboardInterrupt("user cancelled")
            return super().screen(title, synopsis, category)

    def fake_sample(url, first=3, last=1):
        chs = [Chapter(serial=i, title=f"Ch {i}", url=f"{url}/{i}", html=_GOOD_PROSE) for i in range(1, 5)]
        return NovelInfo(title="Book", url=url, chapter_count=50), chs

    with State(db) as st, pytest.raises(KeyboardInterrupt):
        runner.run(
            st, cfg, {"fantasy": 2}, _AbortOnSecond(),
            discover_fn=lambda *a, **kw: [c1, c2],
            sample_fn=fake_sample,
            download_fn=slow_download,
            hcfg=heuristics.HeuristicsConfig(
                min_chars=10, min_total_chars=10,
                max_duplicate_paragraph_ratio=1.0, max_repeated_sentence_ratio=1.0,
            ),
            pages=1,
        )
    allow_finish.set()
    assert worker_done.wait(timeout=5)
    # Give _download_worker's finally block a moment to finish rmtree after inner finally
    inbox = library.inbox_dir(cfg)
    import time
    deadline = time.monotonic() + 2.0
    while any(p.name.startswith(".tmp-") for p in inbox.iterdir()) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert [p.name for p in inbox.iterdir() if p.name.startswith(".tmp-")] == []


# M3 ---------------------------------------------------------------------------

def test_m3_error_stage_cleared_on_successful_review_retry(tmp_path):
    en_path, _, _lib, _ = _write_two_configs(tmp_path)
    cfg = load_config(en_path)
    cfg.filters.min_rating = 0.0
    cfg.filters.min_votes = 0
    cfg.filters.min_chapters = 1
    db = tmp_path / "t.db"

    def fake_sample(url, first=3, last=1):
        chs = [Chapter(serial=i, title=f"Ch {i}", url=f"{url}/{i}", html=_GOOD_PROSE) for i in range(1, 5)]
        return NovelInfo(title="Book", url=url, chapter_count=50), chs

    with State(db) as st:
        nid = st.add_novel(
            url="https://novelfull.com/retry-1", site="novelfull.com", title="Retry Book",
            genres=["Fantasy"], rating=4.5, rating_scale=5.0, votes=100, chapters=50,
        )
        st.set_stage(nid, "error", "hold", "transient sample error", {"attempts": 1, "stage": "review"})
        runner.run(
            st, cfg, {"fantasy": 1}, _OkReviewer(decision="reject"),
            discover_fn=lambda *a, **kw: [],
            sample_fn=fake_sample,
            hcfg=heuristics.HeuristicsConfig(
                min_chars=10, min_total_chars=10,
                max_duplicate_paragraph_ratio=1.0, max_repeated_sentence_ratio=1.0,
            ),
            pages=1,
        )
        assert st.get_novel(nid)["state"] == "rejected"
        assert st.get_stage(nid, "stage5")["verdict"] == "reject"
        assert st.get_stage(nid, "error") is None


def test_m3_early_reject_clears_downstream_stages_and_pending(tmp_path):
    en_path, _, _lib, _ = _write_two_configs(tmp_path)
    cfg = load_config(en_path)
    cfg.filters.min_chapters = 50
    db = tmp_path / "t.db"

    with State(db) as st:
        nid = st.add_novel(
            url="https://novelfull.com/short-1", site="novelfull.com", title="Too Short",
            genres=["Fantasy"], rating=4.5, rating_scale=5.0, votes=100, chapters=5,
        )
        st.set_stage(nid, "stage1", "pass")
        st.set_stage(nid, "stage2_ai", "pass", "ok")
        st.set_stage(nid, "stage4", "pass")
        st.set_stage(nid, "stage5", "hold", "waiting")
        st.add_pending(nid, "prompt")

        out = pipeline.review_novel(st, nid, "fantasy", cfg, _OkReviewer())
        assert out == "rejected"
        assert st.get_stage(nid, "stage1")["verdict"] == "reject"
        assert st.get_stage(nid, "stage2_keywords") is None
        assert st.get_stage(nid, "stage2_ai") is None
        assert st.get_stage(nid, "stage4") is None
        assert st.get_stage(nid, "stage5") is None
        assert not st.is_pending(nid)


def test_m3_cli_review_clears_old_stages_and_pending(tmp_path, monkeypatch):
    en_path, _, _lib, _ = _write_two_configs(tmp_path)
    cfg = load_config(en_path)
    cfg.filters.min_chapters = 50
    db = tmp_path / "t.db"

    with State(db) as st:
        nid = st.add_novel(
            url=normalize_url("https://novelfull.com/cli-rev"), site="novelfull.com", title="CLI Book",
            genres=["Fantasy"], rating=4.5, rating_scale=5.0, votes=100, chapters=5,
        )
        st.set_stage(nid, "stage2_ai", "pass", "stale")
        st.set_stage(nid, "error", "hold", "stale error")
        st.add_pending(nid, "stale prompt")

    monkeypatch.setattr(cli, "_reviewer", lambda st, c: _OkReviewer())
    args = argparse.Namespace(db=str(db), url="https://novelfull.com/cli-rev", category="fantasy")
    assert cli.cmd_review(args, cfg) == 0

    with State(db) as st:
        assert st.get_stage(nid, "stage1")["verdict"] == "reject"
        assert st.get_stage(nid, "stage2_ai") is None
        assert st.get_stage(nid, "error") is None
        assert not st.is_pending(nid)


# M4 ---------------------------------------------------------------------------

def test_m4_open_in_place_imported_local_epub_and_reject_forged(tmp_path):
    en_path, _, _lib, _ = _write_two_configs(tmp_path)
    en_cfg = load_config(en_path)
    db = tmp_path / "t.db"

    ext_dir = tmp_path / "external" / "_inbox"
    imported_epub = ext_dir / "local_book.epub"
    make_epub(imported_epub, "Local Book", "Author")
    other_epub = tmp_path / "other" / "secret.epub"
    make_epub(other_epub, "Secret", "Nobody")

    with State(db) as st:
        assert library.import_library(st, en_cfg, tmp_path / "external") == (1, 0)
        local_nid = st.all_novels("inbox")[0]["id"]

        # Forged local row where url does not match file_path
        forged_nid = st.add_novel(url=imported_epub.resolve().as_uri() + "?x=1", site="local", title="Forged")
        st.set_state(forged_nid, "inbox", file_path=str(other_epub.resolve()))

        # Non-local row pointing outside library_dir
        ext_web_nid = st.add_novel(url="https://novelfull.com/ext", site="novelfull.com", title="Outside")
        st.set_state(ext_web_nid, "inbox", file_path=str(other_epub.resolve()))

    opened: list[str] = []
    client = TestClient(create_app(db, en_path, opener=opened.append))

    r_ok = _post(client, "/inbox/action", action="open", id=str(local_nid))
    assert r_ok.status_code == 200
    assert "open: 1 done" in r_ok.text
    assert opened == [str(imported_epub.resolve())]

    opened.clear()
    r_forged = _post(client, "/inbox/action", action="open", id=str(forged_nid))
    assert r_forged.status_code == 200
    assert "does not match" in r_forged.text
    assert opened == []

    r_outside = _post(client, "/inbox/action", action="open", id=str(ext_web_nid))
    assert r_outside.status_code == 200
    assert "outside the library directory" in r_outside.text
    assert opened == []


def test_m4_multi_config_library_dir_for_open_and_delete_discarded(tmp_path):
    lib_ru = tmp_path / "lib_ru"
    en_path, _ru_path, _lib_en, _ = _write_two_configs(tmp_path, ru_lib=lib_ru)
    db = tmp_path / "t.db"

    ru_inbox_file = lib_ru / "ru" / "_inbox" / "batch1" / "ru_book.epub"
    ru_disc_file = lib_ru / "ru" / "_discarded" / "ru_disc.epub"
    make_epub(ru_inbox_file, "RU Book", "Автор")
    make_epub(ru_disc_file, "RU Disc", "Автор")

    with State(db) as st:
        nid_open = st.add_novel(url="https://author.today/work/1", site="author.today", title="RU Book")
        st.set_state(nid_open, "inbox", file_path=str(ru_inbox_file))
        nid_disc = st.add_novel(url="https://author.today/work/2", site="author.today", title="RU Disc")
        st.set_state(nid_disc, "discarded", file_path=str(ru_disc_file))

    opened: list[str] = []
    client = TestClient(create_app(db, en_path, opener=opened.append))

    r_open = _post(client, "/inbox/action", action="open", id=str(nid_open))
    assert r_open.status_code == 200
    assert "open: 1 done" in r_open.text
    assert opened == [str(ru_inbox_file)]

    r_del = _post(client, "/inbox/delete-discarded", confirm="yes")
    assert r_del.status_code == 200
    assert "deleted 1 discarded files" in r_del.text
    assert not ru_disc_file.exists()


# M5 ---------------------------------------------------------------------------

@pytest.mark.parametrize("redirect_target", [
    "https://evil.example/steal.fb2",
    "http://127.0.0.1:9999/internal.fb2",
])
def test_m5_fb2top_api_download_refuses_offsite_and_loopback_redirects(tmp_path, redirect_target):
    book_html = b"<html><head><title>Test</title></head><body><h1>Test Book</h1></body></html>"
    seen_urls: list[str] = []

    def fake_get(url, headers=None, timeout=60, *, allow_redirects=True):
        seen_urls.append(url)
        if url == "https://fb2.top/test-book-12345":
            return 200, {}, book_html
        if url == "https://fb2.top/api/download/12345":
            assert allow_redirects is False
            return 302, {"location": redirect_target}, b""
        raise AssertionError(f"unexpected fetch to {url}")

    with pytest.raises(samlib.NoFreeCopy, match="redirected off-site"):
        russian_sources.download_fb2top("https://fb2.top/test-book-12345", tmp_path, get=fake_get)
    assert redirect_target not in seen_urls


# m1 ---------------------------------------------------------------------------

def test_m1_cli_discover_forwards_free_only_and_rate_limit(tmp_path, monkeypatch):
    cfgp = tmp_path / "config.yaml"
    cfgp.write_text(yaml.safe_dump({
        "categories": {"fantasy": {"genres": ["Fantasy"]}},
        "sites": {"novelfull.com": {"adapter": "novelfull", "free_only": True, "rate_limit": 0.5}},
    }), encoding="utf-8")
    cfg = load_config(cfgp)
    seen: dict = {}

    def fake_discover(host, adapter, genres, **kw):
        seen.update(host=host, adapter=adapter, genres=genres, **kw)
        return iter([])

    monkeypatch.setattr(discovery, "discover", fake_discover)
    args = SimpleNamespace(
        db=str(tmp_path / "t.db"), config=str(cfgp), category="fantasy",
        site=None, pages=1, limit=5, add=False,
    )
    assert cli.cmd_discover(args, cfg) == 0
    assert seen["free_only"] is True
    assert seen["rate_limit"] == 0.5


# m3 ---------------------------------------------------------------------------

def test_m3_samlib_author_index_atomic_write_and_oserror_handling(tmp_path, monkeypatch):
    html_bytes = "<DL><a href=/i/iwanow_i/>Иванов Иван</a>".encode("cp1251")
    cache_dir = tmp_path / "cache"

    # Normal write: creates cache file and leaves no .tmp files
    authors = samlib.author_index("i", cache_dir, get=lambda url: html_bytes)
    assert len(authors) == 1 and authors[0]["slug"] == "iwanow_i"
    assert (cache_dir / "samlib-index-i.json").is_file()
    assert list(cache_dir.glob("*.tmp")) == []

    # OSError during atomic replace: returns authors cleanly and cleans up temp file
    cache_dir2 = tmp_path / "cache2"

    def fail_replace(src, dst):
        raise PermissionError("locked")

    monkeypatch.setattr(samlib.os, "replace", fail_replace)
    authors2 = samlib.author_index("i", cache_dir2, get=lambda url: html_bytes)
    assert len(authors2) == 1 and authors2[0]["slug"] == "iwanow_i"
    assert not (cache_dir2 / "samlib-index-i.json").exists()
    assert list(cache_dir2.glob("*.tmp")) == []
