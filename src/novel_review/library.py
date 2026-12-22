"""Library on disk (PLAN 3a): inbox, shelves, discarded files and importing existing EPUBs.
A library: no CLI or HTTP code. Files are never overwritten: shelving copies a book from its
batch folder in `_inbox/<batch>/` into `<lang>/<shelf>/`, leaving the batch copy in place;
`remove_from_shelf`, `discard`, and `mark_read` clean up shelf copies safely (never deleting
a book's sole remaining file). The only other deletions are `delete_discarded`, removing an
emptied shelf folder, `sweep_tmp` for downloads' leftover temp folders, and undoing the half-made
file of a copy or move that failed.

Layout: <library_dir>/<language>/_inbox/<batch folder>/ holds the books of one run (a batch);
<language>/_read, <language>/_discarded and <language>/<shelf> are flat. Each language has its own."""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import zipfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

from .config import Config
from .dedup import check_duplicate
from .state import State

INBOX, DISCARDED, READ = "_inbox", "_discarded", "_read"
LEGACY_BATCH = "legacy"            # books that were here before batches existed
HAND_BATCH = "added by hand"       # books that no run found: added by URL, imported, downloaded singly
_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
             *(f"lpt{i}" for i in range(1, 10))}


MAX_EPUB_XML_BYTES = 1 * 1024 * 1024     # 1 MiB cap for container.xml / OPF
MAX_EPUB_COVER_BYTES = 15 * 1024 * 1024  # 15 MiB cap for cover image


class LibraryError(Exception):
    pass


class ShelfCopiesLeft(LibraryError):
    """The book was handled and recorded, but some of its shelf copies could not be removed."""

    def __init__(self, message: str, rejection_id: int | None = None) -> None:
        super().__init__(message)
        self.rejection_id = rejection_id   # set by reject(): its chat can still go on


# states a book leaves the shelves in: a shelf row it still has is a copy that could not be removed
_OFF_SHELF = ("read", "discarded")


def check_library_epub(cfg: Config, path: str | Path, *, must_exist: bool = False,
                       cfgs=()) -> Path:
    """Validate that `path` is a non-symlink `.epub` contained within a configured `library_dir`."""
    roots = [Path(c.download.library_dir).resolve() for c in (cfgs or (cfg,)) if c.download.library_dir]
    if not roots:
        roots = [_root(cfg).resolve()]
    raw = str(path) if path is not None else ""
    if not raw.strip():
        raise LibraryError("EPUB path is empty")
    p = Path(raw)
    if p.is_symlink():
        raise LibraryError(f"refusing symlink path: {p}")
    if p.suffix.lower() != ".epub":
        raise LibraryError(f"not an .epub file: {p}")
    resolved = p.resolve()
    if resolved.suffix.lower() != ".epub":
        raise LibraryError(f"not an .epub file: {resolved}")
    if not any(resolved.is_relative_to(r) for r in roots):
        raise LibraryError(f"path is outside the library directory: {p}")
    if must_exist and not resolved.is_file():
        raise LibraryError(f"EPUB file not found: {p}")
    return resolved


def _read_zip_member(z: zipfile.ZipFile, name: str, max_bytes: int) -> bytes:
    """Read a ZIP member enforcing a strict upper bound on both declared and actual bytes."""
    info = z.getinfo(name)
    if info.file_size > max_bytes:
        raise LibraryError(f"ZIP entry {name!r} exceeds {max_bytes} bytes")
    with z.open(info) as f:
        data = f.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise LibraryError(f"ZIP entry {name!r} exceeds {max_bytes} bytes")
    return data


# paths --------------------------------------------------------------------
def _root(cfg: Config) -> Path:
    if not cfg.download.library_dir:
        raise LibraryError("download.library_dir is not set in config.yaml")
    return Path(cfg.download.library_dir)


def _dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def inbox_dir(cfg: Config, lang: str | None = None, folder: str | None = None) -> Path:
    """The language's inbox, or one batch folder in it."""
    base = _root(cfg) / (lang or cfg.language) / INBOX
    return _dir(base / folder if folder else base)


_TMP = re.compile(r"\.tmp-\d+(?:-\d+)?")   # a download's temp folder: .tmp-<nid> or .tmp-<run_id>-<nid>


def sweep_tmp(cfg: Config, lang: str | None = None) -> int:
    """Delete the temp folders that downloads left in the language's inbox (an aborted or killed
    run). Only directories named .tmp-<id> directly inside the inbox, never a link. The caller must
    hold the language's run lock, so no live download owns one. Returns how many were removed."""
    if not cfg.download.library_dir:
        return 0
    base = Path(cfg.download.library_dir) / (lang or cfg.language) / INBOX
    if not base.is_dir():
        return 0
    isjunction = getattr(os.path, "isjunction", lambda p: False)   # Python 3.12+
    n = 0
    for p in base.iterdir():
        if _TMP.fullmatch(p.name) and not p.is_symlink() and not isjunction(p) and p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
            n += 1
    return n


def discarded_dir(cfg: Config, lang: str | None = None) -> Path:
    return _dir(_root(cfg) / (lang or cfg.language) / DISCARDED)


def read_dir(cfg: Config, lang: str | None = None) -> Path:
    return _dir(_root(cfg) / (lang or cfg.language) / READ)


def shelf_dir(cfg: Config, name: str, lang: str | None = None) -> Path:
    return _dir(_root(cfg) / (lang or cfg.language) / name)


# batches ------------------------------------------------------------------
_CYRILLIC = re.compile(r"[а-яё]", re.IGNORECASE)


def book_language(state: State, novel: dict, cfgs=()) -> str:
    """The language of a stored book, the one rule every screen uses: its batch's, else that of
    the config (in `cfgs`) that lists its site, else the site's own. An imported file with no batch
    (imported before import-library set one) has no site to go by: a Cyrillic title makes it Russian."""
    batch = state.get_batch(novel.get("batch_id"))
    if batch:
        return batch["language"]
    if str(novel.get("url") or "").startswith("file:"):
        return "ru" if _CYRILLIC.search(f"{novel.get('title') or ''} {novel.get('author') or ''}") else "en"
    from .runner import novel_language  # runner imports this module
    return novel_language(novel, cfgs)


def batch_folder_name(day: str, name: str, quotas: dict[str, int]) -> str:
    """'2026-12-20 fantasy 60, sci-fi 40', or 'day name' when you typed a name."""
    label = name.strip() or ", ".join(f"{c} {n}" for c, n in quotas.items())
    return _safe_name(f"{day} {label}")


def new_batch(state: State, cfg: Config, quotas: dict[str, int], name: str = "") -> int:
    """Start a batch for a run of this config's language. A folder name already taken gets (2), (3)..."""
    lang = cfg.language
    base = batch_folder_name(date.today().isoformat(), _safe_name(name), quotas)
    folder, n = base, 2
    while state.find_batch(lang, folder) or (_root(cfg) / lang / INBOX / folder).exists():
        folder = f"{base} ({n})"
        n += 1
    return state.add_batch(lang, name.strip(), folder)


def named_batch(state: State, lang: str, name: str) -> dict:
    """The batch with this folder name, made when it does not exist yet (legacy, added by hand)."""
    return state.find_batch(lang, name) or state.get_batch(state.add_batch(lang, name, name))


def _batch_of(state: State, novel: dict, lang: str) -> dict:
    """The batch whose folder holds this book; a book with none goes to 'added by hand'."""
    batch = state.get_batch(novel.get("batch_id"))
    if batch is None:
        batch = named_batch(state, lang, HAND_BATCH)
        state.set_novel_batch(novel["id"], batch["id"])
        novel["batch_id"] = batch["id"]
    return batch


def _valid_batch_folder(state: State, lang: str, name: str, ignore_id: int | None = None) -> str:
    name = name.strip()
    if not name or name.startswith(("_", ".")):
        raise LibraryError("batch name must not be empty or start with '_' or '.'")
    if len(name) > 100:
        raise LibraryError("batch name is too long (max 100 characters)")
    if (_ILLEGAL.search(name) or name != name.rstrip(" .")
            or name.split(".")[0].casefold() in _RESERVED):
        raise LibraryError(f"'{name}' is not a valid folder name")
    existing = state.find_batch(lang, name)
    if existing is not None and existing["id"] != ignore_id:
        raise LibraryError(f"batch '{name}' already exists for {lang}")
    return name


def create_batch(state: State, cfg: Config, name: str, lang: str | None = None) -> int:
    """Create an empty batch and its inbox folder for `lang` (defaults to `cfg.language`)."""
    lang = lang or cfg.language
    if lang not in ("en", "ru"):
        raise LibraryError(f"unsupported language: {lang}")
    folder = _valid_batch_folder(state, lang, name)
    inbox_dir(cfg, lang, folder)
    return state.add_batch(lang, folder, folder)


def rename_batch(state: State, cfg: Config, batch_id: int, new_name: str) -> None:
    """Rename a batch and its `<lang>/_inbox/<folder>` directory, updating stored inbox paths."""
    batch = state.get_batch(batch_id)
    if batch is None:
        raise LibraryError(f"no batch with id {batch_id}")
    new_folder = _valid_batch_folder(state, batch["language"], new_name, ignore_id=batch_id)
    if new_folder == batch["folder"]:
        state.rename_batch(batch_id, new_folder, new_folder)
        return
    base = _root(cfg) / batch["language"] / INBOX
    old, new = base / batch["folder"], base / new_folder
    old_resolved = old.resolve()
    if new.exists() and old_resolved != new.resolve():
        raise LibraryError(f"folder '{new}' already exists")
    if old.is_dir():
        old.rename(new)
    else:
        new.mkdir(parents=True, exist_ok=True)
    for novel in state.novels_in_batch(batch_id):
        fp = novel.get("file_path")
        if fp and Path(fp).parent.resolve() == old_resolved:
            state.set_file_path(novel["id"], str(new / Path(fp).name))
    state.rename_batch(batch_id, new_folder, new_folder)


def delete_batch(state: State, cfg: Config, batch_id: int) -> None:
    """Delete an empty batch (no books in DB, no files in its folder, no running run)."""
    batch = state.get_batch(batch_id)
    if batch is None:
        raise LibraryError(f"no batch with id {batch_id}")
    n_books = len(state.novels_in_batch(batch_id))
    if n_books:
        raise LibraryError(f"batch '{batch['folder']}' is not empty ({n_books} books)")
    folder = _root(cfg) / batch["language"] / INBOX / batch["folder"]
    if folder.is_dir() and any(folder.iterdir()):
        raise LibraryError(f"batch folder '{batch['folder']}' is not empty")
    try:
        state.delete_batch(batch_id)
    except ValueError as e:
        raise LibraryError(str(e)) from e
    if folder.is_dir():
        folder.rmdir()


def move_book_to_batch(state: State, cfg: Config, nid: int, target_batch_id: int, *,
                       cfgs=()) -> Path | None:
    """Reassign a book to another batch of the same language. Moves its EPUB file on disk when
    the book is in `inbox` inside the library; leaves files in place for other states or external
    `file:` imports."""
    novel = _book(state, nid)
    target_batch = state.get_batch(target_batch_id)
    if target_batch is None:
        raise LibraryError(f"no batch with id {target_batch_id}")
    lang = book_language(state, novel, cfgs or (cfg,))
    if target_batch["language"] != lang:
        raise LibraryError(f"batch '{target_batch['folder']}' is for {target_batch['language']} books, "
                           f"this book is {lang}")
    if novel.get("batch_id") == target_batch_id:
        return Path(novel["file_path"]) if novel.get("file_path") else None
    result_path: Path | None = Path(novel["file_path"]) if novel.get("file_path") else None
    if novel["state"] == "inbox" and novel.get("file_path"):
        is_external = False
        try:
            check_library_epub(cfg, novel["file_path"], must_exist=True, cfgs=cfgs)
        except LibraryError:
            if (novel.get("site") == "local"
                    and str(novel.get("url") or "").startswith("file:")):
                is_external = True
            else:
                raise
        if not is_external:
            moved = _move(state, novel, inbox_dir(cfg, lang, target_batch["folder"]))
            state.set_file_path(nid, str(moved))
            result_path = moved
    state.set_novel_batch(nid, target_batch_id)
    return result_path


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


def _move_path(src_path: str | Path, title: str, dest_dir: Path) -> Path:
    """Move a specific EPUB path into dest_dir under a unique name; returns the new path."""
    raw = str(src_path) if src_path is not None else ""
    src = Path(raw)
    if not raw or not src.is_file():
        raise LibraryError(f"EPUB file of '{title}' not found: {src}")
    if src.parent.resolve() == dest_dir.resolve():
        return src
    target = _unique(dest_dir, src.name)
    _move_file(src, target)
    return target


def _move_file(src: Path, target: Path) -> None:
    """Move `src` to the new name `target`, or fail leaving `src` alone. When the rename is refused
    (on Windows: the file is open), shutil.move copies and then fails to delete the source; that
    copy is removed again, else it would sit on disk unknown to the database."""
    try:
        shutil.move(str(src), str(target))
    except OSError:
        _discard_partial(src, target)
        raise


def _discard_partial(src: Path, target: Path) -> None:
    """Best effort: drop `target` after a failed copy or move, only while `src` is still there."""
    if src.is_file():
        with contextlib.suppress(OSError):
            target.unlink(missing_ok=True)


def _move(state: State, novel: dict, dest_dir: Path) -> Path:
    """Move the novel's EPUB into dest_dir under a unique name; returns the new path."""
    return _move_path(novel["file_path"] or "", novel["title"], dest_dir)


def _copy(novel: dict, dest_dir: Path) -> Path:
    """Copy the novel's EPUB into dest_dir under a unique name; returns the copy's path."""
    src = Path(novel["file_path"] or "")
    if not novel["file_path"] or not src.is_file():
        raise LibraryError(f"EPUB file of '{novel['title']}' not found: {src}")
    target = _unique(dest_dir, src.name)
    try:
        shutil.copy2(str(src), str(target))
    except OSError:
        _discard_partial(src, target)
        raise
    return target


def _unlink_shelf_copy(cfg: Config, path: str | Path, *, keep: Path | None = None, cfgs=()) -> None:
    """Remove a shelf copy inside a configured library directory (never touching `keep`).
    A copy that is already gone is not an error, wherever it was."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return
    resolved = check_library_epub(cfg, path, cfgs=cfgs)
    if keep is not None and resolved == keep.resolve():
        return
    if resolved.is_file():
        resolved.unlink()


def _cleanup_shelf_copies(state: State, cfg: Config, nid: int, *, keep: Path | None = None,
                          cfgs=()) -> list[str]:
    """Unlink every shelf copy recorded for `nid` (except `keep`). A copy that cannot be removed
    does not stop the others and keeps its novel_shelves row, so the Shelves page still shows it
    and Remove can be tried again. Returns one message per such copy."""
    stuck = []
    for entry in state.novel_shelves(novel_id=nid):
        try:
            _unlink_shelf_copy(cfg, entry["file_path"], keep=keep, cfgs=cfgs)
        except (LibraryError, OSError) as e:
            stuck.append(f"{entry['file_path']} ({e})")
        else:
            state.remove_novel_shelf(nid, entry["shelf_id"])
    return stuck


def _raise_stuck(novel: dict, done: str, stuck: list[str],
                 rejection_id: int | None = None) -> None:
    """Report leftover shelf copies, once the database already says what happened to the book."""
    if stuck:
        raise ShelfCopiesLeft(f"'{novel['title']}' is {done}, but these shelf copies could not be "
                              f"removed (still listed under Shelves; remove them there): "
                              + "; ".join(stuck), rejection_id)


def _filename(novel: dict) -> str:
    title = _safe_name(novel["title"]) or "untitled"
    author = _safe_name(novel["author"] or "")
    return f"{title} - {author}.epub" if author else f"{title}.epub"


# inbox, accept, discard ----------------------------------------------------
def add_to_inbox(state: State, cfg: Config, nid: int, epub_path: str | Path, *, cfgs=(),
                 batch_id: int | None = None) -> Path:
    novel = _book(state, nid)
    src = Path(epub_path)
    if not src.is_file():
        raise LibraryError(f"EPUB not found: {src}")
    lang = book_language(state, novel, cfgs or (cfg,))
    if batch_id is not None:
        batch = state.get_batch(batch_id)
        if batch is None:
            raise LibraryError(f"no batch with id {batch_id}")
        if batch["language"] != lang:
            raise LibraryError(f"batch '{batch['folder']}' is for {batch['language']} books, "
                               f"this book is {lang}")
    else:
        batch = _batch_of(state, novel, lang)
    target = _unique(inbox_dir(cfg, lang, batch["folder"]), _filename(novel))
    _move_file(src, target)
    if batch_id is not None:
        state.set_novel_batch(nid, batch["id"])
    state.set_state(nid, "inbox", file_path=str(target))
    return target


def _latest_total(state: State, nid: int) -> float | None:
    scores = state.get_scores(nid)
    return scores[-1]["total"] if scores else None


def accept(state: State, cfg: Config, nid: int, shelf_id: int, *, cfgs=()) -> Path:
    """Copy a book from its batch folder onto a shelf, keeping it in its batch on disk and in
    the inbox UI. A book can be copied onto multiple shelves."""
    novel = _book(state, nid)
    if novel["state"] not in ("inbox", "shelved"):
        raise LibraryError("only books in the inbox or on a shelf can be copied to a shelf")
    shelf = state.get_shelf(shelf_id)
    if shelf is None:
        raise LibraryError(f"no shelf with id {shelf_id}")
    lang = book_language(state, novel, cfgs or (cfg,))
    if shelf["language"] != lang:
        raise LibraryError(f"shelf '{shelf['name']}' is for {shelf['language']} books, "
                           f"this book is {lang}")
    if state.get_novel_shelf(nid, shelf_id) is not None:
        raise LibraryError(f"'{novel['title']}' is already on shelf '{shelf['name']}'")
    target = _copy(novel, shelf_dir(cfg, shelf["name"], lang))
    state.add_novel_shelf(nid, shelf_id, str(target))
    state.add_decision(nid, "accept", shelf_id, _latest_total(state, nid))
    return target


def _discard(state: State, cfg: Config, novel: dict, *, cfgs=()) -> tuple[Path, list[str]]:
    """Discard the book; returns its new path and the shelf copies that stayed behind."""
    nid = novel["id"]
    target = _move(state, novel, discarded_dir(cfg, book_language(state, novel, cfgs or (cfg,))))
    # the file has moved: record that before touching the shelf copies, which may fail
    state.set_state(nid, "discarded", file_path=str(target))
    state.clear_shelf_id(nid)
    state.add_decision(nid, "discard", None, _latest_total(state, nid))
    return target, _cleanup_shelf_copies(state, cfg, nid, keep=target, cfgs=cfgs)


def discard(state: State, cfg: Config, nid: int, *, cfgs=()) -> Path:
    """Raises LibraryError, with the book already discarded, if a shelf copy stayed behind."""
    novel = _book(state, nid)
    target, stuck = _discard(state, cfg, novel, cfgs=cfgs)
    _raise_stuck(novel, "discarded", stuck)
    return target


def reject(state: State, cfg: Config, nid: int, tags: list[str], note: str,
           category: str | None = None, *, cfgs=()) -> int:
    """Discard a downloaded book and record why. Returns the id of the rejection (the chat that
    follows hangs on it)."""
    novel = _book(state, nid)
    _, stuck = _discard(state, cfg, novel, cfgs=cfgs)
    reason = "; ".join([*tags, note.strip()] if note.strip() else tags) or "rejected by you"
    state.set_state(nid, "discarded", reason=reason)
    rid = state.add_rejection(nid, category, tags, note.strip())
    _raise_stuck(novel, "rejected", stuck, rid)
    return rid


def _own_batch_dir(state: State, cfg: Config, novel: dict, *, cfgs=()) -> Path:
    """The inbox folder of the batch the book came from (a book taken back lands where it started)."""
    lang = book_language(state, novel, cfgs or (cfg,))
    return inbox_dir(cfg, lang, _batch_of(state, novel, lang)["folder"])


def undo_discard(state: State, cfg: Config, nid: int, *, cfgs=()) -> Path:
    novel = _book(state, nid)
    if novel["state"] != "discarded":
        raise LibraryError("book is not discarded")
    target = _move(state, novel, _own_batch_dir(state, cfg, novel, cfgs=cfgs))
    state.set_state(nid, "inbox", file_path=str(target))
    return target


def mark_read(state: State, cfg: Config, nid: int, *, cfgs=()) -> Path:
    """A book from the inbox or a shelf that you have already read: it goes to the read folder and
    is never fetched again. The decision counts as a keep for 'AI vs you'."""
    novel = _book(state, nid)
    if novel["state"] not in ("inbox", "shelved"):
        raise LibraryError("only books in the inbox or on a shelf can be marked as read")
    target = _move(state, novel, read_dir(cfg, book_language(state, novel, cfgs or (cfg,))))
    state.set_state(nid, "read", file_path=str(target))
    state.clear_shelf_id(nid)
    state.add_decision(nid, "read", None, _latest_total(state, nid))
    _raise_stuck(novel, "marked as read",
                 _cleanup_shelf_copies(state, cfg, nid, keep=target, cfgs=cfgs))
    return target


def undo_read(state: State, cfg: Config, nid: int, *, cfgs=()) -> Path:
    """Take a book off the read list: back to the inbox."""
    novel = _book(state, nid)
    if novel["state"] != "read":
        raise LibraryError("book is not on the read list")
    target = _move(state, novel, _own_batch_dir(state, cfg, novel, cfgs=cfgs))
    state.set_state(nid, "inbox", file_path=str(target))
    return target


def delete_discarded(state: State, cfg: Config, *, cfgs=()) -> int:
    """Delete the EPUB files of discarded books. Rows stay (state 'discarded', no file_path)
    so the book is never fetched again."""
    count = 0
    refused: list[str] = []
    for novel in state.all_novels("discarded"):
        if not novel["file_path"]:
            continue
        try:
            path = check_library_epub(cfg, novel["file_path"], cfgs=cfgs)
        except LibraryError as e:   # one odd row must not keep the others from being deleted
            refused.append(f"#{novel['id']}: {e}")
            continue
        if path.is_file():
            path.unlink()
            count += 1
        state.set_file_path(novel["id"], None)
    if refused:
        raise LibraryError(f"deleted {count}; left {len(refused)} alone: " + "; ".join(refused))
    return count


# shelves ------------------------------------------------------------------
def _valid_shelf_name(state: State, name: str, ignore_id: int | None = None) -> str:
    # one name list for both languages: a shelf name is taken once, whatever its language
    name = name.strip()
    if not name or name.startswith("_"):
        raise LibraryError("shelf name must not be empty or start with '_'")
    if _ILLEGAL.search(name) or name != name.rstrip(" .") or name.split(".")[0].casefold() in _RESERVED:
        raise LibraryError(f"'{name}' is not a valid folder name")
    for s in state.shelves():
        if s["id"] != ignore_id and s["name"].casefold() == name.casefold():
            raise LibraryError(f"shelf '{name}' already exists")
    return name


def create_shelf(state: State, cfg: Config, name: str, lang: str | None = None) -> int:
    lang = lang or cfg.language
    name = _valid_shelf_name(state, name)
    shelf_dir(cfg, name, lang)
    return state.add_shelf(name, lang)


def rename_shelf(state: State, cfg: Config, shelf_id: int, new_name: str) -> None:
    shelf = state.get_shelf(shelf_id)
    if shelf is None:
        raise LibraryError(f"no shelf with id {shelf_id}")
    new_name = _valid_shelf_name(state, new_name, ignore_id=shelf_id)
    base = _root(cfg) / shelf["language"]
    old, new = base / shelf["name"], base / new_name
    old_resolved = old.resolve()   # stored paths may be resolved (import-library) or not
    if new.exists() and old_resolved != new.resolve():
        raise LibraryError(f"folder '{new}' already exists")
    if old.is_dir():
        old.rename(new)
    else:
        new.mkdir(parents=True, exist_ok=True)
    for row in state.novel_shelves(shelf_id=shelf_id):
        fp = row["file_path"]
        if fp and Path(fp).parent.resolve() == old_resolved:
            state.set_novel_shelf_path(row["novel_id"], shelf_id, str(new / Path(fp).name))
    for novel in state.all_novels("shelved"):
        fp = novel["file_path"]
        if novel["shelf_id"] == shelf_id and fp and Path(fp).parent.resolve() == old_resolved:
            state.set_file_path(novel["id"], str(new / Path(fp).name))
    state.rename_shelf(shelf_id, new_name)


def delete_shelf(state: State, cfg: Config, shelf_id: int) -> None:
    shelf = state.get_shelf(shelf_id)
    if shelf is None:
        raise LibraryError(f"no shelf with id {shelf_id}")
    folder = _root(cfg) / shelf["language"] / shelf["name"]
    if folder.is_dir() and any(folder.iterdir()):
        raise LibraryError(f"shelf '{shelf['name']}' is not empty")
    try:
        state.delete_shelf(shelf_id)
    except ValueError as e:
        raise LibraryError(str(e)) from e
    if folder.is_dir():
        folder.rmdir()


def move_book(state: State, cfg: Config, nid: int, shelf_id: int, *,
              from_shelf_id: int | None = None, cfgs=()) -> Path:
    """Move a book's copy from one shelf to another (leaving other shelves and inbox intact)."""
    novel = _book(state, nid)
    if novel["state"] in _OFF_SHELF:
        raise LibraryError(f"'{novel['title']}' is {novel['state']}: this is a leftover copy, "
                           "remove it instead of moving it")
    entries = state.novel_shelves(novel_id=nid)
    if from_shelf_id is not None:
        src_entry = next((e for e in entries if e["shelf_id"] == from_shelf_id), None)
        if src_entry is None:
            raise LibraryError("book is not on that shelf")
    elif len(entries) == 1:
        src_entry = entries[0]
    elif len(entries) > 1:
        raise LibraryError("choose which shelf to move the book from")
    else:
        raise LibraryError("only shelved books can be moved; use accept")
    shelf = state.get_shelf(shelf_id)
    if shelf is None:
        raise LibraryError(f"no shelf with id {shelf_id}")
    lang = book_language(state, novel, cfgs or (cfg,))
    if shelf["language"] != lang:
        raise LibraryError(f"shelf '{shelf['name']}' is for {shelf['language']} books, "
                           f"this book is {lang}")
    if shelf_id == src_entry["shelf_id"]:
        return Path(src_entry["file_path"])
    if state.get_novel_shelf(nid, shelf_id) is not None:
        raise LibraryError(f"'{novel['title']}' is already on shelf '{shelf['name']}'")
    target = _move_path(src_entry["file_path"], novel["title"], shelf_dir(cfg, shelf["name"], lang))
    state.remove_novel_shelf(nid, src_entry["shelf_id"])
    state.add_novel_shelf(nid, shelf_id, str(target))
    if novel["state"] == "shelved" and novel["file_path"] == src_entry["file_path"]:
        state.set_state(nid, "shelved", file_path=str(target), shelf_id=shelf_id)
    return target


def remove_from_shelf(state: State, cfg: Config, nid: int, shelf_id: int, *, cfgs=()) -> None:
    """Remove a book from one shelf. Deletes the shelf copy when another copy exists (inbox or
    another shelf) or the book is read or discarded (a leftover copy, even if the book's own file
    is gone); for a legacy single-copy shelved book, moves it back to its batch inbox."""
    novel = _book(state, nid)
    entry = state.get_novel_shelf(nid, shelf_id)
    if entry is None:
        raise LibraryError("book is not on that shelf")
    others = [e for e in state.novel_shelves(novel_id=nid) if e["shelf_id"] != shelf_id]
    has_other_file = bool(
        novel["file_path"]
        and Path(novel["file_path"]).is_file()
        and Path(novel["file_path"]).resolve() != Path(entry["file_path"]).resolve()
    )
    leftover = novel["state"] in _OFF_SHELF
    if has_other_file or others or leftover:
        _unlink_shelf_copy(
            cfg, entry["file_path"],
            keep=Path(novel["file_path"]) if has_other_file else None,
            cfgs=cfgs,
        )
        state.remove_novel_shelf(nid, shelf_id)
        if novel["state"] == "shelved" and not has_other_file and others:
            state.set_state(nid, "shelved", file_path=others[0]["file_path"],
                            shelf_id=others[0]["shelf_id"])
    else:
        target = _move_path(entry["file_path"], novel["title"],
                            _own_batch_dir(state, cfg, novel, cfgs=cfgs))
        state.remove_novel_shelf(nid, shelf_id)
        state.set_state(nid, "inbox", file_path=str(target))
        state.clear_shelf_id(nid)


# import -------------------------------------------------------------------
def read_epub_meta(path: Path) -> tuple[str, str | None]:
    """(title, author) from the EPUB's OPF; raises LibraryError if unreadable."""
    try:
        with zipfile.ZipFile(path) as z:
            container = ET.fromstring(
                _read_zip_member(z, "META-INF/container.xml", MAX_EPUB_XML_BYTES)
            )
            rootfile = next(e for e in container.iter() if e.tag.endswith("rootfile"))
            opf = ET.fromstring(
                _read_zip_member(z, rootfile.attrib["full-path"], MAX_EPUB_XML_BYTES)
            )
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
    Each book goes into the 'added by hand' batch of the config's language: that is its language
    from then on (an imported file has no site to tell it). Returns (imported, skipped)."""
    base = Path(dir)
    root = (_root(cfg) / cfg.language).resolve() if cfg.download.library_dir else None
    known = [SimpleNamespace(**n) for n in state.all_novels()]
    # books on the manual list wait for exactly this file: the file fills the row instead of being
    # skipped as a duplicate of it
    waiting = [k for k in known if k.state == "approved" and not k.file_path
               and state.get_stage(k.id, "manual")]
    known = [k for k in known if k not in waiting]
    decided = state.decided_pairs()
    imported = skipped = 0
    batch = None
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
        held = check_duplicate(cand, waiting, cfg.dedup, decided)
        if held.kind == "duplicate":
            nid = held.match.id
            shelf_id = _shelf_for(state, root, path)
            new_state = "inbox" if INBOX in (*parts, base.name) else "shelved"
            resolved = str(path.resolve())
            state.set_state(nid, new_state, file_path=resolved, shelf_id=shelf_id)
            if new_state == "shelved" and shelf_id is not None:
                state.add_novel_shelf(nid, shelf_id, resolved)
            state.clear_stages(nid, ["manual", "error"])
            state.drop_pending(nid)
            waiting.remove(held.match)
            known.append(SimpleNamespace(**state.get_novel(nid)))
            imported += 1
            continue
        if check_duplicate(cand, known, cfg.dedup, decided).kind == "duplicate":
            skipped += 1
            continue
        nid = state.add_novel(url=cand.url, site="local", title=title, author=author)
        batch = batch or named_batch(state, cfg.language, HAND_BATCH)
        state.assign_batch(nid, batch["id"])
        shelf_id = _shelf_for(state, root, path)
        new_state = "inbox" if INBOX in (*parts, base.name) else "shelved"
        resolved = str(path.resolve())
        state.set_state(nid, new_state, file_path=resolved, shelf_id=shelf_id)
        if new_state == "shelved" and shelf_id is not None:
            state.add_novel_shelf(nid, shelf_id, resolved)
        known.append(SimpleNamespace(**state.get_novel(nid)))
        imported += 1
    return imported, skipped


def _url(path: Path) -> str:
    return path.resolve().as_uri()


def _shelf_for(state: State, root: Path | None, path: Path) -> int | None:
    """Existing shelf whose folder holds the file, if any (`root` is the language's folder)."""
    if root is None or path.resolve().parent.parent != root:
        return None
    for s in state.shelves(root.name):
        if s["name"] == path.resolve().parent.name:
            return s["id"]
    return None


# the move from the old flat layout ------------------------------------------
def _old_layout(root: Path, path: Path, languages) -> bool:
    """True for a file straight inside one folder of the library root (_inbox/x.epub, a shelf's
    x.epub): the layout before there was a folder per language."""
    try:
        parts = path.resolve().relative_to(root.resolve()).parts
    except ValueError:
        return False
    return len(parts) == 2 and parts[0] not in languages


def plan_legacy_move(state: State, cfg: Config, languages=("en", "ru"), *, cfgs=()) -> list[dict]:
    """What `migrate-library` would move: one entry per book still in the old flat layout, with the
    folder it goes to. Inbox books go to the language's 'legacy' batch. Nothing is changed here.
    A book on a shelf whose books are of two languages is left out with a reason."""
    effective_cfgs = cfgs or (cfg,)
    root = _root(cfg)
    books = [n for n in state.novels_in_states(("inbox", "shelved", "read", "discarded"))
             if n["file_path"] and Path(n["file_path"]).is_file()
             and _old_layout(root, Path(n["file_path"]), languages)]
    shelf_langs: dict[int, set[str]] = {}
    for n in books:
        if n["state"] == "shelved":
            shelf_langs.setdefault(n["shelf_id"], set()).add(book_language(state, n, effective_cfgs))
    plan = []
    for n in books:
        lang = book_language(state, n, effective_cfgs)
        entry = {"id": n["id"], "title": n["title"], "state": n["state"], "lang": lang,
                 "src": Path(n["file_path"]), "skip": ""}
        if n["state"] == "inbox":
            entry["dst_dir"] = root / lang / INBOX / LEGACY_BATCH
        elif n["state"] == "read":
            entry["dst_dir"] = root / lang / READ
        elif n["state"] == "discarded":
            entry["dst_dir"] = root / lang / DISCARDED
        else:
            shelf = state.get_shelf(n["shelf_id"]) if n["shelf_id"] else None
            if shelf is None:
                entry["skip"] = "on a shelf that no longer exists"
            elif len(shelf_langs.get(n["shelf_id"], ())) > 1:
                entry["skip"] = f"shelf '{shelf['name']}' mixes languages: split it by hand"
            else:
                entry["dst_dir"] = root / lang / shelf["name"]
        plan.append(entry)
    return plan


def apply_legacy_move(state: State, cfg: Config, plan: list[dict]) -> tuple[int, int]:
    """Do the plan: move each file (never overwriting), record its new path, put the book in the
    language's 'legacy' batch and set the language of the shelves it moved to. Removes the old
    folders that end up empty. Returns (moved, skipped)."""
    moved = skipped = 0
    old_dirs: set[Path] = set()
    for e in plan:
        if e["skip"]:
            skipped += 1
            continue
        novel = _book(state, e["id"])
        src = Path(novel["file_path"] or "")
        if not src.is_file():
            skipped += 1
            continue
        dst_dir = _dir(e["dst_dir"])
        target = _unique(dst_dir, src.name)
        shutil.move(str(src), str(target))
        state.set_file_path(novel["id"], str(target))
        old_dirs.add(src.parent)
        if e["state"] == "shelved" and novel["shelf_id"]:
            state.set_shelf_language(novel["shelf_id"], e["lang"])
            state.add_novel_shelf(novel["id"], novel["shelf_id"], str(target))
        if novel.get("batch_id") is None:
            state.assign_batch(novel["id"], named_batch(state, e["lang"], LEGACY_BATCH)["id"])
        moved += 1
    for d in old_dirs:
        try:
            d.rmdir()   # only when empty
        except OSError:
            pass
    return moved, skipped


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
            return _read_zip_member(z, name, MAX_EPUB_COVER_BYTES), _IMAGE_TYPES[Path(name).suffix.lower()]
    except (OSError, zipfile.BadZipFile, LibraryError):
        return None
