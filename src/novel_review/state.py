"""SQLite state (WAL): novels, stage results, scores, runs and quotas, favorites and their
categories, duplicates, and the user's decisions. A library: no CLI or HTTP code."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS novels (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,          -- normalised
    site TEXT NOT NULL,
    title TEXT NOT NULL,
    author TEXT,
    alt_names TEXT NOT NULL DEFAULT '[]',
    synopsis TEXT,
    genres TEXT NOT NULL DEFAULT '[]',
    tags TEXT NOT NULL DEFAULT '[]',
    status TEXT,                       -- completed / ongoing
    chapters INTEGER,
    rating REAL, votes INTEGER, rating_scale REAL,
    last_update TEXT,
    state TEXT NOT NULL DEFAULT 'candidate',
        -- candidate, rejected, approved, downloaded, inbox, discarded, read
    reason TEXT,
    shelf_id INTEGER REFERENCES shelves(id),
    file_path TEXT,
    created TEXT NOT NULL, updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stage_results (
    novel_id INTEGER NOT NULL REFERENCES novels(id),
    stage TEXT NOT NULL,
    verdict TEXT NOT NULL,             -- pass / reject / hold
    reason TEXT, data TEXT, ts TEXT NOT NULL,
    PRIMARY KEY (novel_id, stage)
);
CREATE TABLE IF NOT EXISTS scores (
    id INTEGER PRIMARY KEY,
    novel_id INTEGER NOT NULL REFERENCES novels(id),
    model TEXT NOT NULL, criteria TEXT NOT NULL, total REAL, reason TEXT, ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    started TEXT NOT NULL, finished TEXT, status TEXT NOT NULL DEFAULT 'running', summary TEXT
);
CREATE TABLE IF NOT EXISTS run_quotas (
    run_id INTEGER NOT NULL REFERENCES runs(id),
    category TEXT NOT NULL, wanted INTEGER NOT NULL, got INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, category)
);
CREATE TABLE IF NOT EXISTS shelves (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS duplicate_links (
    novel_a INTEGER NOT NULL REFERENCES novels(id),
    novel_b INTEGER NOT NULL REFERENCES novels(id),
    status TEXT NOT NULL,              -- possible / same / different
    score REAL, ts TEXT NOT NULL,
    PRIMARY KEY (novel_a, novel_b), CHECK (novel_a < novel_b)
);
-- the book a run (or a download) is working on, so that runs side by side never share one
CREATE TABLE IF NOT EXISTS claims (
  novel_id INTEGER PRIMARY KEY REFERENCES novels(id) ON DELETE CASCADE,
  owner TEXT NOT NULL,
  pid INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY,
    novel_id INTEGER NOT NULL REFERENCES novels(id),
    decision TEXT NOT NULL,            -- accept / discard / approve / reject
    shelf_id INTEGER, ai_total REAL, ts TEXT NOT NULL
);
"""

# Schema changes after the first release, applied in order; PRAGMA user_version counts them.
MIGRATIONS = [
    # 1: has_mtl, and source_url (the url as discovered, for fetching)
    ("ALTER TABLE novels ADD COLUMN has_mtl INTEGER NOT NULL DEFAULT 0;"
     " ALTER TABLE novels ADD COLUMN source_url TEXT;"),
    # 2: borderline reviews waiting for an Opus batch (prompt kept until the answer is applied)
    ("CREATE TABLE pending_reviews ("
     " novel_id INTEGER PRIMARY KEY REFERENCES novels(id), prompt TEXT NOT NULL,"
     " batch_id TEXT, attempts INTEGER NOT NULL DEFAULT 0, created TEXT NOT NULL);"),
    # 3: indexes for the lookups that grow with the library
    ("CREATE INDEX idx_novels_state ON novels(state);"
     " CREATE INDEX idx_scores_novel ON scores(novel_id);"
     " CREATE INDEX idx_decisions_novel ON decisions(novel_id);"),
    # 4: why you rejected a downloaded book, the chat about it, and the rules that came out of it
    ("CREATE TABLE rejections ("
     " id INTEGER PRIMARY KEY, novel_id INTEGER NOT NULL REFERENCES novels(id),"
     " category TEXT, tags TEXT NOT NULL DEFAULT '[]', note TEXT NOT NULL DEFAULT '', ts TEXT NOT NULL);"
     " CREATE TABLE rejection_chat ("
     " id INTEGER PRIMARY KEY, rejection_id INTEGER NOT NULL REFERENCES rejections(id),"
     " role TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', rule TEXT, scope TEXT, ts TEXT NOT NULL);"
     " CREATE TABLE user_rules ("
     " id INTEGER PRIMARY KEY, text TEXT NOT NULL, scope TEXT NOT NULL DEFAULT 'all',"
     " active INTEGER NOT NULL DEFAULT 1, rejection_id INTEGER, created TEXT NOT NULL);"
     " CREATE INDEX idx_chat_rejection ON rejection_chat(rejection_id);"),
    # 5: the sample chapters fetched for the review, kept so a rejection can be checked later
    ("CREATE TABLE samples ("
     " novel_id INTEGER NOT NULL REFERENCES novels(id), serial INTEGER NOT NULL,"
     " title TEXT NOT NULL DEFAULT '', text TEXT NOT NULL, ts TEXT NOT NULL,"
     " PRIMARY KEY (novel_id, serial));"),
    # 6: a rule can be judged from the sample chapters only, not from the synopsis
    ("ALTER TABLE user_rules ADD COLUMN chapters_only INTEGER NOT NULL DEFAULT 0;"),
    # 7: batches (one per run, in a language) and per-language shelves. A novel belongs to the
    # batch of the run that first reviewed it; its file sits in that batch's folder in the inbox.
    ("CREATE TABLE batches ("
     " id INTEGER PRIMARY KEY, language TEXT NOT NULL, name TEXT NOT NULL DEFAULT '',"
     " folder TEXT NOT NULL, created TEXT NOT NULL, UNIQUE (language, folder));"
     " ALTER TABLE runs ADD COLUMN batch_id INTEGER REFERENCES batches(id);"
     " ALTER TABLE novels ADD COLUMN batch_id INTEGER REFERENCES batches(id);"
     " ALTER TABLE shelves ADD COLUMN language TEXT NOT NULL DEFAULT 'en';"
     " CREATE INDEX idx_novels_batch ON novels(batch_id);"),
    # 8: many-to-many novel_shelves so shelving copies a book from its batch folder instead of
    # moving it, allowing the same book on multiple shelves while keeping it in its batch.
    ("CREATE TABLE novel_shelves ("
     " novel_id INTEGER NOT NULL REFERENCES novels(id),"
     " shelf_id INTEGER NOT NULL REFERENCES shelves(id),"
     " file_path TEXT NOT NULL,"
     " ts TEXT NOT NULL,"
     " PRIMARY KEY (novel_id, shelf_id));"
     " CREATE INDEX idx_novel_shelves_shelf ON novel_shelves(shelf_id);"
     " INSERT OR IGNORE INTO novel_shelves (novel_id, shelf_id, file_path, ts)"
     " SELECT id, shelf_id, file_path, updated FROM novels"
     " WHERE state = 'shelved' AND shelf_id IS NOT NULL AND file_path IS NOT NULL;"),
    # 9: shelves become Favorites (a mark on the book, no file copies) with your own categories
    # and subcategories. Every old shelf turns into a category and its books into favorites.
    # The shelves and novel_shelves tables stay, unused: they record where the old copies are.
    ("CREATE TABLE favorites ("
     " novel_id INTEGER PRIMARY KEY REFERENCES novels(id) ON DELETE CASCADE, added TEXT NOT NULL,"
     " first_seen INTEGER, seen INTEGER, checked TEXT, error TEXT);"
     " CREATE TABLE categories ("
     " id INTEGER PRIMARY KEY, name TEXT NOT NULL,"
     " parent_id INTEGER REFERENCES categories(id) ON DELETE CASCADE);"
     " CREATE TABLE favorite_categories ("
     " novel_id INTEGER NOT NULL REFERENCES favorites(novel_id) ON DELETE CASCADE,"
     " category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,"
     " PRIMARY KEY (novel_id, category_id));"
     " CREATE INDEX idx_favorite_categories_category ON favorite_categories(category_id);"
     " INSERT INTO categories (id, name) SELECT id, name FROM shelves;"
     " INSERT INTO favorites (novel_id, added)"
     " SELECT ns.novel_id, MIN(ns.ts) FROM novel_shelves ns JOIN novels n ON n.id = ns.novel_id"
     " WHERE n.state IN ('inbox', 'shelved', 'read') GROUP BY ns.novel_id;"
     " INSERT INTO favorite_categories (novel_id, category_id)"
     " SELECT ns.novel_id, ns.shelf_id FROM novel_shelves ns"
     " JOIN favorites f ON f.novel_id = ns.novel_id;"
     " UPDATE novels SET state='inbox', shelf_id=NULL WHERE state='shelved';"),
    # the sites a run was started for, so that it can be continued; and the last run, if closing the
    # app had ended it, becomes the paused run it now would be
    ("ALTER TABLE runs ADD COLUMN sites TEXT;"
     " UPDATE runs SET status='paused', finished=NULL WHERE id=(SELECT MAX(id) FROM runs)"
     " AND status='failed' AND summary LIKE 'interrupted:%';"),
    # when you yourself confirmed that a book is rejected or approved (its state does not say who
    # decided); the books you had rejected or approved by hand already count
    ("ALTER TABLE novels ADD COLUMN confirmed TEXT;"
     " UPDATE novels SET confirmed=updated WHERE state='rejected'"
     " AND reason IN ('reject by user', 'manual list: dismissed by user');"
     " UPDATE novels SET confirmed=updated WHERE state IN ('approved', 'downloaded', 'inbox')"
     " AND (SELECT decision FROM decisions d WHERE d.novel_id=novels.id ORDER BY d.id DESC LIMIT 1)"
     " = 'approve';"),
    # the run a book was put back into when you asked for it after that run had rejected it
    "ALTER TABLE novels ADD COLUMN run_id INTEGER;",
    # 1: you gave this category no number of its own; it has a share of the run's total
    "ALTER TABLE run_quotas ADD COLUMN shared INTEGER NOT NULL DEFAULT 0;",
    # cycles (series) of the Russian sites. A cycle is one row of novels, decided on as a whole:
    # `cycle` is how many books it has (0 for a single book), `source_url` its first book, whose
    # chapters are reviewed, and `file_path` the folder with its files. `cycle_url` is the cycle a
    # single book's listing card links to ('' for none, NULL when not known).
    ("ALTER TABLE novels ADD COLUMN cycle INTEGER NOT NULL DEFAULT 0;"
     " ALTER TABLE novels ADD COLUMN cycle_url TEXT;"
     " CREATE TABLE cycle_parts ("
     " novel_id INTEGER NOT NULL REFERENCES novels(id) ON DELETE CASCADE,"
     " url TEXT NOT NULL,"                # normalised
     " number INTEGER NOT NULL,"          # its place in the cycle, from 1
     " title TEXT NOT NULL, author TEXT, source_url TEXT NOT NULL,"
     " own_id INTEGER,"                   # the novel you had as a single book before: it stays apart
     " file_name TEXT,"                   # in the cycle's folder
     " chapters INTEGER,"                 # what the source listed when the file came
     " note TEXT NOT NULL DEFAULT '',"    # why there is no file
     " skip INTEGER NOT NULL DEFAULT 0,"  # you do not want it
     " PRIMARY KEY (novel_id, url));"
     " CREATE INDEX idx_cycle_parts_url ON cycle_parts(url);"),
    # the run that last took the book up (reviewed it, fetched its batch answer, downloaded it), so
    # that runs going side by side each list their own books
    "ALTER TABLE novels ADD COLUMN seen_run INTEGER;",
]

_JSON_COLS = ("alt_names", "genres", "tags")
ACTIVE_RUN_STATUSES = ("running", "paused")
_NOVEL_COLS = ("url", "site", "title", "author", "alt_names", "synopsis", "genres", "tags",
               "status", "chapters", "rating", "votes", "rating_scale", "last_update",
               "has_mtl", "source_url", "cycle_url")
_REFRESH_COLS = tuple(c for c in _NOVEL_COLS if c not in ("url", "site", "cycle_url"))


def _encode(fields: dict, cols: tuple[str, ...]) -> list:
    """Column values for an insert or update, in `cols` order."""
    values = {k: fields.get(k) for k in cols}
    for c in _JSON_COLS:
        if c in values:
            values[c] = json.dumps(values[c] or [])
    if isinstance(values.get("last_update"), datetime):
        values["last_update"] = values["last_update"].isoformat(timespec="seconds")
    if "has_mtl" in values:
        values["has_mtl"] = int(bool(values["has_mtl"]))
    return [values[c] for c in cols]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _novel(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    for c in _JSON_COLS:
        d[c] = json.loads(d[c])
    d["has_mtl"] = bool(d["has_mtl"])
    return d


class State:
    def __init__(self, path: str | Path):
        self.db = sqlite3.connect(str(path), timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        for step in range(self.db.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS)):
            try:
                self.db.executescript(
                    f"BEGIN IMMEDIATE; {MIGRATIONS[step]} PRAGMA user_version={step + 1}; COMMIT;")
            except sqlite3.DatabaseError:
                self.db.rollback()
                # another process (serve and run share the file) may have just done this step
                if self.db.execute("PRAGMA user_version").fetchone()[0] <= step:
                    raise

    def claim(self, novel_id: int, owner: str, pid: int, alive: Callable[[int], bool]) -> bool:
        """Take a book for `owner`. False while another owner, whose process lives, has it."""
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO claims (novel_id, owner, pid) VALUES (?, ?, ?)",
                            (novel_id, owner, pid))
        held = self.db.execute("SELECT owner, pid FROM claims WHERE novel_id=?", (novel_id,)).fetchone()
        if held is not None and held["owner"] == owner:
            return True
        if held is not None and alive(held["pid"]):
            return False
        with self.db:   # its process died: take it over, unless someone else was quicker
            if held is None:
                cur = self.db.execute("INSERT OR IGNORE INTO claims (novel_id, owner, pid) VALUES (?, ?, ?)",
                                      (novel_id, owner, pid))
            else:
                cur = self.db.execute("UPDATE claims SET owner=?, pid=? WHERE novel_id=? AND owner=?",
                                      (owner, pid, novel_id, held["owner"]))
        return cur.rowcount == 1

    def unclaim(self, owner: str, novel_id: int | None = None) -> None:
        """Let go of one book of `owner`, or of all of them."""
        where, values = ("owner=?", (owner,)) if novel_id is None else ("owner=? AND novel_id=?", (owner, novel_id))
        with self.db:
            self.db.execute(f"DELETE FROM claims WHERE {where}", values)

    def close(self) -> None:
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # novels -------------------------------------------------------------
    def add_novel(self, **fields) -> int:
        """Insert a novel, or return the id of the one with the same (normalised) url."""
        row = self.db.execute("SELECT id FROM novels WHERE url=?", (fields["url"],)).fetchone()
        if row:
            return row["id"]
        now = _now()
        try:
            with self.db:
                cur = self.db.execute(
                    f"INSERT INTO novels ({','.join(_NOVEL_COLS)}, created, updated) "
                    f"VALUES ({','.join('?' * len(_NOVEL_COLS))}, ?, ?)",
                    (*_encode(fields, _NOVEL_COLS), now, now),
                )
        except sqlite3.IntegrityError:   # a run beside this one stored it just now
            row = self.db.execute("SELECT id FROM novels WHERE url=?", (fields["url"],)).fetchone()
            if row is None:
                raise
            return row["id"]
        return cur.lastrowid

    def site_means(self, min_novels: int = 10) -> dict[str, float]:
        """Mean rating per site on a 0-10 scale (the prior of the Bayesian rating), for sites
        with at least `min_novels` rated novels."""
        rows = self.db.execute(
            "SELECT site, AVG(rating * 10.0 / rating_scale) AS mean FROM novels "
            "WHERE rating IS NOT NULL AND rating_scale > 0 GROUP BY site HAVING COUNT(*) >= ?",
            (min_novels,))
        return {r["site"]: r["mean"] for r in rows}

    def refresh_candidate(self, novel_id: int, **fields) -> None:
        """Update the discovered metadata of a novel that is still a candidate (the site's
        rating, chapter count and so on change). Decided novels are left as they are."""
        sets = ", ".join(f"{c}=?" for c in _REFRESH_COLS)
        with self.db:
            self.db.execute(f"UPDATE novels SET {sets}, updated=? WHERE id=? AND state='candidate'",
                            (*_encode(fields, _REFRESH_COLS), _now(), novel_id))

    # cycles -------------------------------------------------------------
    def set_cycle_url(self, novel_id: int, cycle_url: str) -> None:
        with self.db:
            self.db.execute("UPDATE novels SET cycle_url=? WHERE id=?", (cycle_url, novel_id))

    def set_cycle_parts(self, novel_id: int, parts: list[dict]) -> list[dict]:
        """Store the books of a cycle, in order: each with title, author, url (normalised) and
        source_url, and own_id for one you have as a single book. What is known of a book already
        stored (its file, a note) stays, and so does one the site no longer lists. Returns the new ones."""
        with self.db:
            old = {p["url"] for p in self.cycle_parts(novel_id)}
            listed = {p["url"] for p in parts}
            for i, p in enumerate(parts, 1):
                self.db.execute(
                    "INSERT INTO cycle_parts (novel_id, url, number, title, author, source_url, own_id) "
                    "VALUES (?,?,?,?,?,?,?) ON CONFLICT (novel_id, url) DO UPDATE SET number=excluded.number, "
                    "title=excluded.title, author=excluded.author, source_url=excluded.source_url",
                    (novel_id, p["url"], i, p["title"], p.get("author"), p["source_url"], p.get("own_id")))
            gone = [r[0] for r in self.db.execute(
                "SELECT url FROM cycle_parts WHERE novel_id=? ORDER BY number", (novel_id,)) if r[0] not in listed]
            for i, url in enumerate(gone, len(parts) + 1):
                self.db.execute("UPDATE cycle_parts SET number=? WHERE novel_id=? AND url=?", (i, novel_id, url))
            self.db.execute("UPDATE novels SET cycle=? WHERE id=?", (len(parts) + len(gone), novel_id))
        return [p for p in parts if p["url"] not in old]

    def cycle_parts(self, novel_id: int) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM cycle_parts WHERE novel_id=? ORDER BY number", (novel_id,))]

    def cycle_of(self, urls: list[str]) -> dict | None:
        """The stored cycle that holds one of these books (normalised urls)."""
        for url in urls:
            row = self.db.execute("SELECT n.* FROM cycle_parts p JOIN novels n ON n.id = p.novel_id "
                                  "WHERE p.url=? ORDER BY n.id LIMIT 1", (url,)).fetchone()
            if row:
                return _novel(row)
        return None

    def update_part(self, novel_id: int, url: str, **fields) -> None:
        """Change file_name, chapters, note or skip of one book of a cycle."""
        assert fields.keys() <= {"file_name", "chapters", "note", "skip", "own_id"}
        with self.db:
            self.db.execute(f"UPDATE cycle_parts SET {', '.join(f'{k}=?' for k in fields)} "
                            "WHERE novel_id=? AND url=?", (*fields.values(), novel_id, url))

    def cycles(self) -> list[dict]:
        """Every stored cycle, with its books under 'parts'."""
        return [{**n, "parts": self.cycle_parts(n["id"])} for n in map(
            _novel, self.db.execute("SELECT * FROM novels WHERE cycle > 0 ORDER BY id").fetchall())]

    def get_novel(self, novel_id: int) -> dict | None:
        return _novel(self.db.execute("SELECT * FROM novels WHERE id=?", (novel_id,)).fetchone())

    def find_by_url(self, url: str) -> dict | None:
        return _novel(self.db.execute("SELECT * FROM novels WHERE url=?", (url,)).fetchone())

    def all_novels(self, state: str | None = None) -> list[dict]:
        if state:
            rows = self.db.execute("SELECT * FROM novels WHERE state=? ORDER BY id", (state,))
        else:
            rows = self.db.execute("SELECT * FROM novels ORDER BY id")
        return [_novel(r) for r in rows]

    def novels_in_states(self, states: tuple[str, ...]) -> list[dict]:
        rows = self.db.execute(
            f"SELECT * FROM novels WHERE state IN ({','.join('?' * len(states))}) ORDER BY id",
            states)
        return [_novel(r) for r in rows]

    def known_for_dedup(self, novel_id: int) -> list[dict]:
        """Every other novel except those already rejected as duplicates."""
        rows = self.db.execute(
            "SELECT n.* FROM novels n LEFT JOIN stage_results s "
            "ON s.novel_id = n.id AND s.stage = 'dedup' "
            "WHERE n.id != ? AND (s.verdict IS NULL OR s.verdict != 'reject') ORDER BY n.id",
            (novel_id,))
        return [_novel(r) for r in rows]

    def stage_rows_by_novel(self) -> dict[int, list[dict]]:
        """All stage rows, per novel in the order they were recorded."""
        out: dict[int, list[dict]] = {}
        for r in self.db.execute("SELECT * FROM stage_results ORDER BY ts, stage"):
            d = dict(r)
            d["data"] = json.loads(d["data"] or "{}")
            out.setdefault(d["novel_id"], []).append(d)
        return out

    def set_state(self, novel_id: int, state: str, reason: str | None = None,
                  file_path: str | None = None, by_user: bool = False) -> None:
        """`by_user`: you decided this yourself, so a rejection or approval counts as confirmed.
        Your approval stays with the book when it is downloaded; any other change clears it.
        A book that is rejected, reviewed again or read without a file leaves the run it was put back in."""
        now = _now()
        with self.db:
            self.db.execute(
                "UPDATE novels SET state=?, reason=?, updated=?, confirmed=CASE "
                "WHEN ? IN ('downloaded', 'inbox') AND state IN ('approved', 'downloaded', 'inbox') "
                "THEN confirmed ELSE ? END, "
                "run_id=CASE WHEN ? IN ('rejected', 'candidate') OR (? = 'read' AND file_path IS NULL) "
                "THEN NULL ELSE run_id END, "
                "file_path=COALESCE(?, file_path) WHERE id=?",
                (state, reason, now, state, now if by_user and state in ("rejected", "approved") else None,
                 state, state, file_path, novel_id),
            )

    def put_in_run(self, novel_id: int, run_id: int) -> None:
        """The book belongs to this run again: it goes to the run's folder, and counts for the run
        once it has a file."""
        with self.db:
            self.db.execute(
                "UPDATE novels SET run_id=?, batch_id=COALESCE((SELECT batch_id FROM runs WHERE id=?), "
                "batch_id) WHERE id=?", (run_id, run_id, novel_id))

    def seen_by_run(self, novel_id: int, run_id: int) -> None:
        """This run took the book up. Unlike `run_id` it changes nothing else: it only says whose
        lists the book is in while runs go side by side."""
        with self.db:
            self.db.execute("UPDATE novels SET seen_run=? WHERE id=? AND seen_run IS NOT ?",
                            (run_id, novel_id, run_id))

    def confirm_rejection(self, novel_id: int) -> None:
        """You agree with the rejection. The reason stays, and so does `updated`: the run that
        rejected the book still lists it. Any later change of state clears the mark."""
        with self.db:
            self.db.execute("UPDATE novels SET confirmed=? WHERE id=? AND state='rejected'",
                            (_now(), novel_id))

    def set_file_path(self, novel_id: int, file_path: str | None) -> None:
        """Set or clear (None) the stored EPUB path; set_state cannot clear it."""
        with self.db:
            self.db.execute("UPDATE novels SET file_path=?, updated=? WHERE id=?",
                            (file_path, _now(), novel_id))

    def set_chapters(self, novel_id: int, chapters: int) -> None:
        """The chapter count (as the source lists it) of the file you have."""
        with self.db:
            self.db.execute("UPDATE novels SET chapters=?, updated=? WHERE id=?",
                            (chapters, _now(), novel_id))

    # stage results and scores --------------------------------------------
    def set_stage(self, novel_id: int, stage: str, verdict: str, reason: str = "",
                  data: dict | None = None) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO stage_results VALUES (?,?,?,?,?,?)",
                (novel_id, stage, verdict, reason, json.dumps(data or {}), _now()),
            )

    def give_up_on_error(self, novel_id: int) -> None:
        """No run tries this failed book again until its failure is cleared. The time of the failure stays."""
        with self.db:
            self.db.execute("UPDATE stage_results SET data=json_set(data, '$.permanent', json('true'), "
                            "'$.replaced', json('true')) WHERE novel_id=? AND stage='error'", (novel_id,))

    def get_stage(self, novel_id: int, stage: str) -> dict | None:
        row = self.db.execute("SELECT * FROM stage_results WHERE novel_id=? AND stage=?",
                              (novel_id, stage)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["data"] = json.loads(d["data"] or "{}")
        return d

    def clear_stages(self, novel_id: int, stages: list[str] | None = None) -> None:
        """Forget the stage rows of a novel: all of them (None) or only the stages named.
        Scores, decisions and stored samples stay."""
        with self.db:
            if stages is None:
                self.db.execute("DELETE FROM stage_results WHERE novel_id=?", (novel_id,))
            else:
                self.db.executemany("DELETE FROM stage_results WHERE novel_id=? AND stage=?",
                                    [(novel_id, s) for s in stages])

    def add_score(self, novel_id: int, model: str, criteria: dict, total: float,
                  reason: str = "") -> int:
        with self.db:
            cur = self.db.execute(
                "INSERT INTO scores (novel_id, model, criteria, total, reason, ts) "
                "VALUES (?,?,?,?,?,?)", (novel_id, model, json.dumps(criteria), total, reason, _now()))
        return cur.lastrowid

    def get_scores(self, novel_id: int) -> list[dict]:
        rows = self.db.execute("SELECT * FROM scores WHERE novel_id=? ORDER BY id", (novel_id,))
        return [{**dict(r), "criteria": json.loads(r["criteria"])} for r in rows]

    # reviews waiting for an Opus batch ------------------------------------
    def add_pending(self, novel_id: int, prompt: str) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO pending_reviews (novel_id, prompt, created) "
                            "VALUES (?,?,?)", (novel_id, prompt, _now()))

    def is_pending(self, novel_id: int) -> bool:
        return self.db.execute("SELECT 1 FROM pending_reviews WHERE novel_id=?",
                               (novel_id,)).fetchone() is not None

    def pending_count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM pending_reviews").fetchone()[0]

    def pending_unsubmitted(self) -> dict[int, str]:
        """novel id -> review prompt, for entries not yet in a batch."""
        rows = self.db.execute("SELECT novel_id, prompt FROM pending_reviews "
                               "WHERE batch_id IS NULL ORDER BY novel_id")
        return {r["novel_id"]: r["prompt"] for r in rows}

    def set_batch(self, novel_ids: list[int], batch_id: str) -> None:
        with self.db:
            self.db.executemany("UPDATE pending_reviews SET batch_id=? WHERE novel_id=?",
                                [(batch_id, n) for n in novel_ids])

    def batches_in_flight(self) -> list[str]:
        return [r[0] for r in self.db.execute(
            "SELECT DISTINCT batch_id FROM pending_reviews WHERE batch_id IS NOT NULL ORDER BY batch_id")]

    def pending_in_batch(self, batch_id: str) -> list[int]:
        return [r[0] for r in self.db.execute(
            "SELECT novel_id FROM pending_reviews WHERE batch_id=?", (batch_id,))]

    def retry_pending(self, novel_id: int, max_attempts: int) -> bool:
        """The batch gave no answer: take the entry out of its batch so the next submit
        includes it again. False (entry dropped) once it has failed `max_attempts` times."""
        with self.db:
            row = self.db.execute("SELECT attempts FROM pending_reviews WHERE novel_id=?",
                                  (novel_id,)).fetchone()
            if row is None:
                return False
            if row["attempts"] + 1 >= max_attempts:
                self.db.execute("DELETE FROM pending_reviews WHERE novel_id=?", (novel_id,))
                return False
            self.db.execute("UPDATE pending_reviews SET batch_id=NULL, attempts=attempts+1 "
                            "WHERE novel_id=?", (novel_id,))
            return True

    def drop_pending(self, novel_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM pending_reviews WHERE novel_id=?", (novel_id,))

    # runs and quotas -----------------------------------------------------
    def start_run(self, quotas: dict[str, int], batch_id: int | None = None,
                  sites: list[str] | None = None, shared=()) -> int:
        """`shared`: the categories whose number is only their share of a total."""
        with self.db:
            run_id = self.db.execute("INSERT INTO runs (started, batch_id, sites) VALUES (?,?,?)",
                                     (_now(), batch_id, json.dumps(sites) if sites else None)).lastrowid
            self.db.executemany(
                "INSERT INTO run_quotas (run_id, category, wanted, shared) VALUES (?,?,?,?)",
                [(run_id, c, n, int(c in shared)) for c, n in quotas.items()])
        return run_id

    def reopen_run(self, run_id: int, batch_id: int) -> None:
        """A run that ended or was left paused goes on."""
        with self.db:
            self.db.execute("UPDATE runs SET status='running', finished=NULL, summary=NULL, batch_id=? "
                            "WHERE id=?", (batch_id, run_id))

    def run_sites(self, run_id: int) -> list[str]:
        """The sites a run was limited to; empty for all."""
        row = self.db.execute("SELECT sites FROM runs WHERE id=?", (run_id,)).fetchone()
        return json.loads(row[0]) if row and row[0] else []

    def add_to_quota(self, run_id: int, category: str, n: int = 1) -> None:
        with self.db:
            self._count(run_id, category, n)

    def _count(self, run_id: int, category: str, n: int) -> None:
        """The numbers may have been lowered, or the category removed, while the book was on its
        way: it still counts, so `wanted` is never below `got`."""
        self.db.execute("INSERT INTO run_quotas (run_id, category, wanted, got) VALUES (?,?,?,?) "
                        "ON CONFLICT (run_id, category) DO UPDATE SET got=got+excluded.got, "
                        "wanted=MAX(wanted, got+excluded.got)", (run_id, category, n, n))

    def count_in_run(self, run_id: int, category: str) -> None:
        """One more book for a run that was put back into it: it fills a missing place, or else
        comes on top of the numbers. A run that was short of only this is finished."""
        with self.db:
            self._count(run_id, category, 1)
            self.db.execute("UPDATE runs SET status='finished' WHERE id=? AND status='short' AND NOT EXISTS "
                            "(SELECT 1 FROM run_quotas WHERE run_id=? AND got<wanted)", (run_id, run_id))

    def raise_quota(self, run_id: int, category: str, n: int = 1) -> None:
        """Let a run take `n` more books of a category (fewer when negative, never below what it has)."""
        with self.db:
            self.db.execute("UPDATE run_quotas SET wanted=MAX(got, wanted+?) WHERE run_id=? AND category=?",
                            (n, run_id, category))

    def shared_categories(self, run_id: int) -> set[str]:
        """The categories of a run whose number is only their share of its total."""
        return {r[0] for r in self.db.execute(
            "SELECT category FROM run_quotas WHERE run_id=? AND shared=1", (run_id,))}

    def move_shares(self, run_id: int, moves: dict[str, int]) -> None:
        """Change the shares of categories by these amounts, never below what they have."""
        with self.db:
            self.db.executemany("UPDATE run_quotas SET wanted=MAX(got, wanted+?) "
                                "WHERE run_id=? AND category=? AND shared=1",
                                [(n, run_id, c) for c, n in moves.items()])

    def edit_quotas(self, run_id: int, changes: dict[str, int], on_way: dict[str, int], shared=()) -> None:
        """Set how many books a run wants of these categories; 0 takes the category out, unless it is
        one of `shared` (its number is a share of the run's total, which may be too small for all). `on_way`:
        accepted books that are not counted yet. Raises ValueError, and changes nothing, when a
        number is below what is already accepted or no category would be left."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")   # no book may be counted between the check and the change
            now = self.quota_status(run_id)
            for cat, n in changes.items():
                got, way = now.get(cat, (0, 0))[0], on_way.get(cat, 0)
                if n < got + way:
                    books = f"{got + way} accepted book{'s' if got + way > 1 else ''}"
                    if way:
                        books += f" ({got} downloaded, {way} on the way)"
                    raise ValueError(f"{cat} cannot be removed: it already has {books}" if n == 0
                                     else f"{cat} already has {books}: enter {got + way} or more")
            if not any({**{c: w for c, (_, w) in now.items()}, **changes}.values()):
                raise ValueError("keep at least one category")
            for cat, n in changes.items():
                if n or cat in shared:
                    self.db.execute("INSERT INTO run_quotas (run_id, category, wanted, shared) VALUES (?,?,?,?) "
                                    "ON CONFLICT (run_id, category) DO UPDATE SET wanted=excluded.wanted, "
                                    "shared=excluded.shared", (run_id, cat, n, int(cat in shared)))
                else:
                    self.db.execute("DELETE FROM run_quotas WHERE run_id=? AND category=?", (run_id, cat))

    def quota_status(self, run_id: int) -> dict[str, tuple[int, int]]:
        """category -> (got, wanted)."""
        rows = self.db.execute("SELECT category, got, wanted FROM run_quotas WHERE run_id=?",
                               (run_id,))
        return {r["category"]: (r["got"], r["wanted"]) for r in rows}

    def set_run_status(self, run_id: int, status: str) -> None:
        with self.db:
            self.db.execute("UPDATE runs SET status=? WHERE id=? AND finished IS NULL",
                            (status, run_id))

    def finish_run(self, run_id: int, status: str, summary: str = "") -> None:
        with self.db:
            self.db.execute("UPDATE runs SET finished=?, status=?, summary=? WHERE id=?",
                            (_now(), status, summary, run_id))

    def get_run(self, run_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    # batches ---------------------------------------------------------------
    def add_batch(self, language: str, name: str, folder: str) -> int:
        """A batch: the books one run finds, kept together in `folder` of the language's inbox."""
        with self.db:
            return self.db.execute(
                "INSERT INTO batches (language, name, folder, created) VALUES (?,?,?,?)",
                (language, name, folder, _now())).lastrowid

    def get_batch(self, batch_id: int | None) -> dict | None:
        if batch_id is None:
            return None
        row = self.db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        return dict(row) if row else None

    def find_batch(self, language: str, folder: str) -> dict | None:
        row = self.db.execute("SELECT * FROM batches WHERE language=? AND folder=? COLLATE NOCASE",
                              (language, folder)).fetchone()
        return dict(row) if row else None

    def batches(self, language: str | None = None) -> list[dict]:
        """Newest first."""
        if language:
            rows = self.db.execute("SELECT * FROM batches WHERE language=? ORDER BY id DESC", (language,))
        else:
            rows = self.db.execute("SELECT * FROM batches ORDER BY id DESC")
        return [dict(r) for r in rows]

    def assign_batch(self, novel_id: int, batch_id: int) -> None:
        """Put a novel in a batch unless it already has one: a book keeps the batch that found it."""
        with self.db:
            self.db.execute("UPDATE novels SET batch_id=? WHERE id=? AND batch_id IS NULL",
                            (batch_id, novel_id))

    def set_novel_batch(self, novel_id: int, batch_id: int) -> None:
        with self.db:
            self.db.execute("UPDATE novels SET batch_id=? WHERE id=?", (batch_id, novel_id))

    def rename_batch(self, batch_id: int, name: str, folder: str) -> None:
        with self.db:
            self.db.execute("UPDATE batches SET name=?, folder=? WHERE id=?",
                            (name, folder, batch_id))

    def delete_batch(self, batch_id: int) -> None:
        """Delete an empty batch (no novels assigned, no active run using it).
        Finished runs that referenced it are unlinked (batch_id=NULL)."""
        n = self.db.execute("SELECT COUNT(*) FROM novels WHERE batch_id=?",
                            (batch_id,)).fetchone()[0]
        if n:
            raise ValueError(f"run is not empty ({n} books)")
        running = self.db.execute(
            "SELECT COUNT(*) FROM runs WHERE batch_id=? AND status IN ('running', 'paused')",
            (batch_id,)).fetchone()[0]
        if running:
            raise ValueError("a run is currently using this folder")
        with self.db:
            self.db.execute("UPDATE runs SET batch_id=NULL WHERE batch_id=?", (batch_id,))
            self.db.execute("DELETE FROM batches WHERE id=?", (batch_id,))

    def novels_in_batch(self, batch_id: int) -> list[dict]:
        rows = self.db.execute("SELECT * FROM novels WHERE batch_id=? ORDER BY id", (batch_id,))
        return [_novel(r) for r in rows]

    # favorites and their categories ------------------------------------------
    def add_favorite(self, novel_id: int) -> bool:
        """False when the book is a favorite already."""
        with self.db:
            return self.db.execute("INSERT OR IGNORE INTO favorites (novel_id, added) VALUES (?,?)",
                                   (novel_id, _now())).rowcount == 1

    def remove_favorite(self, novel_id: int) -> None:
        """Takes its categories with it."""
        with self.db:
            self.db.execute("DELETE FROM favorites WHERE novel_id=?", (novel_id,))

    def get_favorite(self, novel_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM favorites WHERE novel_id=?", (novel_id,)).fetchone()
        return dict(row) if row else None

    def favorite_ids(self) -> set[int]:
        return {r[0] for r in self.db.execute("SELECT novel_id FROM favorites")}

    def favorites(self) -> list[dict]:
        """The favorite books (by title), each with its check record under 'favorite'."""
        checks = {r["novel_id"]: dict(r) for r in self.db.execute("SELECT * FROM favorites")}
        rows = self.db.execute("SELECT n.* FROM favorites f JOIN novels n ON n.id = f.novel_id")
        books = [{**_novel(r), "favorite": checks[r["id"]]} for r in rows]
        return sorted(books, key=lambda b: (b["title"].casefold(), b["id"]))

    def record_check(self, novel_id: int, seen: int | None = None, error: str | None = None) -> None:
        """What the last look at the source found: the chapter count, or why there is none. The
        first count of a book whose own count is unknown is kept, to count newer ones from."""
        with self.db:
            if error is not None:
                self.db.execute("UPDATE favorites SET error=?, checked=? WHERE novel_id=?",
                                (error, _now(), novel_id))
            else:
                self.db.execute(
                    "UPDATE favorites SET seen=?, first_seen=COALESCE(first_seen, ?), error=NULL, "
                    "checked=? WHERE novel_id=?", (seen, seen, _now(), novel_id))

    def categories(self) -> list[dict]:
        return sorted((dict(r) for r in self.db.execute("SELECT * FROM categories")),
                      key=lambda c: (c["name"].casefold(), c["id"]))

    def get_category(self, category_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM categories WHERE id=?", (category_id,)).fetchone()
        return dict(row) if row else None

    def add_category(self, name: str, parent_id: int | None = None) -> int:
        with self.db:
            return self.db.execute("INSERT INTO categories (name, parent_id) VALUES (?,?)",
                                   (name, parent_id)).lastrowid

    def rename_category(self, category_id: int, name: str) -> None:
        with self.db:
            self.db.execute("UPDATE categories SET name=? WHERE id=?", (name, category_id))

    def delete_category(self, category_id: int) -> None:
        """Its subcategories and the books' membership go with it; the books stay favorites."""
        with self.db:
            self.db.execute("DELETE FROM categories WHERE id=?", (category_id,))

    def categories_by_novel(self) -> dict[int, set[int]]:
        out: dict[int, set[int]] = {}
        for r in self.db.execute("SELECT novel_id, category_id FROM favorite_categories"):
            out.setdefault(r["novel_id"], set()).add(r["category_id"])
        return out

    def set_favorite_categories(self, novel_id: int, category_ids: list[int]) -> None:
        with self.db:
            self.db.execute("DELETE FROM favorite_categories WHERE novel_id=?", (novel_id,))
            self.db.executemany(
                "INSERT INTO favorite_categories (novel_id, category_id) VALUES (?,?)",
                [(novel_id, c) for c in sorted(set(category_ids))])

    # duplicate links -----------------------------------------------------
    def link_duplicates(self, a: int, b: int, status: str, score: float | None = None) -> None:
        """status: possible / same / different. A user answer replaces 'possible'."""
        a, b = sorted((a, b))
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO duplicate_links VALUES (?,?,?,?,?)",
                            (a, b, status, score, _now()))

    def get_link(self, a: int, b: int) -> str | None:
        a, b = sorted((a, b))
        row = self.db.execute("SELECT status FROM duplicate_links WHERE novel_a=? AND novel_b=?",
                              (a, b)).fetchone()
        return row["status"] if row else None

    def links(self, status: str | None = None) -> list[dict]:
        if status:
            rows = self.db.execute("SELECT * FROM duplicate_links WHERE status=?", (status,))
        else:
            rows = self.db.execute("SELECT * FROM duplicate_links")
        return [dict(r) for r in rows]

    def decided_pairs(self) -> dict[frozenset[str], bool]:
        """Your same/different answers keyed by the two novels' urls (for dedup)."""
        rows = self.db.execute(
            "SELECT a.url AS ua, b.url AS ub, l.status FROM duplicate_links l "
            "JOIN novels a ON a.id=l.novel_a JOIN novels b ON b.id=l.novel_b "
            "WHERE l.status IN ('same','different')")
        return {frozenset((r["ua"], r["ub"])): r["status"] == "same" for r in rows}

    # your decisions (calibration data) -----------------------------------
    def add_decision(self, novel_id: int, decision: str, shelf_id: int | None = None,
                     ai_total: float | None = None) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO decisions (novel_id, decision, shelf_id, ai_total, ts) "
                "VALUES (?,?,?,?,?)", (novel_id, decision, shelf_id, ai_total, _now()))

    def decisions(self, novel_id: int | None = None) -> list[dict]:
        if novel_id is None:
            rows = self.db.execute("SELECT * FROM decisions ORDER BY id")
        else:
            rows = self.db.execute("SELECT * FROM decisions WHERE novel_id=? ORDER BY id",
                                   (novel_id,))
        return [dict(r) for r in rows]

    # why you rejected a downloaded book, and the rules that came out of it ---------------------
    def add_rejection(self, novel_id: int, category: str | None, tags: list[str], note: str) -> int:
        with self.db:
            return self.db.execute(
                "INSERT INTO rejections (novel_id, category, tags, note, ts) VALUES (?,?,?,?,?)",
                (novel_id, category, json.dumps(tags), note, _now())).lastrowid

    def get_rejection(self, rejection_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM rejections WHERE id=?", (rejection_id,)).fetchone()
        return {**dict(row), "tags": json.loads(row["tags"])} if row else None

    def rejection_of(self, novel_id: int) -> dict | None:
        """The latest rejection of this book."""
        row = self.db.execute("SELECT id FROM rejections WHERE novel_id=? ORDER BY id DESC LIMIT 1",
                              (novel_id,)).fetchone()
        return self.get_rejection(row["id"]) if row else None

    def add_chat(self, rejection_id: int, role: str, text: str = "", rule: str | None = None,
                 scope: str | None = None) -> None:
        """One message of the chat about a rejection. An assistant message may carry a proposed
        rule (and the scope it suggests)."""
        with self.db:
            self.db.execute(
                "INSERT INTO rejection_chat (rejection_id, role, text, rule, scope, ts) "
                "VALUES (?,?,?,?,?,?)", (rejection_id, role, text, rule, scope, _now()))

    def chat(self, rejection_id: int) -> list[dict]:
        rows = self.db.execute("SELECT * FROM rejection_chat WHERE rejection_id=? ORDER BY id",
                               (rejection_id,))
        return [dict(r) for r in rows]

    def add_rule(self, text: str, scope: str = "all", rejection_id: int | None = None,
                 chapters_only: bool = False) -> int:
        with self.db:
            return self.db.execute(
                "INSERT INTO user_rules (text, scope, rejection_id, chapters_only, created) VALUES (?,?,?,?,?)",
                (text.strip(), scope, rejection_id, int(chapters_only), _now())).lastrowid

    def active_rules(self) -> list[tuple[str, str, bool]]:
        """The switched-on rules as the reviewer wants them: (scope, text, chapters_only)."""
        return [(r["scope"], r["text"], bool(r["chapters_only"])) for r in self.rules(active_only=True)]

    def rules(self, active_only: bool = False) -> list[dict]:
        rows = self.db.execute("SELECT * FROM user_rules " + ("WHERE active=1 " if active_only else "")
                               + "ORDER BY id")
        return [dict(r) for r in rows]

    def update_rule(self, rule_id: int, text: str | None = None, scope: str | None = None,
                    active: bool | None = None, chapters_only: bool | None = None) -> None:
        with self.db:
            self.db.execute(
                "UPDATE user_rules SET text=COALESCE(?, text), scope=COALESCE(?, scope), "
                "active=COALESCE(?, active), chapters_only=COALESCE(?, chapters_only) WHERE id=?",
                (text.strip() if text is not None else None, scope,
                 None if active is None else int(active),
                 None if chapters_only is None else int(chapters_only), rule_id))

    def delete_rule(self, rule_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM user_rules WHERE id=?", (rule_id,))

    # the sample chapters of a review -------------------------------------------------------------
    def save_samples(self, novel_id: int, chapters: list[tuple[int, str, str]]) -> None:
        """Keep the chapters (serial, title, text) fetched for a review; a new sample replaces the
        old one."""
        with self.db:
            self.db.execute("DELETE FROM samples WHERE novel_id=?", (novel_id,))
            self.db.executemany(
                "INSERT INTO samples (novel_id, serial, title, text, ts) VALUES (?,?,?,?,?)",
                [(novel_id, serial, title or "", text, _now()) for serial, title, text in chapters])

    def samples(self, novel_id: int) -> list[dict]:
        rows = self.db.execute("SELECT serial, title, text, ts FROM samples WHERE novel_id=? "
                               "ORDER BY serial", (novel_id,))
        return [dict(r) for r in rows]
