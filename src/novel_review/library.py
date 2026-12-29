"""Library on disk (PLAN 3a): inbox, read and discarded files, favorites with their categories,
and importing existing EPUBs. A library: no CLI or HTTP code. Files are never overwritten by a
move; the one replacement is `replace_epub`, a newer download of the same book. Favorites are a
mark in the database: no file is copied. The only deletions are `delete_discarded`, removing an
empty run folder, `sweep_tmp` for downloads' leftover temp folders, and undoing the half-made
file of a move that failed.

Layout: <library_dir>/<language>/_inbox/<batch folder>/ holds the books of one run (a batch);
<language>/_read and <language>/_discarded are flat. Each language has its own."""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from lxml import etree

from . import engine, fb2
from .config import Config
from .cycles import Fetched
from .dedup import check_duplicate
from .filters import Candidate, matching_categories
from .samlib import title_score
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


class FavoriteBook(LibraryError):
    """The book is in Favorites: deleting it needs your yes first."""


_CAN_FAVORITE = ("inbox", "read")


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


def check_library_file(cfg: Config, novel: dict, *, must_exist: bool = False, cfgs=()) -> Path:
    """`check_library_epub` for any stored book: the EPUB of a single one, the folder of a cycle.
    That folder must be one a cycle can have: right inside a run's folder, _read or _discarded."""
    if not novel.get("cycle"):
        return check_library_epub(cfg, novel["file_path"], must_exist=must_exist, cfgs=cfgs)
    raw = novel["file_path"] or ""
    if not raw.strip():
        raise LibraryError("the cycle has no folder")
    p = Path(raw)
    if p.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(p):
        raise LibraryError(f"refusing linked folder: {p}")
    resolved = p.resolve()
    for root in {Path(c.download.library_dir).resolve() for c in (cfgs or (cfg,)) if c.download.library_dir}:
        if resolved.is_relative_to(root):
            parts = resolved.relative_to(root).parts
            if len(parts) == (4 if len(parts) > 1 and parts[1] == INBOX else 3) and parts[1] in (INBOX, READ, DISCARDED):
                if must_exist and not resolved.is_dir():
                    raise LibraryError(f"folder not found: {p}")
                return resolved
    raise LibraryError(f"not the folder of a cycle in the library: {p}")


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
    while True:
        while state.find_batch(lang, folder) or (_root(cfg) / lang / INBOX / folder).exists():
            folder = f"{base} ({n})"
            n += 1
        try:
            return state.add_batch(lang, name.strip(), folder)
        except sqlite3.IntegrityError:
            if not state.find_batch(lang, folder):
                raise
            # a run started at the same moment took this name: the next number


def named_batch(state: State, lang: str, name: str) -> dict:
    """The batch with this folder name, made when it does not exist yet (legacy, added by hand)."""
    found = state.find_batch(lang, name)
    if found:
        return found
    try:
        return state.get_batch(state.add_batch(lang, name, name))
    except sqlite3.IntegrityError:   # made just now by a run beside this one
        found = state.find_batch(lang, name)
        if not found:
            raise
        return found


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
        raise LibraryError("run name must not be empty or start with '_' or '.'")
    if len(name) > 100:
        raise LibraryError("run name is too long (max 100 characters)")
    if (_ILLEGAL.search(name) or name != name.rstrip(" .")
            or name.split(".")[0].casefold() in _RESERVED):
        raise LibraryError(f"'{name}' is not a valid folder name")
    existing = state.find_batch(lang, name)
    if existing is not None and existing["id"] != ignore_id:
        raise LibraryError(f"run '{name}' already exists for {lang}")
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
        raise LibraryError(f"no run with id {batch_id}")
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
        raise LibraryError(f"no run with id {batch_id}")
    n_books = len(state.novels_in_batch(batch_id))
    if n_books:
        raise LibraryError(f"run '{batch['folder']}' is not empty ({n_books} books)")
    folder = _root(cfg) / batch["language"] / INBOX / batch["folder"]
    if folder.is_dir() and any(folder.iterdir()):
        raise LibraryError(f"run folder '{batch['folder']}' is not empty")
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
        raise LibraryError(f"no run with id {target_batch_id}")
    lang = book_language(state, novel, cfgs or (cfg,))
    if target_batch["language"] != lang:
        raise LibraryError(f"run '{target_batch['folder']}' is for {target_batch['language']} books, "
                           f"this book is {lang}")
    if novel.get("batch_id") == target_batch_id:
        return Path(novel["file_path"]) if novel.get("file_path") else None
    result_path: Path | None = Path(novel["file_path"]) if novel.get("file_path") else None
    if novel["state"] == "inbox" and novel.get("file_path"):
        is_external = False
        try:
            check_library_file(cfg, novel, must_exist=True, cfgs=cfgs)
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


def _unique_dir(folder: Path, name: str) -> Path:
    target, n = folder / name, 2
    while target.exists():
        target = folder / f"{name} ({n})"
        n += 1
    return target


def _move(state: State, novel: dict, dest_dir: Path) -> Path:
    """Move the novel's EPUB into dest_dir under a unique name; returns the new path. A cycle's
    folder moves as a whole, or (one of its books is open) not at all."""
    if novel["cycle"]:
        src = Path(novel["file_path"] or "")
        if not novel["file_path"] or not src.is_dir():
            raise LibraryError(f"folder of '{novel['title']}' not found: {src}")
        if src.parent.resolve() == dest_dir.resolve():
            return src
        target = _unique_dir(dest_dir, src.name)
        try:
            os.rename(src, target)   # never a copy: shutil.move would leave half of an open folder behind
        except PermissionError as e:
            raise LibraryError(f"cannot move '{src.name}': close its books in your reader and try again") from e
        return target
    return _move_path(novel["file_path"] or "", novel["title"], dest_dir)


def _filename(novel: dict) -> str:
    title = _safe_name(novel["title"]) or "untitled"
    author = _safe_name(novel["author"] or "")
    return f"{title} - {author}.epub" if author else f"{title}.epub"


# inbox, accept, discard ----------------------------------------------------
def _part_name(part: dict, count: int) -> str:
    return f"{part['number']:0{max(2, len(str(count)))}d} - {_safe_name(part['title']) or 'untitled'}.epub"


def add_cycle_files(state: State, cfg: Config, nid: int, fetched: Fetched, *, cfgs=(),
                    batch_id: int | None = None, extra: dict[str, Path] | None = None) -> Path:
    """File books of a cycle in its folder (made when it has none yet): '01 - Title.epub', ... The
    notes say why the others have no file. `extra`: files that are no known book of the cycle,
    kept under their own names. A cycle that waited for its files goes to the inbox."""
    novel = _book(state, nid)
    if novel["state"] == "discarded":
        raise LibraryError(f"'{novel['title']}' is discarded: undo that first")
    extra = extra or {}
    parts = {p["url"]: p for p in state.cycle_parts(nid)}
    lang = book_language(state, novel, cfgs or (cfg,))
    folder = Path(novel["file_path"]) if novel["file_path"] else None
    if folder is not None:
        folder = check_library_file(cfg, novel, cfgs=cfgs)
    fresh = folder is None or not folder.is_dir()
    if fresh and not fetched.files and not extra:
        raise LibraryError("no file for the cycle")
    if fresh:
        if novel["state"] == "read":
            base = read_dir(cfg, lang)
        else:
            batch = state.get_batch(batch_id) if batch_id is not None else _batch_of(state, novel, lang)
            if batch is None:
                raise LibraryError(f"no run with id {batch_id}")
            if batch["language"] != lang:
                raise LibraryError(f"run '{batch['folder']}' is for {batch['language']} books, this one is {lang}")
            base = inbox_dir(cfg, lang, batch["folder"])
        folder = _unique_dir(base, Path(_filename(novel)).name.removesuffix(".epub"))
        folder.mkdir()
    placed: dict[str, Path] = {}
    done: list[Path] = []
    try:
        for url, src in fetched.files.items():
            target = _unique(folder, _part_name(parts[url], len(parts)))
            _move_file(Path(src), target)
            placed[url] = target
            done.append(target)
        for name, src in extra.items():
            target = _unique(folder, f"{_safe_name(name) or 'book'}.epub")
            _move_file(Path(src), target)
            done.append(target)
    except OSError:   # only files put here just now are taken away again
        for path in done:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
        if fresh:
            with contextlib.suppress(OSError):
                folder.rmdir()
        raise
    for url, path in placed.items():
        try:
            chapters = engine.epub_chapter_count(path) or None
        except engine.EngineError:
            chapters = None
        state.update_part(nid, url, file_name=path.name, note="", skip=0, chapters=chapters)
    for url, note in fetched.notes.items():
        if url in parts and url not in placed:
            state.update_part(nid, url, note=note)
    if fresh and novel["state"] != "read":
        if batch_id is not None:
            state.set_novel_batch(nid, batch_id)
        state.set_state(nid, "inbox", file_path=str(folder))
        if novel.get("run_id") and not novel["file_path"]:
            _count_in_run(state, novel, [c for c in cfgs or (cfg,) if getattr(c, "language", "en") == lang])
    elif fresh:
        state.set_file_path(nid, str(folder))
    return folder


def replace_part(state: State, cfg: Config, nid: int, part: dict, new_path: str | Path, *, cfgs=()) -> bool:
    """Put a newer download of one book of a cycle over its file, only when it holds more text."""
    old = check_library_file(cfg, _book(state, nid), must_exist=True, cfgs=cfgs) / part["file_name"]
    if old.is_file() and _text_length(Path(new_path)) <= _text_length(old):
        return False
    try:
        os.replace(new_path, old)
    except PermissionError as e:
        raise LibraryError(f"cannot replace '{old.name}': close the book in your reader and try again") from e
    return True


def add_to_inbox(state: State, cfg: Config, nid: int, epub_path: str | Path | Fetched, *, cfgs=(),
                 batch_id: int | None = None) -> Path:
    """File a download: one EPUB, or what was found of a cycle."""
    novel = _book(state, nid)
    if isinstance(epub_path, Fetched):
        return add_cycle_files(state, cfg, nid, epub_path, cfgs=cfgs, batch_id=batch_id)
    src = Path(epub_path)
    if not src.is_file():
        raise LibraryError(f"EPUB not found: {src}")
    lang = book_language(state, novel, cfgs or (cfg,))
    if batch_id is not None:
        batch = state.get_batch(batch_id)
        if batch is None:
            raise LibraryError(f"no run with id {batch_id}")
        if batch["language"] != lang:
            raise LibraryError(f"run '{batch['folder']}' is for {batch['language']} books, "
                               f"this book is {lang}")
    else:
        batch = _batch_of(state, novel, lang)
    target = _unique(inbox_dir(cfg, lang, batch["folder"]), _filename(novel))
    _move_file(src, target)
    if batch_id is not None:
        state.set_novel_batch(nid, batch["id"])
    state.set_state(nid, "inbox", file_path=str(target))
    if novel.get("run_id") and not novel["file_path"]:
        _count_in_run(state, novel, [c for c in cfgs or (cfg,) if getattr(c, "language", "en") == lang])
    return target


def _count_in_run(state: State, novel: dict, cfgs) -> None:
    """Count the book for the run it was put back into, in the first of the run's categories it
    matches, else in the run's first one."""
    run_cats = list(state.quota_status(novel["run_id"]))
    matched = (c for cfg in cfgs for c in matching_categories(Candidate.from_row(novel), cfg))
    category = next((c for c in matched if c in run_cats), run_cats[0] if run_cats else None)
    if category is not None:
        state.count_in_run(novel["run_id"], category)


def _latest_total(state: State, nid: int) -> float | None:
    scores = state.get_scores(nid)
    return scores[-1]["total"] if scores else None


def _discard(state: State, cfg: Config, novel: dict, *, cfgs=(), drop_favorite=False) -> Path:
    """Discard the book; returns its new path. A favorite is only discarded with `drop_favorite`,
    and leaves Favorites once its file has moved (a file that is open stays, favorite and all)."""
    nid = novel["id"]
    favorite = state.get_favorite(nid) is not None
    if favorite and not drop_favorite:
        raise FavoriteBook(f"'{novel['title']}' is in Favorites: confirm that you want to delete it")
    target = _move(state, novel, discarded_dir(cfg, book_language(state, novel, cfgs or (cfg,))))
    state.set_state(nid, "discarded", file_path=str(target))
    if favorite:
        state.remove_favorite(nid)
    state.add_decision(nid, "discard", None, _latest_total(state, nid))
    return target


def discard(state: State, cfg: Config, nid: int, *, cfgs=(), drop_favorite=False) -> Path:
    return _discard(state, cfg, _book(state, nid), cfgs=cfgs, drop_favorite=drop_favorite)


def reject(state: State, cfg: Config, nid: int, tags: list[str], note: str,
           category: str | None = None, *, cfgs=(), drop_favorite=False) -> int:
    """Discard a downloaded book and record why. Returns the id of the rejection (the chat that
    follows hangs on it)."""
    _discard(state, cfg, _book(state, nid), cfgs=cfgs, drop_favorite=drop_favorite)
    reason = "; ".join([*tags, note.strip()] if note.strip() else tags) or "rejected by you"
    state.set_state(nid, "discarded", reason=reason)
    return state.add_rejection(nid, category, tags, note.strip())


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
    """A book from the inbox that you have already read: it goes to the read folder and
    is never fetched again. The decision counts as a keep for 'AI vs you'."""
    novel = _book(state, nid)
    if novel["state"] != "inbox":
        raise LibraryError("only books in the inbox can be marked as read")
    target = _move(state, novel, read_dir(cfg, book_language(state, novel, cfgs or (cfg,))))
    state.set_state(nid, "read", file_path=str(target))
    state.add_decision(nid, "read", None, _latest_total(state, nid))
    return target


def add_read_file(state: State, cfg: Config, nid: int, epub_path: str | Path | Fetched, *, cfgs=()) -> Path:
    """File the download of a book that was marked as read before it had a file. It stays read."""
    novel = _book(state, nid)
    if novel["state"] != "read" or novel["file_path"]:   # changed while the download ran
        raise LibraryError(f"'{novel['title']}' is no longer a read book without a file")
    if isinstance(epub_path, Fetched):
        return add_cycle_files(state, cfg, nid, epub_path, cfgs=cfgs)
    target = _unique(read_dir(cfg, book_language(state, novel, cfgs or (cfg,))), _filename(novel))
    _move_file(Path(epub_path), target)
    state.set_file_path(nid, str(target))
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
            path = check_library_file(cfg, novel, cfgs=cfgs)
        except LibraryError as e:   # one odd row must not keep the others from being deleted
            refused.append(f"#{novel['id']}: {e}")
            continue
        if path.is_file():
            path.unlink()
            count += 1
        elif novel["cycle"] and path.is_dir():   # its books only: anything else you put there stays
            for epub in [p for p in path.iterdir() if p.is_file() and p.suffix.lower() == ".epub"]:
                epub.unlink()
            count += 1
            with contextlib.suppress(OSError):
                path.rmdir()
        state.set_file_path(novel["id"], None)
    if refused:
        raise LibraryError(f"deleted {count}; left {len(refused)} alone: " + "; ".join(refused))
    return count


# favorites and categories ---------------------------------------------------
def add_favorite(state: State, nid: int) -> None:
    """Mark a book you have (in the inbox or read) as a favorite. No file is copied or moved."""
    novel = _book(state, nid)
    if novel["state"] not in _CAN_FAVORITE:
        raise LibraryError(f"'{novel['title']}' is {novel['state']}: only books in the inbox or "
                           "already read can be favorites")
    # keeping a book from the inbox is your yes to the AI's pick ("AI vs you")
    if state.add_favorite(nid) and novel["state"] == "inbox":
        state.add_decision(nid, "accept", None, _latest_total(state, nid))


def _category(state: State, category_id: int) -> dict:
    category = state.get_category(category_id)
    if category is None:
        raise LibraryError(f"no category with id {category_id}")
    return category


def _valid_category_name(state: State, name: str, parent_id: int | None,
                         ignore_id: int | None = None) -> str:
    name = " ".join(name.split())
    if not name or len(name) > 80:
        raise LibraryError("a category name must have 1 to 80 characters")
    for c in state.categories():   # casefold in Python: SQLite's NOCASE knows only ASCII
        if c["parent_id"] == parent_id and c["id"] != ignore_id and c["name"].casefold() == name.casefold():
            raise LibraryError(f"category '{name}' already exists")
    return name


def create_category(state: State, name: str, parent_id: int | None = None) -> int:
    """Two levels: categories, and subcategories inside them."""
    if parent_id is not None and _category(state, parent_id)["parent_id"] is not None:
        raise LibraryError("a subcategory cannot have subcategories of its own")
    return state.add_category(_valid_category_name(state, name, parent_id), parent_id)


def rename_category(state: State, category_id: int, name: str) -> None:
    parent_id = _category(state, category_id)["parent_id"]
    state.rename_category(category_id, _valid_category_name(state, name, parent_id, category_id))


def delete_category(state: State, category_id: int) -> None:
    _category(state, category_id)
    state.delete_category(category_id)


def set_categories(state: State, nid: int, category_ids: list[int]) -> None:
    """Put a favorite in exactly these categories (it can be in several)."""
    if state.get_favorite(nid) is None:
        raise LibraryError(f"'{_book(state, nid)['title']}' is not in Favorites")
    for category_id in category_ids:
        _category(state, category_id)
    state.set_favorite_categories(nid, category_ids)


# updating a book -------------------------------------------------------------
def _text_length(path: Path) -> int:
    try:
        return fb2.epub_stats(path.read_bytes())["text_length"]
    except (fb2.Fb2Error, OSError):
        return 0


def replace_epub(state: State, cfg: Config, nid: int, new_path: str | Path, listed: int,
                 *, cfgs=()) -> int | None:
    """Replace the book's file with a newer download, only when it holds more: returns the number
    of chapters gained, 0 when the old file is kept, or None when it gained text whose chapters
    cannot be counted. `listed` is the source's chapter count at the time of the download. The
    book's own count moves only by what actually arrived, so missing chapters show up again."""
    novel = _book(state, nid)
    if novel["state"] not in _CAN_FAVORITE:
        raise LibraryError(f"'{novel['title']}' was {novel['state']} during the download")
    new = Path(new_path)
    old = Path(novel["file_path"]) if novel["file_path"] else None
    new_n = engine.epub_chapter_count(new)
    if old is None or not old.is_file():   # no file to compare with: the download becomes it
        lang = book_language(state, novel, cfgs or (cfg,))
        folder = read_dir(cfg, lang) if novel["state"] == "read" else _own_batch_dir(state, cfg, novel, cfgs=cfgs)
        target = _unique(folder, _filename(novel))
        _move_file(new, target)
        state.set_file_path(nid, str(target))
        if new_n >= listed:
            state.set_chapters(nid, listed)
        return new_n or None
    check_library_epub(cfg, old, cfgs=cfgs)
    old_n = engine.epub_chapter_count(old)
    if old_n and new_n:
        gained: int | None = max(0, new_n - old_n)
    else:
        gained = None if _text_length(new) > _text_length(old) else 0
    if gained == 0:
        return 0
    try:
        os.replace(new, old)
    except PermissionError as e:
        raise LibraryError(f"cannot replace '{old.name}': close the book in your reader and try again") from e
    if gained is None:
        return None
    if novel["chapters"] is not None:
        state.set_chapters(nid, max(novel["chapters"], min(listed, novel["chapters"] + gained)))
    elif new_n >= listed:
        state.set_chapters(nid, listed)
    return gained


# import -------------------------------------------------------------------
def read_epub_meta(path: Path) -> tuple[str, str | None]:
    """(title, author) from the EPUB's OPF; raises LibraryError if unreadable."""
    # the file may be one you were sent: no entities are expanded and nothing is fetched
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
    try:
        with zipfile.ZipFile(path) as z:
            container = etree.fromstring(
                _read_zip_member(z, "META-INF/container.xml", MAX_EPUB_XML_BYTES), parser=parser)
            rootfile = next(e for e in container.iter() if isinstance(e.tag, str) and e.tag.endswith("rootfile"))
            opf = etree.fromstring(
                _read_zip_member(z, rootfile.attrib["full-path"], MAX_EPUB_XML_BYTES), parser=parser)
    except (zipfile.BadZipFile, KeyError, StopIteration, etree.XMLSyntaxError, ValueError, OSError) as e:
        raise LibraryError(f"cannot read {path}: {e}") from e

    def first(tag: str) -> str | None:
        for e in opf.iter():
            if isinstance(e.tag, str) and e.tag.endswith("}" + tag) and e.text and e.text.strip():
                return e.text.strip()
        return None

    return first("title") or path.stem, first("creator")


def import_library(state: State, cfg: Config, dir: str | Path) -> tuple[int, int]:
    """Register existing EPUBs under dir so duplicate checks count them. Files stay in place.
    Each book goes into the 'added by hand' batch of the config's language: that is its language
    from then on (an imported file has no site to tell it). Returns (imported, skipped)."""
    base = Path(dir)
    known = [SimpleNamespace(**n) for n in state.all_novels()]
    # books on the manual list wait for exactly this file: the file fills the row instead of being
    # skipped as a duplicate of it
    waiting = [k for k in known if k.state == "approved" and not k.file_path and not k.cycle
               and state.get_stage(k.id, "manual")]
    known = [k for k in known if k not in waiting and not k.cycle]
    folders = set()       # of the cycles: their files are known
    parts: list = []      # the books that cycles you accepted still lack
    for c in state.cycles():
        if c["file_path"]:
            folders.add(Path(c["file_path"]).resolve())
        for p in c["parts"]:
            book = SimpleNamespace(url=p["url"], title=p["title"], author=p["author"], alt_names=[], synopsis=None,
                                   site=c["site"], chapters=None, cycle_id=c["id"], part_url=p["url"])
            wanted = c["state"] in ("approved", "inbox", "read") and not p["file_name"] and not p["own_id"]
            (parts if wanted else known).append(book)
    decided = state.decided_pairs()
    imported = skipped = 0
    batch = None
    for path in sorted(base.rglob("*.epub")):
        inside = path.relative_to(base).parts[:-1]
        if DISCARDED in inside or path.parent.resolve() in folders or state.find_by_url(_url(path)):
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
            state.set_state(nid, "inbox", file_path=str(path.resolve()))
            state.clear_stages(nid, ["manual", "error"])
            state.drop_pending(nid)
            waiting.remove(held.match)
            known.append(SimpleNamespace(**state.get_novel(nid)))
            imported += 1
            continue
        same = [p for p in parts if title_score(p.title, title) > 0]   # volumes differ only by number
        held = check_duplicate(cand, same, cfg.dedup, decided)
        if held.kind == "duplicate":   # copied into the cycle's folder: the file you have stays in place
            with tempfile.TemporaryDirectory(prefix="novel-import-") as tmp:
                copy = Path(shutil.copy2(path, Path(tmp) / "book.epub"))
                folders.add(add_cycle_files(state, cfg, held.match.cycle_id,
                                            Fetched({held.match.part_url: copy})).resolve())
            state.clear_stages(held.match.cycle_id, ["manual", "error"])
            parts.remove(held.match)
            known.append(held.match)
            imported += 1
            continue
        if check_duplicate(cand, known, cfg.dedup, decided).kind == "duplicate":
            skipped += 1
            continue
        nid = state.add_novel(url=cand.url, site="local", title=title, author=author)
        batch = batch or named_batch(state, cfg.language, HAND_BATCH)
        state.assign_batch(nid, batch["id"])
        state.set_state(nid, "inbox", file_path=str(path.resolve()))
        known.append(SimpleNamespace(**state.get_novel(nid)))
        imported += 1
    return imported, skipped


def _url(path: Path) -> str:
    return path.resolve().as_uri()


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
    folder it goes to. Inbox books go to the language's 'legacy' batch. Nothing is changed here."""
    effective_cfgs = cfgs or (cfg,)
    root = _root(cfg)
    books = [n for n in state.novels_in_states(("inbox", "read", "discarded"))
             if n["file_path"] and Path(n["file_path"]).is_file()
             and _old_layout(root, Path(n["file_path"]), languages)]
    plan = []
    for n in books:
        lang = book_language(state, n, effective_cfgs)
        entry = {"id": n["id"], "title": n["title"], "state": n["state"], "lang": lang,
                 "src": Path(n["file_path"]), "skip": ""}
        if n["state"] == "inbox":
            entry["dst_dir"] = root / lang / INBOX / LEGACY_BATCH
        elif n["state"] == "read":
            entry["dst_dir"] = root / lang / READ
        else:
            entry["dst_dir"] = root / lang / DISCARDED
        plan.append(entry)
    return plan


def apply_legacy_move(state: State, cfg: Config, plan: list[dict]) -> tuple[int, int]:
    """Do the plan: move each file (never overwriting), record its new path, put the book in the
    language's 'legacy' batch. Removes the old folders that end up empty. Returns (moved, skipped)."""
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
    first image in the file. None when the file is missing, unreadable or has no image. For the
    folder of a cycle: the cover of its first book."""
    if Path(epub_path).is_dir():
        epub_path = next(iter(sorted(Path(epub_path).glob("*.epub"))), epub_path)
    try:
        with zipfile.ZipFile(epub_path) as z:
            images = [n for n in z.namelist() if Path(n).suffix.lower() in _IMAGE_TYPES]
            if not images:
                return None
            name = next((n for n in images if "cover" in Path(n).name.lower()), images[0])
            return _read_zip_member(z, name, MAX_EPUB_COVER_BYTES), _IMAGE_TYPES[Path(name).suffix.lower()]
    except (OSError, zipfile.BadZipFile, LibraryError):
        return None
