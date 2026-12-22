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


def test_accept_records_decision(state, cfg, tmp_path):
    nid, f = novel(state, tmp_path)
    state.add_score(nid, "haiku", {}, 7.5)
    inbox_path = lib.add_to_inbox(state, cfg, nid, f)
    sid = lib.create_shelf(state, cfg, "Favourites")
    p = lib.accept(state, cfg, nid, sid)
    assert p.parent.name == "Favourites" and p.exists()
    assert inbox_path.exists()                                  # original stays in the batch folder
    n = state.get_novel(nid)
    assert (n["state"], n["file_path"]) == ("inbox", str(inbox_path))
    assert [(e["shelf_id"], e["file_path"]) for e in state.novel_shelves(novel_id=nid)] == [(sid, str(p))]
    d = state.decisions(nid)[0]
    assert (d["decision"], d["shelf_id"], d["ai_total"]) == ("accept", sid, 7.5)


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


def test_never_overwrites(state, cfg, tmp_path):
    a, fa = novel(state, tmp_path, n=1)
    b, _fb = novel(state, tmp_path, n=2)
    pa = lib.add_to_inbox(state, cfg, a, fa)
    sid = lib.create_shelf(state, cfg, "S")
    (lib.shelf_dir(cfg, "S") / pa.name).write_bytes(b"existing")
    p = lib.accept(state, cfg, a, sid)
    assert p.name != pa.name and (lib.shelf_dir(cfg, "S") / pa.name).read_bytes() == b"existing"
    with pytest.raises(LibraryError):
        lib.accept(state, cfg, b, sid)  # b has no file yet


def test_shelf_rules(state, cfg, tmp_path):
    sid = lib.create_shelf(state, cfg, "One")
    for bad in ("one", "_x", "", "a/b", "CON"):
        with pytest.raises(LibraryError):
            lib.create_shelf(state, cfg, bad)
    nid, f = novel(state, tmp_path)
    inbox_path = lib.add_to_inbox(state, cfg, nid, f)
    lib.accept(state, cfg, nid, sid)
    with pytest.raises(LibraryError):
        lib.delete_shelf(state, cfg, sid)
    lib.rename_shelf(state, cfg, sid, "Two")
    ns = state.novel_shelves(novel_id=nid)
    assert len(ns) == 1 and Path(ns[0]["file_path"]).parent.name == "Two" and Path(ns[0]["file_path"]).exists()
    assert inbox_path.exists()
    assert not (Path(cfg.download.library_dir) / "en" / "One").exists()
    sid2 = lib.create_shelf(state, cfg, "Three")
    lib.move_book(state, cfg, nid, sid2)
    ns2 = state.novel_shelves(novel_id=nid)
    assert len(ns2) == 1 and Path(ns2[0]["file_path"]).parent.name == "Three" and Path(ns2[0]["file_path"]).exists()
    assert inbox_path.exists()
    lib.delete_shelf(state, cfg, sid)
    assert not (Path(cfg.download.library_dir) / "en" / "Two").exists()
    assert [s["name"] for s in state.shelves()] == ["Three"]


def test_accept_multiple_shelves_move_remove_and_cleanup(state, cfg, tmp_path):
    nid, f = novel(state, tmp_path)
    inbox_path = lib.add_to_inbox(state, cfg, nid, f)
    s_a = lib.create_shelf(state, cfg, "Alpha")
    s_b = lib.create_shelf(state, cfg, "Beta")
    s_c = lib.create_shelf(state, cfg, "Gamma")

    p_a = lib.accept(state, cfg, nid, s_a)
    p_b = lib.accept(state, cfg, nid, s_b)
    assert inbox_path.is_file() and p_a.is_file() and p_b.is_file()
    assert state.get_novel(nid)["state"] == "inbox"
    assert {e["shelf_id"] for e in state.novel_shelves(novel_id=nid)} == {s_a, s_b}

    # Copying to the same shelf twice is refused.
    with pytest.raises(LibraryError, match="already on shelf"):
        lib.accept(state, cfg, nid, s_a)

    # Moving without specifying source shelf is refused when on multiple shelves.
    with pytest.raises(LibraryError, match="choose which shelf"):
        lib.move_book(state, cfg, nid, s_c)

    # Moving from Alpha to Gamma leaves Beta and inbox untouched.
    p_c = lib.move_book(state, cfg, nid, s_c, from_shelf_id=s_a)
    assert not p_a.exists() and p_c.is_file() and p_b.is_file() and inbox_path.is_file()
    assert {e["shelf_id"] for e in state.novel_shelves(novel_id=nid)} == {s_b, s_c}

    # Removing from Beta deletes only Beta's copy.
    lib.remove_from_shelf(state, cfg, nid, s_b)
    assert not p_b.exists() and p_c.is_file() and inbox_path.is_file()
    assert {e["shelf_id"] for e in state.novel_shelves(novel_id=nid)} == {s_c}

    # Marking read moves the batch copy to _read and cleans up remaining shelf copies.
    read_path = lib.mark_read(state, cfg, nid)
    assert read_path.is_file() and not inbox_path.exists() and not p_c.exists()
    assert state.novel_shelves(novel_id=nid) == []
    lib.delete_shelf(state, cfg, s_c)

    # Discard also cleans up shelf copies.
    nid2, f2 = novel(state, tmp_path, n=2)
    inbox2 = lib.add_to_inbox(state, cfg, nid2, f2)
    s_d = lib.create_shelf(state, cfg, "Delta")
    p_d = lib.accept(state, cfg, nid2, s_d)
    disc_path = lib.discard(state, cfg, nid2)
    assert disc_path.is_file() and not inbox2.exists() and not p_d.exists()
    assert state.novel_shelves(novel_id=nid2) == []
    lib.delete_shelf(state, cfg, s_d)


def test_remove_legacy_single_copy_shelved_book_returns_to_inbox(state, cfg, tmp_path):
    nid, f = novel(state, tmp_path)
    sid = lib.create_shelf(state, cfg, "LegacyShelf")
    dest = lib.shelf_dir(cfg, "LegacyShelf") / "only.epub"
    f.rename(dest)
    state.set_state(nid, "shelved", file_path=str(dest), shelf_id=sid)
    state.add_novel_shelf(nid, sid, str(dest))

    lib.remove_from_shelf(state, cfg, nid, sid)
    assert not dest.exists()
    n = state.get_novel(nid)
    assert n["state"] == "inbox" and n["shelf_id"] is None
    assert Path(n["file_path"]).is_file()
    assert Path(n["file_path"]).parent == lib.inbox_dir(cfg, "en", lib.HAND_BATCH)
    assert state.novel_shelves(novel_id=nid) == []


def test_import_library(state, cfg, tmp_path):
    src = tmp_path / "old"
    make_epub(src / "a.epub", "The Great Tale", "Ann")
    make_epub(src / "copy" / "b.epub", "Great Tale", "Ann")      # duplicate of a
    make_epub(src / "_inbox" / "c.epub", "Other Book", "Zed")
    (src / "bad.epub").write_bytes(b"not a zip")
    assert lib.import_library(state, cfg, src) == (2, 2)
    by_title = {n["title"]: n for n in state.all_novels()}
    assert by_title["The Great Tale"]["state"] == "shelved"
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


def jam_unlink(monkeypatch, stuck: Path):
    """Make deleting `stuck` fail the way an e-reader holding it open does on Windows."""
    real = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.resolve() == stuck.resolve():
            raise PermissionError(f"in use: {self}")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)


def on_two_shelves(state, cfg, tmp_path):
    nid, f = novel(state, tmp_path)
    lib.add_to_inbox(state, cfg, nid, f)
    a = lib.create_shelf(state, cfg, "Alpha")   # cleaned up first: shelves are listed by name
    b = lib.create_shelf(state, cfg, "Beta")
    return nid, a, lib.accept(state, cfg, nid, a), lib.accept(state, cfg, nid, b)


@pytest.mark.parametrize("op, new_state", [("mark_read", "read"), ("discard", "discarded")])
def test_stuck_shelf_copy_does_not_block_the_state_change(state, cfg, tmp_path, monkeypatch, op, new_state):
    nid, sid, stuck, _ = on_two_shelves(state, cfg, tmp_path)
    jam_unlink(monkeypatch, stuck)
    with pytest.raises(LibraryError, match="could not be removed") as e:
        getattr(lib, op)(state, cfg, nid)
    assert str(stuck) in str(e.value)
    n = state.get_novel(nid)
    assert n["state"] == new_state and Path(n["file_path"]).is_file()
    assert state.decisions(nid)[-1]["decision"] == ("read" if op == "mark_read" else "discard")
    # the leftover keeps its row, so the Shelves page still lists it
    assert stuck.is_file()
    assert [r["shelf_id"] for r in state.novel_shelves(novel_id=nid)] == [sid]
    monkeypatch.undo()                          # closed in the reader: Remove now works
    lib.remove_from_shelf(state, cfg, nid, sid)
    assert not stuck.exists() and state.novel_shelves(novel_id=nid) == []
    assert state.get_novel(nid)["state"] == new_state and Path(n["file_path"]).is_file()


def test_other_shelf_copies_are_removed_when_one_is_stuck(state, cfg, tmp_path, monkeypatch):
    nid, _, stuck, other = on_two_shelves(state, cfg, tmp_path)
    jam_unlink(monkeypatch, stuck)
    with pytest.raises(LibraryError):
        lib.mark_read(state, cfg, nid)
    assert stuck.is_file() and not other.exists()


def test_reject_is_recorded_when_a_shelf_copy_is_stuck(state, cfg, tmp_path, monkeypatch):
    nid, _, stuck, _ = on_two_shelves(state, cfg, tmp_path)
    jam_unlink(monkeypatch, stuck)
    with pytest.raises(LibraryError, match="could not be removed"):
        lib.reject(state, cfg, nid, ["boring"], "")
    n = state.get_novel(nid)
    assert (n["state"], n["reason"]) == ("discarded", "boring")
    assert state.db.execute("SELECT COUNT(*) FROM rejections WHERE novel_id=?", (nid,)).fetchone()[0] == 1


def test_removing_a_leftover_copy_does_not_bring_back_a_deleted_book(state, cfg, tmp_path, monkeypatch):
    nid, sid, stuck, _ = on_two_shelves(state, cfg, tmp_path)
    jam_unlink(monkeypatch, stuck)
    with pytest.raises(LibraryError):
        lib.discard(state, cfg, nid)
    monkeypatch.undo()
    lib.delete_discarded(state, cfg)
    lib.remove_from_shelf(state, cfg, nid, sid)
    assert not stuck.exists() and state.novel_shelves(novel_id=nid) == []
    assert state.get_novel(nid)["state"] == "discarded"


def test_row_of_a_copy_that_is_already_gone_is_dropped(state, cfg, tmp_path):
    nid, f = novel(state, tmp_path)
    lib.add_to_inbox(state, cfg, nid, f)
    sid = lib.create_shelf(state, cfg, "Alpha")
    state.add_novel_shelf(nid, sid, str(tmp_path / "elsewhere" / "gone.epub"))   # outside the library
    lib.mark_read(state, cfg, nid)
    assert state.get_novel(nid)["state"] == "read" and state.novel_shelves(novel_id=nid) == []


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


def test_accept_leaves_no_half_copy(state, cfg, tmp_path, monkeypatch):
    nid, f = novel(state, tmp_path)
    lib.add_to_inbox(state, cfg, nid, f)
    sid = lib.create_shelf(state, cfg, "Alpha")

    def disk_full(src, dst, **kwargs):
        Path(dst).write_bytes(b"half")
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copy2", disk_full)
    with pytest.raises(OSError, match="disk full"):
        lib.accept(state, cfg, nid, sid)
    assert list(lib.shelf_dir(cfg, "Alpha").iterdir()) == [] and state.novel_shelves(novel_id=nid) == []


def test_add_to_inbox_keeps_the_batch_when_the_move_fails(state, cfg, tmp_path, monkeypatch):
    nid, f = novel(state, tmp_path)
    bid = lib.create_batch(state, cfg, "mine")

    def fail(*args, **kwargs):
        raise OSError("no")

    monkeypatch.setattr(shutil, "move", fail)
    with pytest.raises(OSError):
        lib.add_to_inbox(state, cfg, nid, f, batch_id=bid)
    assert state.get_novel(nid)["batch_id"] is None


def test_rename_shelf_updates_resolved_paths(state, cfg, tmp_path, monkeypatch):
    """import-library stores resolved paths; library_dir in config.yaml may be relative."""
    monkeypatch.chdir(tmp_path)
    cfg.download.library_dir = "lib"
    sid = lib.create_shelf(state, cfg, "One")
    make_epub(tmp_path / "lib" / "en" / "One" / "a.epub")
    assert lib.import_library(state, cfg, tmp_path / "lib") == (1, 0)
    lib.rename_shelf(state, cfg, sid, "Two")
    nid = state.all_novels()[0]["id"]
    assert Path(state.get_novel(nid)["file_path"]).is_file()
    assert Path(state.novel_shelves(novel_id=nid)[0]["file_path"]).is_file()
