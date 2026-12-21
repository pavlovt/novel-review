"""Fixes from the review of the uncommitted audit work (packages F-J)."""
import os
import re
import time
from urllib.parse import urlencode

import pytest
import yaml
from fastapi.testclient import TestClient

from novel_review import fb2, library
from novel_review import russian_sources as rs
from novel_review.config import load_config
from novel_review.library import LibraryError
from novel_review.state import State
from novel_review.web import app as web_app
from novel_review.web import create_app

H = {"content-type": "application/x-www-form-urlencoded"}


class Web:
    """A web app on a temp library with the real downloader and opener recorder."""

    def __init__(self, tmp_path, **kw):
        self.lib = tmp_path / "lib"
        self.db = tmp_path / "t.db"
        self.cfgp = tmp_path / "config.yaml"
        self.cfgp.write_text(yaml.safe_dump({
            "categories": {"fantasy": {"genres": ["fantasy"]}},
            "download": {"library_dir": str(self.lib)},
        }), encoding="utf-8")
        self.opened = []
        self.client = TestClient(create_app(self.db, self.cfgp, opener=self.opened.append, **kw))

    def post(self, path, **data):
        return self.client.post(path, content=urlencode(data, doseq=True), headers=H,
                                follow_redirects=True)


def _errors(html):
    return re.findall(r'class="err">([^<]*)', html)


# 1. a block is not a verdict on the book -----------------------------------------------------

@pytest.mark.parametrize("headers,status", [({"cf-mitigated": "challenge"}, 403), ({}, 403)])
def test_a_blocked_site_is_a_retryable_error_not_a_permanent_one(headers, status):
    def get(url, headers_=None, timeout=60, **kw):
        return status, headers, b"<html>Just a moment...</html>"

    for url in ("https://fanfics.me/fic99", "https://litnet.com/ru/book/x-b1",
                "https://ficbook.net/readfic/123456"):
        with pytest.raises(rs.EngineError) as e:
            rs.sample_russian(url, get=get)
        assert not isinstance(e.value, rs.PermanentSampleError)


def test_a_missing_page_is_still_permanent():
    with pytest.raises(rs.PermanentSampleError):
        rs.sample_russian("https://fanfics.me/fic99", get=lambda *a, **k: (404, {}, b""))


# 2. an imported book can be opened after it moved into the library -----------------------------

def test_an_imported_book_opens_in_place_and_after_it_moved_to_a_shelf(tmp_path):
    w = Web(tmp_path)
    src = tmp_path / "external" / "_inbox" / "Local Book.epub"
    src.parent.mkdir(parents=True)
    fb2.build_epub("Local Book", "Author", [("Ch 1", "Hello world.")], src)
    with State(w.db) as st:
        assert library.import_library(st, load_config(w.cfgp), tmp_path / "external") == (1, 0)
        nid = st.all_novels("inbox")[0]["id"]
    r = w.post("/inbox/action", action="open", id=nid)
    assert w.opened == [str(src.resolve())] and not _errors(r.text)   # in place, outside the library

    w.post("/shelves/create", name="Fav")
    with State(w.db) as st:
        sid = st.shelves()[0]["id"]
    w.post("/inbox/action", action="accept", id=nid, shelf=sid)
    w.opened.clear()
    r = w.post("/inbox/action", action="open", id=nid, next="/shelves")
    with State(w.db) as st:
        moved = st.get_novel(nid)["file_path"]
    assert w.opened == [moved] and not _errors(r.text)               # now inside the library


def test_a_forged_local_row_is_still_refused(tmp_path):
    w = Web(tmp_path)
    real = tmp_path / "external" / "a.epub"
    other = tmp_path / "other" / "secret.epub"
    for p in (real, other):
        p.parent.mkdir(exist_ok=True)
        fb2.build_epub("T", "A", [("Ch 1", "x")], p)
    with State(w.db) as st:
        nid = st.add_novel(url=real.resolve().as_uri(), site="local", title="Forged")
        st.set_state(nid, "inbox", file_path=str(other.resolve()))
    r = w.post("/inbox/action", action="open", id=nid)
    assert w.opened == [] and "does not match" in " ".join(_errors(r.text))


# 3. a run holding the lock is not a download error --------------------------------------------

def test_download_now_refused_by_a_run_records_no_error_and_says_so(tmp_path):
    w = Web(tmp_path)                                   # the real downloader
    with State(w.db) as st:
        nid = st.add_novel(url="https://x.com/1", site="x.com", title="Locked", author="A")
    w.lib.mkdir(parents=True)
    lock = w.lib / "_run.lock"
    lock.write_text(str(os.getpid()), encoding="utf-8")   # a live run holds it
    try:
        w.post(f"/novel/{nid}/action", action="download")
        for _ in range(100):
            if not web_app._is_downloading(nid):
                break
            time.sleep(0.05)
        assert not web_app._is_downloading(nid)
        with State(w.db) as st:
            assert st.get_stage(nid, "error") is None
        status = w.client.get(f"/novel/{nid}/download-status").text
        assert "did not start" in status and "another run is in progress" in status
    finally:
        lock.unlink(missing_ok=True)
        web_app._REFUSED.pop(nid, None)


# 4. 'Already read' on a book without a file can be taken back ----------------------------------

def test_a_read_book_without_a_file_can_be_taken_back_to_review(tmp_path):
    w = Web(tmp_path)
    with State(w.db) as st:
        nid = st.add_novel(url="https://x.com/1", site="x.com", title="Misclick", author="A")
    w.post(f"/novel/{nid}/action", action="read")
    with State(w.db) as st:
        assert st.get_novel(nid)["state"] == "read"
    assert "Not read after all" in w.client.get("/read").text
    assert "Not read after all" in w.client.get(f"/novel/{nid}").text
    w.post(f"/novel/{nid}/action", action="unread")
    with State(w.db) as st:
        assert st.get_novel(nid)["state"] == "candidate"
    # a book that has a file is not offered this action: the inbox buttons handle it
    with State(w.db) as st:
        n = st.get_novel(nid)
        assert [a for a, _ in web_app.allowed_actions({**n, "state": "read"})] == ["unread"]
        assert web_app.allowed_actions({**n, "state": "read", "file_path": "x.epub"}) == []


# 5. one odd discarded row does not keep the others from being deleted ---------------------------

def test_delete_discarded_removes_the_good_files_and_reports_the_refused_one(tmp_path):
    w = Web(tmp_path)
    cfg = load_config(w.cfgp)
    outside = tmp_path / "elsewhere" / "x.epub"
    outside.parent.mkdir()
    outside.write_bytes(b"keep")
    inside = library.discarded_dir(cfg) / "y.epub"
    inside.write_bytes(b"drop")
    with State(w.db) as st:
        a = st.add_novel(url="https://x.com/1", site="x.com", title="Out")
        b = st.add_novel(url="https://x.com/2", site="x.com", title="In")
        st.set_state(a, "discarded", file_path=str(outside))
        st.set_state(b, "discarded", file_path=str(inside))
        with pytest.raises(LibraryError, match=r"deleted 1; left 1 alone"):
            library.delete_discarded(st, cfg)
        assert outside.exists() and not inside.exists()
        assert st.get_novel(a)["file_path"] == str(outside) and st.get_novel(b)["file_path"] is None
    r = w.post("/inbox/delete-discarded", confirm="yes")
    assert "left 1 alone" in " ".join(_errors(r.text)) and outside.exists()
