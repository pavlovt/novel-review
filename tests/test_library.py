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
    lib.add_to_inbox(state, cfg, nid, f)
    sid = lib.create_shelf(state, cfg, "Favourites")
    p = lib.accept(state, cfg, nid, sid)
    assert p.parent.name == "Favourites" and p.exists()
    n = state.get_novel(nid)
    assert (n["state"], n["shelf_id"], n["file_path"]) == ("shelved", sid, str(p))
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
    lib.add_to_inbox(state, cfg, nid, f)
    lib.accept(state, cfg, nid, sid)
    with pytest.raises(LibraryError):
        lib.delete_shelf(state, cfg, sid)
    lib.rename_shelf(state, cfg, sid, "Two")
    n = state.get_novel(nid)
    assert Path(n["file_path"]).parent.name == "Two" and Path(n["file_path"]).exists()
    assert not (Path(cfg.download.library_dir) / "One").exists()
    sid2 = lib.create_shelf(state, cfg, "Three")
    lib.move_book(state, cfg, nid, sid2)
    assert Path(state.get_novel(nid)["file_path"]).parent.name == "Three"
    lib.delete_shelf(state, cfg, sid)
    assert not (Path(cfg.download.library_dir) / "Two").exists()
    assert [s["name"] for s in state.shelves()] == ["Three"]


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
