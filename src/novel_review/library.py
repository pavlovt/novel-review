"""Library on disk (PLAN 3a): inbox, shelves, discarded files and importing existing EPUBs.
A library: no CLI or HTTP code. Files are only moved, never overwritten; the only deletion is
delete_discarded (plus removing an emptied shelf folder)."""
from __future__ import annotations

import re
import shutil
import zipfile
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

from .config import Config
from .dedup import check_duplicate
from .state import State

INBOX, DISCARDED, READ = "_inbox", "_discarded", "_read"
_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
             *(f"lpt{i}" for i in range(1, 10))}


class LibraryError(Exception):
    pass


# paths --------------------------------------------------------------------
def _root(cfg: Config) -> Path:
    if not cfg.download.library_dir:
        raise LibraryError("download.library_dir is not set in config.yaml")
    return Path(cfg.download.library_dir)


def _dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def inbox_dir(cfg: Config) -> Path:
    return _dir(_root(cfg) / INBOX)


def discarded_dir(cfg: Config) -> Path:
    return _dir(_root(cfg) / DISCARDED)


def read_dir(cfg: Config) -> Path:
    return _dir(_root(cfg) / READ)


def shelf_dir(cfg: Config, name: str) -> Path:
    return _dir(_root(cfg) / name)


def _safe_name(text: str, limit: int = 100) -> str:
    text = " ".join(_ILLEGAL.sub(" ", text).split()).strip(" .")
    text = text[:limit].strip(" .")
    if text.split(".")[0].casefold() in _RESERVED:
        text = "_" + text
    return text


def _unique(folder: Path, filename: str) -> Path:
    target = folder / filename
    stem, suffix, n = target.stem, target.suffix, 2
    while target.exists():
        target = folder / f"{stem} ({n}){suffix}"
        n += 1
    return target


def _book(state: State, nid: int) -> dict:
    novel = state.get_novel(nid)
    if novel is None:
        raise LibraryError(f"no novel with id {nid}")
    return novel


def _move(state: State, novel: dict, dest_dir: Path) -> Path:
    """Move the novel's EPUB into dest_dir under a unique name; returns the new path."""
    src = Path(novel["file_path"] or "")
    if not novel["file_path"] or not src.is_file():
        raise LibraryError(f"EPUB file of '{novel['title']}' not found: {src}")
    if src.parent.resolve() == dest_dir.resolve():
        return src
    target = _unique(dest_dir, src.name)
    shutil.move(str(src), str(target))
    return target


def _filename(novel: dict) -> str:
    title = _safe_name(novel["title"]) or "untitled"
    author = _safe_name(novel["author"] or "")
    return f"{title} - {author}.epub" if author else f"{title}.epub"


# inbox, accept, discard ----------------------------------------------------
def add_to_inbox(state: State, cfg: Config, nid: int, epub_path: str | Path) -> Path:
    novel = _book(state, nid)
    src = Path(epub_path)
    if not src.is_file():
        raise LibraryError(f"EPUB not found: {src}")
    target = _unique(inbox_dir(cfg), _filename(novel))
    shutil.move(str(src), str(target))
    state.set_state(nid, "inbox", file_path=str(target))
    return target


def _latest_total(state: State, nid: int) -> float | None:
    scores = state.get_scores(nid)
    return scores[-1]["total"] if scores else None


def _to_shelf(state: State, cfg: Config, novel: dict, shelf_id: int) -> Path:
    shelf = state.get_shelf(shelf_id)
    if shelf is None:
        raise LibraryError(f"no shelf with id {shelf_id}")
    target = _move(state, novel, shelf_dir(cfg, shelf["name"]))
    state.set_state(novel["id"], "shelved", file_path=str(target), shelf_id=shelf_id)
    return target


def accept(state: State, cfg: Config, nid: int, shelf_id: int) -> Path:
    target = _to_shelf(state, cfg, _book(state, nid), shelf_id)
    state.add_decision(nid, "accept", shelf_id, _latest_total(state, nid))
    return target


def discard(state: State, cfg: Config, nid: int) -> Path:
    novel = _book(state, nid)
    target = _move(state, novel, discarded_dir(cfg))
    state.set_state(nid, "discarded", file_path=str(target))
    state.add_decision(nid, "discard", None, _latest_total(state, nid))
    return target


def reject(state: State, cfg: Config, nid: int, tags: list[str], note: str,
           category: str | None = None) -> int:
    """Discard a downloaded book and record why. Returns the id of the rejection (the chat that
    follows hangs on it)."""
    discard(state, cfg, nid)
    reason = "; ".join([*tags, note.strip()] if note.strip() else tags) or "rejected by you"
    state.set_state(nid, "discarded", reason=reason)
    return state.add_rejection(nid, category, tags, note.strip())


def undo_discard(state: State, cfg: Config, nid: int) -> Path:
    novel = _book(state, nid)
    if novel["state"] != "discarded":
        raise LibraryError("book is not discarded")
    target = _move(state, novel, inbox_dir(cfg))
    state.set_state(nid, "inbox", file_path=str(target))
    return target


def mark_read(state: State, cfg: Config, nid: int) -> Path:
    """A book from the inbox or a shelf that you have already read: it goes to the read folder and
    is never fetched again. The decision counts as a keep for 'AI vs you'."""
    novel = _book(state, nid)
    if novel["state"] not in ("inbox", "shelved"):
        raise LibraryError("only books in the inbox or on a shelf can be marked as read")
    target = _move(state, novel, read_dir(cfg))
    state.set_state(nid, "read", file_path=str(target))
    state.add_decision(nid, "read", None, _latest_total(state, nid))
    return target


def undo_read(state: State, cfg: Config, nid: int) -> Path:
    """Take a book off the read list: back to the inbox."""
    novel = _book(state, nid)
    if novel["state"] != "read":
        raise LibraryError("book is not on the read list")
    target = _move(state, novel, inbox_dir(cfg))
    state.set_state(nid, "inbox", file_path=str(target))
    return target


def delete_discarded(state: State, cfg: Config) -> int:
    """Delete the EPUB files of discarded books. Rows stay (state 'discarded', no file_path)
    so the book is never fetched again."""
    count = 0
    for novel in state.all_novels("discarded"):
        if not novel["file_path"]:
            continue
        path = Path(novel["file_path"])
        if path.is_file():
            path.unlink()
            count += 1
        state.set_file_path(novel["id"], None)
    return count


# shelves ------------------------------------------------------------------
def _valid_shelf_name(state: State, name: str, ignore_id: int | None = None) -> str:
    name = name.strip()
    if not name or name.startswith("_"):
        raise LibraryError("shelf name must not be empty or start with '_'")
    if _ILLEGAL.search(name) or name != name.rstrip(" .") or name.split(".")[0].casefold() in _RESERVED:
        raise LibraryError(f"'{name}' is not a valid folder name")
    for s in state.shelves():
        if s["id"] != ignore_id and s["name"].casefold() == name.casefold():
            raise LibraryError(f"shelf '{name}' already exists")
    return name


def create_shelf(state: State, cfg: Config, name: str) -> int:
    name = _valid_shelf_name(state, name)
    shelf_dir(cfg, name)
    return state.add_shelf(name)


def rename_shelf(state: State, cfg: Config, shelf_id: int, new_name: str) -> None:
    shelf = state.get_shelf(shelf_id)
    if shelf is None:
        raise LibraryError(f"no shelf with id {shelf_id}")
    new_name = _valid_shelf_name(state, new_name, ignore_id=shelf_id)
    old, new = _root(cfg) / shelf["name"], _root(cfg) / new_name
    if new.exists() and old.resolve() != new.resolve():
        raise LibraryError(f"folder '{new}' already exists")
    if old.is_dir():
        old.rename(new)
    else:
        new.mkdir(parents=True, exist_ok=True)
    for novel in state.all_novels("shelved"):
        fp = novel["file_path"]
        if novel["shelf_id"] == shelf_id and fp and Path(fp).parent == old:
            state.set_file_path(novel["id"], str(new / Path(fp).name))
    state.rename_shelf(shelf_id, new_name)


def delete_shelf(state: State, cfg: Config, shelf_id: int) -> None:
    shelf = state.get_shelf(shelf_id)
    if shelf is None:
        raise LibraryError(f"no shelf with id {shelf_id}")
    folder = _root(cfg) / shelf["name"]
    if folder.is_dir() and any(folder.iterdir()):
        raise LibraryError(f"shelf '{shelf['name']}' is not empty")
    try:
        state.delete_shelf(shelf_id)
    except ValueError as e:
        raise LibraryError(str(e)) from e
    if folder.is_dir():
        folder.rmdir()


def move_book(state: State, cfg: Config, nid: int, shelf_id: int) -> Path:
    novel = _book(state, nid)
    if novel["state"] != "shelved":
        raise LibraryError("only shelved books can be moved; use accept")
    return _to_shelf(state, cfg, novel, shelf_id)


# import -------------------------------------------------------------------
def read_epub_meta(path: Path) -> tuple[str, str | None]:
    """(title, author) from the EPUB's OPF; raises LibraryError if unreadable."""
    try:
        with zipfile.ZipFile(path) as z:
            container = ET.fromstring(z.read("META-INF/container.xml"))
            rootfile = next(e for e in container.iter() if e.tag.endswith("rootfile"))
            opf = ET.fromstring(z.read(rootfile.attrib["full-path"]))
    except (zipfile.BadZipFile, KeyError, StopIteration, ET.ParseError, OSError) as e:
        raise LibraryError(f"cannot read {path}: {e}") from e

    def first(tag: str) -> str | None:
        for e in opf.iter():
            if e.tag.endswith("}" + tag) and e.text and e.text.strip():
                return e.text.strip()
        return None

    return first("title") or path.stem, first("creator")


def import_library(state: State, cfg: Config, dir: str | Path) -> tuple[int, int]:
    """Register existing EPUBs under dir so duplicate checks count them. Files stay in place.
    Returns (imported, skipped)."""
    base = Path(dir)
    root = _root(cfg).resolve() if cfg.download.library_dir else None
    known = [SimpleNamespace(**n) for n in state.all_novels()]
    decided = state.decided_pairs()
    imported = skipped = 0
    for path in sorted(base.rglob("*.epub")):
        parts = path.relative_to(base).parts[:-1]
        if DISCARDED in parts or state.find_by_url(_url(path)):
            skipped += 1
            continue
        try:
            title, author = read_epub_meta(path)
        except LibraryError:
            skipped += 1
            continue
        cand = SimpleNamespace(url=_url(path), title=title, author=author, alt_names=[],
                               synopsis=None, site="local", chapters=None)
        if check_duplicate(cand, known, cfg.dedup, decided).kind == "duplicate":
            skipped += 1
            continue
        nid = state.add_novel(url=cand.url, site="local", title=title, author=author)
        shelf_id = _shelf_for(state, root, path)
        state.set_state(nid, "inbox" if INBOX in (*parts, base.name) else "shelved",
                        file_path=str(path.resolve()), shelf_id=shelf_id)
        known.append(SimpleNamespace(**state.get_novel(nid)))
        imported += 1
    return imported, skipped


def _url(path: Path) -> str:
    return path.resolve().as_uri()


def _shelf_for(state: State, root: Path | None, path: Path) -> int | None:
    """Existing shelf whose folder holds the file, if any."""
    if root is None or path.resolve().parent.parent != root:
        return None
    for s in state.shelves():
        if s["name"] == path.resolve().parent.name:
            return s["id"]
    return None


# covers ---------------------------------------------------------------------
_IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                ".gif": "image/gif", ".webp": "image/webp"}


def cover_image(epub_path: str | Path) -> tuple[bytes, str] | None:
    """(bytes, mime type) of the EPUB's cover: the first image named like a cover, else the
    first image in the file. None when the file is missing, unreadable or has no image."""
    try:
        with zipfile.ZipFile(epub_path) as z:
            images = [n for n in z.namelist() if Path(n).suffix.lower() in _IMAGE_TYPES]
            if not images:
                return None
            name = next((n for n in images if "cover" in Path(n).name.lower()), images[0])
            return z.read(name), _IMAGE_TYPES[Path(name).suffix.lower()]
    except (OSError, zipfile.BadZipFile):
        return None
