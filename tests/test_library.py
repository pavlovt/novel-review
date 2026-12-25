import os
import shutil
import zipfile
from pathlib import Path

import pytest

from novel_review import library as lib
from novel_review.config import load_config
from novel_review.library import LibraryError
from novel_review.state import State


@pytest.fixture
def cfg(tmp_path):
    c = load_config("config.yaml")
    c.download.library_dir = str(tmp_path / "lib")
    return c


@pytest.fixture
def state(tmp_path):
    with State(tmp_path / "s.db") as s:
        yield s


def make_epub(path: Path, title="A Novel", author="Bob") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("META-INF/container.xml",
                   '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="OEBPS/c.opf"/></rootfiles></container>')
        creator = f"<dc:creator>{author}</dc:creator>" if author else ""
        z.writestr("OEBPS/c.opf",
                   '<package xmlns="http://www.idpf.org/2007/opf"><metadata '
                   'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                   f"<dc:title>{title}</dc:title>{creator}</metadata></package>")
    return path


def novel(state, tmp_path, title="A Novel: Part 1?", author="Bob", n=1):
    nid = state.add_novel(url=f"x.com/{n}", site="x.com", title=title, author=author)
    return nid, make_epub(tmp_path / f"dl{n}.epub")


def test_inbox_name_sanitised_unique(state, cfg, tmp_path):
    a, fa = novel(state, tmp_path, n=1)
    b, fb = novel(state, tmp_path, n=2)
    pa = lib.add_to_inbox(state, cfg, a, fa)
    pb = lib.add_to_inbox(state, cfg, b, fb)
    assert pa.name == "A Novel Part 1 - Bob.epub" and pb.name != pa.name
    assert pa.exists() and pb.exists() and not fa.exists()
    n = state.get_novel(a)
    assert n["state"] == "inbox" and n["file_path"] == str(pa)


def test_discard_undo_and_delete(state, cfg, tmp_path):
    nid, f = novel(state, tmp_path)
    lib.add_to_inbox(state, cfg, nid, f)
    p = lib.discard(state, cfg, nid)
    assert p.parent == lib.discarded_dir(cfg) and state.get_novel(nid)["state"] == "discarded"
    assert state.decisions(nid)[0]["decision"] == "discard"
    p = lib.undo_discard(state, cfg, nid)   # back into the folder of its batch
    assert p.parent == lib.inbox_dir(cfg, "en", lib.HAND_BATCH) and state.get_novel(nid)["state"] == "inbox"
    p = lib.discard(state, cfg, nid)
    assert lib.delete_discarded(state, cfg) == 1
    assert not p.exists()
    n = state.get_novel(nid)
    assert n["state"] == "discarded" and n["file_path"] is None
    assert lib.delete_discarded(state, cfg) == 0


def test_import_library(state, cfg, tmp_path):
    src = tmp_path / "old"
    make_epub(src / "a.epub", "The Great Tale", "Ann")
    make_epub(src / "copy" / "b.epub", "Great Tale", "Ann")      # duplicate of a
    make_epub(src / "_inbox" / "c.epub", "Other Book", "Zed")
    (src / "bad.epub").write_bytes(b"not a zip")
    assert lib.import_library(state, cfg, src) == (2, 2)
    by_title = {n["title"]: n for n in state.all_novels()}
    assert by_title["The Great Tale"]["state"] == "inbox"
    assert by_title["The Great Tale"]["url"].startswith("file:///")
    assert by_title["Other Book"]["state"] == "inbox"
    assert lib.import_library(state, cfg, src) == (0, 4)


def test_import_library_fills_a_manual_list_book_instead_of_skipping_it(state, cfg, tmp_path):
    nid = state.add_novel(url="ficbook.net/1", site="ficbook.net", title="The Great Tale", author="Ann")
    state.set_state(nid, "approved")
    state.set_stage(nid, "manual", "hold", "no free copy")
    src = tmp_path / "old"
    make_epub(src / "_inbox" / "a.epub", "The Great Tale", "Ann")
    make_epub(src / "b.epub", "Unrelated", "Zed")
    assert lib.import_library(state, cfg, src) == (2, 0)
    n = state.get_novel(nid)
    assert n["state"] == "inbox" and n["file_path"].endswith("a.epub") and n["site"] == "ficbook.net"
    assert state.get_stage(nid, "manual") is None
    assert len([x for x in state.all_novels() if x["title"] == "The Great Tale"]) == 1


def test_delete_discarded_rejects_outside_and_non_epub(state, cfg, tmp_path):
    outside = tmp_path / "outside.epub"
    outside.write_bytes(b"keep me")
    nid_out = state.add_novel(url="x.com/out", site="x.com", title="Out")
    state.set_state(nid_out, "discarded", file_path=str(outside))
    with pytest.raises(LibraryError):
        lib.delete_discarded(state, cfg)
    assert outside.exists() and state.get_novel(nid_out)["file_path"] == str(outside)

    state.set_file_path(nid_out, None)
    bad_ext = lib.discarded_dir(cfg) / "note.txt"
    bad_ext.write_bytes(b"keep me")
    nid_txt = state.add_novel(url="x.com/txt", site="x.com", title="Txt")
    state.set_state(nid_txt, "discarded", file_path=str(bad_ext))
    with pytest.raises(LibraryError):
        lib.delete_discarded(state, cfg)
    assert bad_ext.exists() and state.get_novel(nid_txt)["file_path"] == str(bad_ext)


def test_delete_discarded_rejects_symlink(state, cfg, tmp_path):
    target = tmp_path / "target.epub"
    target.write_bytes(b"keep me")
    link = lib.discarded_dir(cfg) / "link.epub"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as e:
        pytest.skip(f"symlink creation not permitted: {e}")
    nid = state.add_novel(url="x.com/sym", site="x.com", title="Sym")
    state.set_state(nid, "discarded", file_path=str(link))
    with pytest.raises(LibraryError):
        lib.delete_discarded(state, cfg)
    assert target.exists() and link.is_symlink()


def test_delete_discarded_clears_missing_in_library_epub(state, cfg):
    missing = lib.discarded_dir(cfg) / "gone.epub"
    nid = state.add_novel(url="x.com/gone", site="x.com", title="Gone")
    state.set_state(nid, "discarded", file_path=str(missing))
    assert lib.delete_discarded(state, cfg) == 0
    assert state.get_novel(nid)["file_path"] is None


def test_read_epub_meta_and_cover_reject_oversized_entries(tmp_path, monkeypatch):
    epub = make_epub(tmp_path / "meta.epub")
    monkeypatch.setattr(lib, "MAX_EPUB_XML_BYTES", 10)
    with pytest.raises(LibraryError, match="exceeds"):
        lib.read_epub_meta(epub)

    cover_epub = tmp_path / "cover.epub"
    with zipfile.ZipFile(cover_epub, "w") as z:
        z.writestr("OEBPS/cover.jpg", b"0123456789abcdef")
    monkeypatch.setattr(lib, "MAX_EPUB_COVER_BYTES", 10)
    assert lib.cover_image(cover_epub) is None


def test_read_zip_member_rejects_lying_header(tmp_path):
    class LyingStream:
        def __init__(self, data: bytes):
            self._data = data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n=-1):
            return self._data[:n] if n >= 0 else self._data

    class LyingZip:
        def getinfo(self, name):
            info = zipfile.ZipInfo(name)
            info.file_size = 4  # lies about actual uncompressed size
            return info

        def open(self, info):
            return LyingStream(b"0123456789abcdef")

    with pytest.raises(LibraryError, match="exceeds"):
        lib._read_zip_member(LyingZip(), "OEBPS/c.opf", 8)


def test_move_that_cannot_delete_the_source_leaves_no_second_file(state, cfg, tmp_path, monkeypatch):
    """shutil.move falls back to copy + delete when rename fails (a file open on Windows)."""
    nid, f = novel(state, tmp_path)
    inbox_path = lib.add_to_inbox(state, cfg, nid, f)

    def refuse(real):
        def fn(path, *args, **kwargs):
            if Path(path) == inbox_path:
                raise PermissionError(f"in use: {path}")
            return real(path, *args, **kwargs)
        return fn

    monkeypatch.setattr(os, "rename", refuse(os.rename))
    monkeypatch.setattr(os, "unlink", refuse(os.unlink))
    with pytest.raises(PermissionError):
        lib.mark_read(state, cfg, nid)
    assert inbox_path.is_file() and list(lib.read_dir(cfg).iterdir()) == []
    n = state.get_novel(nid)
    assert (n["state"], n["file_path"]) == ("inbox", str(inbox_path))


def test_add_to_inbox_keeps_the_batch_when_the_move_fails(state, cfg, tmp_path, monkeypatch):
    nid, f = novel(state, tmp_path)
    bid = lib.create_batch(state, cfg, "mine")

    def fail(*args, **kwargs):
        raise OSError("no")

    monkeypatch.setattr(shutil, "move", fail)
    with pytest.raises(OSError):
        lib.add_to_inbox(state, cfg, nid, f, batch_id=bid)
    assert state.get_novel(nid)["batch_id"] is None
